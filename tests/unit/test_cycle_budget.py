"""Per-cycle time budget tests (LAG-917, LAG-1375).

A single bad input can consume the full per-attempt budget and still leave a
cycle burning for hours across several files. ``run_scan_cycle`` samples the
clock at cycle start and, once ``per_cycle_budget_s`` is spent, stops before
the next file: one explicit log line names how many files are deferred, the
cycle summary reports them separately from failures, deferred paths get no
state record (so discovery re-queues them next cycle), and existing records
are untouched. A non-positive budget disables the cap.
"""

import json
from datetime import datetime
from unittest.mock import patch

import pytest

import auto_transcribe

_BUDGET = 1800.0
_DELAY = 5
_FILE_A = ("/watch/2026-11-03/09-00-00.m4a", datetime(2026, 11, 3, 9, 0, 0))
_FILE_B = ("/watch/2026-11-03/09-30-00.m4a", datetime(2026, 11, 3, 9, 30, 0))


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    fake = FakeClock()
    with patch("time.time", fake.time), patch("time.sleep", fake.sleep):
        yield fake


@pytest.fixture
def two_files(monkeypatch):
    files = [_FILE_A, _FILE_B]
    monkeypatch.setattr(auto_transcribe, "PER_CYCLE_BUDGET_S", _BUDGET)
    monkeypatch.setattr(auto_transcribe, "DELAY_BETWEEN_FILES", _DELAY)
    monkeypatch.setattr(auto_transcribe, "write_heartbeat", lambda *_a, **_k: True)
    monkeypatch.setattr(auto_transcribe, "_icloud_placeholder_count", lambda: None)
    monkeypatch.setattr(auto_transcribe, "run_icloud_preflight", lambda: 0)
    monkeypatch.setattr(auto_transcribe, "discover_audio_files", lambda *_a, **_k: list(files))
    return files


def test_spent_budget_defers_the_remaining_file(two_files, clock, capsys):
    calls = []

    def fake_process_audio(path, timestamp, state):
        calls.append(path)
        clock.now += _BUDGET  # the first file spends the whole cycle budget
        return True, "WORK"

    existing = {"status": "complete", "attempts": 1}
    state = {"processed": {"/watch/2026-11-02/08-00-00.m4a": dict(existing)}}
    with patch.object(auto_transcribe, "process_audio", fake_process_audio):
        result = auto_transcribe.run_scan_cycle(state, {}, 1)

    out = capsys.readouterr().out
    assert result == 1
    assert calls == [_FILE_A[0]]
    # One explicit deferral line, and the summary counts deferred separately.
    assert out.count("deferring 1 file(s) to the next cycle") == 1
    assert "1 succeeded, 0 failed, 1 deferred" in out
    # The deferred path has no state record (discovery re-queues it); the
    # existing record is untouched.
    assert _FILE_B[0] not in state["processed"]
    assert state["processed"]["/watch/2026-11-02/08-00-00.m4a"] == existing


@pytest.mark.parametrize("disabled", [0, -1])
def test_non_positive_budget_disables_the_cap(two_files, clock, monkeypatch, capsys, disabled):
    monkeypatch.setattr(auto_transcribe, "PER_CYCLE_BUDGET_S", disabled)
    calls = []

    def fake_process_audio(path, timestamp, state):
        calls.append(path)
        clock.now += _BUDGET
        state["processed"][path] = {"status": "complete", "attempts": 1}
        return True, "WORK"

    state = {"processed": {}}
    with patch.object(auto_transcribe, "process_audio", fake_process_audio):
        result = auto_transcribe.run_scan_cycle(state, {}, 1)

    out = capsys.readouterr().out
    assert result == 2
    assert calls == [_FILE_A[0], _FILE_B[0]]
    assert "deferring" not in out
    assert "2 succeeded, 0 failed, 0 deferred" in out
    assert set(state["processed"]) == {_FILE_A[0], _FILE_B[0]}


def test_budget_already_spent_before_the_first_file_defers_all(two_files, clock, monkeypatch, capsys):
    def slow_discover(*_a, **_k):
        clock.now += _BUDGET
        return list(two_files)

    monkeypatch.setattr(auto_transcribe, "discover_audio_files", slow_discover)
    calls = []
    state = {"processed": {}}
    with patch.object(auto_transcribe, "process_audio", lambda *a, **k: calls.append(a) or (True, "WORK")):
        result = auto_transcribe.run_scan_cycle(state, {}, 1)

    out = capsys.readouterr().out
    assert result == 0
    assert calls == []
    assert "deferring 2 file(s) to the next cycle" in out
    assert "0 succeeded, 0 failed, 2 deferred" in out
    assert state["processed"] == {}


def test_failed_processed_file_is_not_counted_as_deferred(two_files, clock, capsys):
    """A file that ran and failed counts as failed; only unstarted files are deferred."""
    calls = []

    def fake_process_audio(path, timestamp, state):
        calls.append(path)
        clock.now += _BUDGET
        return False, None

    state = {"processed": {}}
    with patch.object(auto_transcribe, "process_audio", fake_process_audio):
        result = auto_transcribe.run_scan_cycle(state, {}, 1)

    out = capsys.readouterr().out
    assert result == 0
    assert calls == [_FILE_A[0]]
    assert "0 succeeded, 1 failed, 1 deferred" in out
    assert _FILE_B[0] not in state["processed"]


def test_existing_deferred_record_is_untouched(two_files, clock, capsys):
    prior = {"status": "failed_retry", "attempts": 1, "outcome": "timeout"}
    state = {"processed": {_FILE_B[0]: dict(prior)}}

    def fake_process_audio(path, timestamp, state):
        clock.now += _BUDGET
        state["processed"][path] = {"status": "complete", "attempts": 1}
        return True, "WORK"

    with patch.object(auto_transcribe, "process_audio", fake_process_audio):
        auto_transcribe.run_scan_cycle(state, {}, 1)

    assert state["processed"][_FILE_B[0]] == prior
    assert "deferring 1 file(s) to the next cycle" in capsys.readouterr().out


def test_deferred_file_has_no_new_state_record(two_files, clock):
    calls = []

    def fake_process_audio(path, timestamp, state):
        calls.append(path)
        clock.now += _BUDGET
        return True, "WORK"

    state = {"processed": {}}
    with patch.object(auto_transcribe, "process_audio", fake_process_audio):
        auto_transcribe.run_scan_cycle(state, {}, 1)

    assert calls == [_FILE_A[0]]
    assert _FILE_B[0] not in json.dumps(state)

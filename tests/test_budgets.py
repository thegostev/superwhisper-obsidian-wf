"""Execution time budget tests (LAG-917).

The 2026-11-03 post-mortem (P1-6): a single bad input can consume
``superwhisper_timeout`` per attempt and starve the queue — the 1-second stub
delayed nine real files by roughly two hours. A flat cap is wrong, because a
legitimate 2 h 44 m meeting needs a longer budget than a 4-minute note.

These tests pin:

- LAG-1372: ``per_attempt_budget_s`` and ``per_cycle_budget_s`` config keys
  (default 1800 s), exported as ``PER_ATTEMPT_BUDGET_S`` /
  ``PER_CYCLE_BUDGET_S``; a value <= 0 disables that cap.
- LAG-1373: an attempt without proof of life is capped at the per-attempt
  budget; an in-flight LLM pass on the recording (CB-24 proof of life) lifts
  the capped attempt to ``superwhisper_timeout``; dependency_down still takes
  the smaller fast-fail price.
"""

import importlib
import json
import os
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

import config
import pipeline
from pipeline import (
    CATEGORY_HEADER,
    OUTCOME_SUCCESS,
    OUTCOME_TIMEOUT,
    attempt_timeout_budget,
    process_audio,
)

_FAKE_PATH = "/fake/path/2026-11-03/09-58-36.m4a"
_FAKE_PATH_2 = "/fake/path/2026-11-03/10-15-00.m4a"
_FAKE_TS = datetime(2026, 11, 3, 9, 58, 36)
_FAKE_TS_2 = datetime(2026, 11, 3, 10, 15, 0)
_FULL = 3600
_ATTEMPT = 1800
_FAST = 600
_POLL = 3.0
_RESULT = f"{CATEGORY_HEADER} WORK\nFILENAME: Standup\n\nbody"


class FakeClock:
    """Deterministic clock for the poll loop: ``sleep`` advances ``time``."""

    def __init__(self) -> None:
        self.start = time.time()
        self.now = self.start
        self.on_tick: list = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        for callback in list(self.on_tick):
            callback(self)

    @property
    def elapsed(self) -> float:
        return self.now - self.start


@pytest.fixture
def clock():
    fake = FakeClock()
    with patch("time.time", fake.time), patch("time.sleep", fake.sleep):
        yield fake


@pytest.fixture(autouse=True)
def budgets(monkeypatch, skip_media_preflight):
    monkeypatch.setattr(pipeline, "SUPERWHISPER_TIMEOUT", _FULL)
    monkeypatch.setattr(pipeline, "PER_ATTEMPT_BUDGET_S", _ATTEMPT)
    monkeypatch.setattr(pipeline, "DEPENDENCY_DOWN_ATTEMPT_TIMEOUT", _FAST)


@pytest.fixture
def recordings_dir(tmp_path, monkeypatch):
    rd = tmp_path / "recordings"
    rd.mkdir()
    monkeypatch.setattr(pipeline, "SUPERWHISPER_RECORDINGS_DIR", str(rd))
    monkeypatch.setattr(pipeline, "SUPERWHISPER_POLL_INTERVAL", _POLL)
    monkeypatch.setattr(pipeline, "SUPERWHISPER_ACCEPT_TIMEOUT", _FAST)
    monkeypatch.setattr(pipeline, "HEARTBEAT_FILE", str(tmp_path / "heartbeat.json"))
    monkeypatch.setattr(pipeline, "STATE_FILE", str(tmp_path / "state.json"))
    pipeline._heartbeat_in_flight = None
    pipeline._heartbeat_last_write = 0.0
    pipeline._heartbeat_dependency_down = False
    pipeline._heartbeat_last_outcome = None
    yield rd
    pipeline._heartbeat_in_flight = None


def _write_session(recordings_dir: Path, name: str, mtime: float, meta: dict) -> Path:
    rec = recordings_dir / name
    rec.mkdir(exist_ok=True)
    (rec / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    os.utime(rec / "meta.json", (mtime, mtime))
    os.utime(rec, (mtime, mtime))
    return rec


def _accepted_but_silent(recordings_dir: Path, clock: FakeClock) -> None:
    """A session dir appears (Superwhisper took the handoff) but never progresses:
    no LLM pass, no result. Its meta keeps changing so the abandoned-stub
    fast-fail never fires — the shape that used to burn the full deadline."""

    def tick(c: FakeClock) -> None:
        _write_session(recordings_dir, "silent", c.now, {"duration": 0, "processingTime": int(c.now)})

    clock.on_tick.append(tick)


def _process(state: dict, path: str = _FAKE_PATH, timestamp: datetime = _FAKE_TS):
    """Run the real process_audio against the fake-clock poll loop."""
    with (
        patch("pipeline.get_audio_duration_ms", return_value=None),
        patch("pipeline.switch_superwhisper_mode"),
        patch("pipeline.handoff_to_superwhisper", side_effect=lambda _p: time.time()),
        patch("pipeline.save_output", return_value="/tmp/test-work/x.md"),
        patch("pipeline._notify_dependency_down"),
    ):
        return process_audio(path, timestamp, state)


# --- LAG-1372: configuration ---------------------------------------------------------


class TestBudgetConfig:
    def test_per_attempt_budget_defaults_to_1800(self):
        assert config.PER_ATTEMPT_BUDGET_S == 1800

    def test_per_cycle_budget_defaults_to_1800(self):
        assert config.PER_CYCLE_BUDGET_S == 1800

    def test_example_config_documents_both_keys(self):
        example = Path(__file__).parents[1] / "config.example.yaml"
        data = yaml.safe_load(example.read_text(encoding="utf-8"))
        assert data["per_attempt_budget_s"] == 1800
        assert data["per_cycle_budget_s"] == 1800

    def test_config_keys_override_the_defaults(self, tmp_path, monkeypatch):
        cfg = yaml.safe_load(Path(os.environ["SWOWF_CONFIG_PATH"]).read_text(encoding="utf-8"))
        cfg["per_attempt_budget_s"] = 900
        cfg["per_cycle_budget_s"] = 450
        override = tmp_path / "config.yaml"
        override.write_text(yaml.dump(cfg), encoding="utf-8")
        original = os.environ["SWOWF_CONFIG_PATH"]
        monkeypatch.setenv("SWOWF_CONFIG_PATH", str(override))
        try:
            reloaded = importlib.reload(config)
            assert reloaded.PER_ATTEMPT_BUDGET_S == 900
            assert reloaded.PER_CYCLE_BUDGET_S == 450
        finally:
            monkeypatch.setenv("SWOWF_CONFIG_PATH", original)
            importlib.reload(config)


# --- LAG-1373: budget selection -------------------------------------------------------


class TestAttemptBudgetSelection:
    def test_attempt_without_breaker_is_capped_at_the_per_attempt_budget(self):
        assert attempt_timeout_budget({"processed": {}}) == _ATTEMPT

    def test_dependency_down_still_takes_the_smaller_fast_fail_price(self):
        state = {"processed": {}, "circuit_breaker": {"dependency_down": True}}
        assert attempt_timeout_budget(state) == _FAST

    @pytest.mark.parametrize("disabled", [0, -1])
    def test_non_positive_attempt_budget_disables_the_cap(self, monkeypatch, disabled):
        monkeypatch.setattr(pipeline, "PER_ATTEMPT_BUDGET_S", disabled)
        assert attempt_timeout_budget({"processed": {}}) == _FULL

    def test_per_attempt_cap_never_exceeds_a_shorter_full_budget(self, monkeypatch):
        monkeypatch.setattr(pipeline, "SUPERWHISPER_TIMEOUT", 300)
        assert attempt_timeout_budget({"processed": {}}) == 300

    def test_smaller_per_attempt_cap_wins_over_dependency_down(self, monkeypatch):
        monkeypatch.setattr(pipeline, "PER_ATTEMPT_BUDGET_S", 300)
        state = {"processed": {}, "circuit_breaker": {"dependency_down": True}}
        assert attempt_timeout_budget(state) == 300

    def test_selection_does_not_mutate_state(self):
        state = {"processed": {}, "circuit_breaker": {"dependency_down": False}}
        before = json.dumps(state, sort_keys=True)
        attempt_timeout_budget(state)
        assert json.dumps(state, sort_keys=True) == before


# --- LAG-1373: the capped attempt and the proof-of-life exemption ---------------------


class TestProcessAudioCappedAttempt:
    def test_hung_file_without_proof_of_life_stops_at_1800s_and_next_file_starts(self, recordings_dir, clock):
        _accepted_but_silent(recordings_dir, clock)
        state = {"processed": {}}
        start = clock.now

        assert _process(state, _FAKE_PATH, _FAKE_TS) == (False, None)
        assert _ATTEMPT <= clock.now - start < _ATTEMPT + 2 * _POLL
        first = state["processed"][_FAKE_PATH]
        assert first["status"] == "failed_retry"
        assert first["outcome"] == OUTCOME_TIMEOUT
        assert first["attempt_budget_s"] == _ATTEMPT
        assert f"within {_ATTEMPT}s" in first["error"]

        # The queue moves on: the next file runs and completes in the same process.
        clock.on_tick.clear()
        second_start = clock.now
        finished = {"done": False}

        def finish(c: FakeClock) -> None:
            if c.now - second_start >= 90 and not finished["done"]:
                finished["done"] = True
                _write_session(
                    recordings_dir,
                    "next",
                    c.now,
                    {"duration": 0, "llmResult": _RESULT},
                )

        clock.on_tick.append(finish)
        assert _process(state, _FAKE_PATH_2, _FAKE_TS_2) == (True, "WORK")
        second = state["processed"][_FAKE_PATH_2]
        assert second["status"] == "complete"
        assert second["outcome"] == OUTCOME_SUCCESS

    def test_long_transcription_with_in_flight_marker_extends_to_full_timeout(self, recordings_dir, clock, capsys):
        """A genuine 2 h 44 m meeting is still running at 1800 s: the in-flight
        LLM pass is proof of life, so the capped attempt extends to 3600 s."""
        start = clock.now
        finished = {"done": False}

        def progress(c: FakeClock) -> None:
            elapsed = c.now - start
            if not (recordings_dir / "long").exists():
                _write_session(recordings_dir, "long", c.now, {"duration": 0, "languageModelProcessingTime": 1})
            elif elapsed >= 2500 and not finished["done"]:
                finished["done"] = True
                _write_session(
                    recordings_dir,
                    "long",
                    c.now,
                    {"duration": 0, "languageModelProcessingTime": 1, "llmResult": _RESULT},
                )

        clock.on_tick.append(progress)
        state = {"processed": {}}
        assert _process(state) == (True, "WORK")
        assert _ATTEMPT < clock.now - start < _FULL
        assert state["processed"][_FAKE_PATH]["outcome"] == OUTCOME_SUCCESS
        out = capsys.readouterr().out
        assert "per-attempt budget" in out
        assert "LLM pass in flight" in out

    def test_in_flight_marker_is_still_bounded_by_the_full_timeout(self, recordings_dir, clock):
        start = clock.now
        _write_session(recordings_dir, "stuck", start + 1, {"duration": 0, "languageModelProcessingTime": 1})
        state = {"processed": {}}
        assert _process(state) == (False, None)
        assert _FULL <= clock.now - start < _FULL + 2 * _POLL
        assert state["processed"][_FAKE_PATH]["attempt_budget_s"] == _ATTEMPT


class TestProcessAudioPricingLog:
    def _run(self, state: dict, *, wait_side_effect=None, wait_return=None):
        with (
            patch("pipeline.get_audio_duration_ms", return_value=None),
            patch("pipeline.switch_superwhisper_mode"),
            patch("pipeline.handoff_to_superwhisper", return_value=1.0),
            patch(
                "pipeline.wait_for_superwhisper_result", side_effect=wait_side_effect, return_value=wait_return
            ) as wait,
            patch("pipeline.save_output", return_value="/tmp/test-work/x.md"),
            patch("pipeline.save_state"),
            patch("pipeline._notify_dependency_down"),
        ):
            result = process_audio(_FAKE_PATH, _FAKE_TS, state)
        return result, wait

    def test_capped_attempt_is_logged_and_recorded(self, capsys):
        state: dict = {"processed": {}}
        _, wait = self._run(state, wait_side_effect=TimeoutError("nothing"))
        assert wait.call_args.kwargs["timeout"] == _ATTEMPT
        assert state["processed"][_FAKE_PATH]["attempt_budget_s"] == _ATTEMPT
        out = capsys.readouterr().out
        assert "per-attempt budget" in out
        assert f"{_ATTEMPT}s" in out

    def test_dependency_down_price_is_logged_and_recorded(self, capsys):
        state = {"processed": {}, "circuit_breaker": {"dependency_down": True}}
        _, wait = self._run(state, wait_side_effect=TimeoutError("nothing"))
        assert wait.call_args.kwargs["timeout"] == _FAST
        assert state["processed"][_FAKE_PATH]["attempt_budget_s"] == _FAST
        out = capsys.readouterr().out
        assert "dependency_down" in out
        assert f"{_FAST}s" in out

    def test_disabled_cap_leaves_the_full_budget_silent(self, monkeypatch, capsys):
        monkeypatch.setattr(pipeline, "PER_ATTEMPT_BUDGET_S", 0)
        state: dict = {"processed": {}}
        _, wait = self._run(state, wait_side_effect=TimeoutError("nothing"))
        assert wait.call_args.kwargs["timeout"] == _FULL
        assert state["processed"][_FAKE_PATH]["attempt_budget_s"] == _FULL
        out = capsys.readouterr().out
        assert "budget" not in out

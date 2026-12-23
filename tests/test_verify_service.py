"""Subprocess tests for scripts/verify_service.sh (LAG-921, LAG-1388..1392).

The checker is exercised end-to-end as a black box: fake `plutil`, `scutil`,
`launchctl`, `osascript`, and `df` commands are placed first on PATH, and every
path/threshold is driven through VERIFY_* env overrides in a throwaway tree.
The real preflight.sh handles the availability and disk-space verbs so the
reuse contract (PF-17/PF-18 -> exit 11/18) is tested against the real code.
"""

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).parents[1]
SCRIPT = PROJECT_DIR / "scripts" / "verify_service.sh"
PREFLIGHT = PROJECT_DIR / "preflight.sh"

HEALTHY_FREE_KIB = 50 * 1024 * 1024  # 50 GiB
LOW_FREE_KIB = 1024 * 1024  # 1 GiB, below the PF-18 2 GiB floor
DEAD_PID = "99999999"
LABEL = "com.alex.transcriber"

IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

FAKE_PLUTIL = """#!/bin/sh
rc="${FAKE_PLUTIL_RC:-0}"
if [ "$rc" != "0" ]; then
  echo "invalid plist: $*" >&2
fi
exit "$rc"
"""

FAKE_SCUTIL = """#!/bin/sh
if [ "${FAKE_SCUTIL_NO_USER:-0}" = "1" ]; then
  printf '<dictionary> {\\n  Name : loginwindow\\n  UID : 0\\n}\\n'
else
  printf '<dictionary> {\\n  Name : %s\\n  UID : %s\\n}\\n' \
    "${FAKE_SCUTIL_NAME:-alex}" "${FAKE_SCUTIL_UID:-501}"
fi
"""

FAKE_LAUNCHCTL = """#!/bin/sh
mode="${FAKE_LAUNCHCTL_MODE:-running}"
if [ "$1" = "print" ]; then
  case "$mode" in
    not_loaded)
      echo "Could not find service" >&2
      exit 113
      ;;
    loaded_no_pid)
      printf 'gui/501/com.alex.transcriber = {\\n\\tstate = not running\\n}\\n'
      exit 0
      ;;
    dead_pid)
      printf 'gui/501/com.alex.transcriber = {\\n\\tstate = running\\n\\tpid = %s\\n}\\n' \
        "${FAKE_LAUNCHCTL_PID:-99999999}"
      exit 0
      ;;
    running)
      printf 'gui/501/com.alex.transcriber = {\\n\\tstate = running\\n\\tpid = %s\\n}\\n' \
        "${FAKE_LAUNCHCTL_PID:-1}"
      exit 0
      ;;
  esac
fi
exit 0
"""

FAKE_OSASCRIPT = """#!/bin/sh
printf '%s\\n' "${FAKE_OSASCRIPT_OUTPUT:-true}"
exit "${FAKE_OSASCRIPT_RC:-0}"
"""

FAKE_DF = """#!/bin/sh
free="${FAKE_DF_FREE_KIB:-52428800}"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n'
printf '/dev/fake 100000000 0 %s 0%% %s\\n' "$free" "${FAKE_DF_MOUNT:-/Volumes/Fake}"
"""

VALID_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>Label</key><string>com.alex.transcriber</string></dict></plist>
"""


def write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def snapshot(root: Path) -> dict[str, tuple]:
    """Content + metadata snapshot used to prove the verifier mutates nothing."""
    result: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if path.is_dir():
            result[rel] = ("dir", mode, info.st_mtime_ns)
        elif path.is_symlink():
            result[rel] = ("link", os.readlink(path))
        else:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            result[rel] = ("file", mode, info.st_size, digest, info.st_mtime_ns)
    return result


class Harness:
    """A fake healthy host: shims on PATH plus temp service files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        self.shim_bin = root / "shim_bin"
        self.shim_bin.mkdir()

        self.plist = self.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text(VALID_PLIST, encoding="utf-8")

        self.heartbeat = self.home / ".superwhisper_transcriber_heartbeat.json"
        self.state = self.home / ".superwhisper_transcriber_state.json"
        self.recordings = self.home / "Documents" / "superwhisper" / "recordings"
        self.recordings.mkdir(parents=True)

        self.output_a = root / "outputs" / "default"
        self.output_a.mkdir(parents=True)
        # Does not exist yet; its nearest existing ancestor (outputs/) is writable.
        self.output_nested = root / "outputs" / "future" / "deep"

        write_executable(self.shim_bin / "plutil", FAKE_PLUTIL)
        write_executable(self.shim_bin / "scutil", FAKE_SCUTIL)
        write_executable(self.shim_bin / "launchctl", FAKE_LAUNCHCTL)
        write_executable(self.shim_bin / "osascript", FAKE_OSASCRIPT)
        write_executable(self.shim_bin / "df", FAKE_DF)

        self.write_state()
        self.write_heartbeat()

        env = {
            key: value for key, value in os.environ.items() if not key.startswith(("VERIFY_", "PREFLIGHT_", "FAKE_"))
        }
        env.update(
            {
                "HOME": str(self.home),
                "PATH": f"{self.shim_bin}:/usr/bin:/bin",
                "VERIFY_PYTHON": sys.executable,
                "VERIFY_PLIST": str(self.plist),
                "VERIFY_LABEL": LABEL,
                "VERIFY_PREFLIGHT": str(PREFLIGHT),
                "VERIFY_HEARTBEAT": str(self.heartbeat),
                "VERIFY_STATE": str(self.state),
                "VERIFY_RECORDINGS_DIR": str(self.recordings),
                "VERIFY_OUTPUT_ROOTS": f"{self.output_a}:{self.output_nested}",
                "VERIFY_HEARTBEAT_MAX_AGE_S": "300",
                "VERIFY_HEARTBEAT_SCHEMA": "2",
                "VERIFY_BACKLOG_MAX_AGE_H": "120",
                "PREFLIGHT_SCUTIL": str(self.shim_bin / "scutil"),
                "PREFLIGHT_LAUNCHCTL": str(self.shim_bin / "launchctl"),
                "PREFLIGHT_DF": str(self.shim_bin / "df"),
                "PREFLIGHT_DISK_PATH": str(self.home),
                "PREFLIGHT_NOTIFY": "0",
                "FAKE_LAUNCHCTL_PID": str(os.getpid()),
                "FAKE_DF_FREE_KIB": str(HEALTHY_FREE_KIB),
            }
        )
        self.env = env

    def write_heartbeat(self, *, age_s: float = 0, **overrides) -> Path:
        payload = {
            "schema": 2,
            "pid": os.getpid(),
            "phase": "scanning",
            "writer": "daemon",
            "cycle": 1,
            "pending_count": 0,
            "oldest_pending_age_h": None,
        }
        payload.update(overrides)
        self.heartbeat.write_text(json.dumps(payload), encoding="utf-8")
        if age_s:
            stamp = __import__("time").time() - age_s
            os.utime(self.heartbeat, (stamp, stamp))
        return self.heartbeat

    def write_state(self, payload: object | None = None, *, raw: str | None = None) -> Path:
        if raw is not None:
            self.state.write_text(raw, encoding="utf-8")
        else:
            self.state.write_text(json.dumps({"processed": {}} if payload is None else payload), encoding="utf-8")
        return self.state

    def run(self, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["/bin/bash", str(SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(PROJECT_DIR),
            timeout=60,
        )


@pytest.fixture
def host(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def assert_failure(result: subprocess.CompletedProcess, code: int, *needles: str) -> None:
    assert result.returncode == code, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "REMEDIATION:" in output
    for needle in needles:
        assert needle in output, f"expected {needle!r} in:\n{output}"


def test_script_has_valid_bash_syntax() -> None:
    result = subprocess.run(["/bin/bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_script_is_executable() -> None:
    assert os.access(SCRIPT, os.X_OK)


def test_healthy_host_exits_zero_with_one_line_summary(host: Harness) -> None:
    result = host.run()
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("OK: transcriber healthy")
    assert f"pid={os.getpid()}" in lines[0]
    assert "pending=0" in lines[0]
    assert "oldest_pending_age_h=none" in lines[0]
    assert "REMEDIATION" not in result.stdout + result.stderr
    assert result.stderr == ""


def test_run_mutates_no_files(host: Harness) -> None:
    before = snapshot(host.root)
    healthy = host.run()
    assert healthy.returncode == 0, healthy.stdout + healthy.stderr
    assert snapshot(host.root) == before

    failing = host.run({"FAKE_PLUTIL_RC": "1"})
    assert failing.returncode == 10
    assert snapshot(host.root) == before


# ── 10: plist lint ─────────────────────────────────────────────────────────
def test_invalid_plist_exits_10(host: Harness) -> None:
    result = host.run({"FAKE_PLUTIL_RC": "1"})
    assert_failure(
        result,
        10,
        "plutil -lint failed",
        str(host.plist),
        "docs/launchd/com.alex.transcriber.plist.template",
    )


def test_missing_plist_exits_10(host: Harness) -> None:
    host.plist.unlink()
    result = host.run()
    assert_failure(result, 10, "daemon plist missing", str(host.plist))


# ── 11: availability contract (PF-17 reuse) ────────────────────────────────
def test_no_console_user_exits_11_preserving_preflight_text(host: Harness) -> None:
    result = host.run({"FAKE_SCUTIL_NO_USER": "1"})
    assert_failure(
        result,
        11,
        "no console user",
        "Log in at the Mac's console",
        "preflight.sh availability",
    )


def test_job_not_loaded_exits_11_preserving_preflight_text(host: Harness) -> None:
    result = host.run({"FAKE_LAUNCHCTL_MODE": "not_loaded"})
    assert_failure(result, 11, "not loaded", "Bootstrap it:", "launchctl bootstrap")


# ── 12: live daemon PID ────────────────────────────────────────────────────
def test_loaded_but_not_running_exits_12(host: Harness) -> None:
    result = host.run({"FAKE_LAUNCHCTL_MODE": "loaded_no_pid"})
    assert_failure(result, 12, "loaded but not running", "launchctl kickstart -k")


def test_dead_pid_exits_12(host: Harness) -> None:
    result = host.run({"FAKE_LAUNCHCTL_MODE": "dead_pid", "FAKE_LAUNCHCTL_PID": DEAD_PID})
    assert_failure(result, 12, f"dead pid {DEAD_PID}", "launchctl kickstart -k")


def test_live_pid_passes(host: Harness) -> None:
    result = host.run({"FAKE_LAUNCHCTL_PID": str(os.getpid())})
    assert result.returncode == 0, result.stdout + result.stderr


# ── 13: heartbeat ──────────────────────────────────────────────────────────
def test_missing_heartbeat_exits_13(host: Harness) -> None:
    host.heartbeat.unlink()
    result = host.run()
    assert_failure(result, 13, "heartbeat file missing", str(host.heartbeat), "launchctl kickstart")


def test_unreadable_heartbeat_exits_13(host: Harness, tmp_path: Path) -> None:
    directory = tmp_path / "heartbeat-as-dir"
    directory.mkdir()
    result = host.run({"VERIFY_HEARTBEAT": str(directory)})
    assert_failure(result, 13, "heartbeat file unreadable", str(directory))


def test_stale_heartbeat_exits_13(host: Harness) -> None:
    host.write_heartbeat(age_s=900)
    result = host.run({"VERIFY_HEARTBEAT_MAX_AGE_S": "300"})
    assert_failure(result, 13, "heartbeat stale", "900")


def test_stale_threshold_is_env_overridable(host: Harness) -> None:
    host.write_heartbeat(age_s=30)
    result = host.run({"VERIFY_HEARTBEAT_MAX_AGE_S": "10"})
    assert_failure(result, 13, "heartbeat stale")
    healthy = host.run({"VERIFY_HEARTBEAT_MAX_AGE_S": "300"})
    assert healthy.returncode == 0, healthy.stdout + healthy.stderr


def test_unknown_heartbeat_schema_exits_13(host: Harness) -> None:
    host.write_heartbeat(schema=1)
    result = host.run()
    assert_failure(result, 13, "unknown schema", "schema=1", "expected 2")


def test_fatal_heartbeat_exits_13(host: Harness) -> None:
    host.write_heartbeat(phase="fatal", fatal_reason="disk-io-failure")
    result = host.run()
    assert_failure(result, 13, "fatal phase", "disk-io-failure")


def test_corrupt_heartbeat_exits_13(host: Harness) -> None:
    host.heartbeat.write_text("{not-json", encoding="utf-8")
    result = host.run()
    assert_failure(result, 13, "heartbeat file unreadable")


# ── 14: state ──────────────────────────────────────────────────────────────
def test_missing_state_exits_14(host: Harness) -> None:
    host.state.unlink()
    result = host.run()
    assert_failure(result, 14, "state file missing", str(host.state))


def test_corrupt_state_exits_14(host: Harness) -> None:
    host.write_state(raw="{broken json")
    result = host.run()
    assert_failure(result, 14, "state file corrupt", str(host.state))


def test_non_object_processed_field_exits_14(host: Harness) -> None:
    host.write_state({"processed": ["not", "an", "object"]})
    result = host.run()
    assert_failure(result, 14, "non-object processed field", str(host.state))


def test_non_object_state_root_exits_14(host: Harness) -> None:
    host.write_state([1, 2, 3])
    result = host.run()
    assert_failure(result, 14, "state file corrupt")


def test_healthy_state_passes(host: Harness) -> None:
    host.write_state({"processed": {"/a.m4a": {"status": "complete"}}})
    result = host.run()
    assert result.returncode == 0, result.stdout + result.stderr


# ── 19: pending backlog horizon ────────────────────────────────────────────
def test_oldest_pending_over_threshold_exits_19(host: Harness) -> None:
    host.write_heartbeat(pending_count=3, oldest_pending_age_h=130.0)
    result = host.run({"VERIFY_BACKLOG_MAX_AGE_H": "120"})
    assert_failure(result, 19, "oldest pending recording is 130h old", "limit 120h", "catchup")


def test_backlog_threshold_is_env_overridable(host: Harness) -> None:
    host.write_heartbeat(pending_count=1, oldest_pending_age_h=130.0)
    relaxed = host.run({"VERIFY_BACKLOG_MAX_AGE_H": "200"})
    assert relaxed.returncode == 0, relaxed.stdout + relaxed.stderr
    strict = host.run({"VERIFY_BACKLOG_MAX_AGE_H": "100"})
    assert_failure(strict, 19, "130h old", "limit 100h")


def test_healthy_pending_age_passes(host: Harness) -> None:
    host.write_heartbeat(pending_count=1, oldest_pending_age_h=2.5)
    result = host.run()
    assert result.returncode == 0, result.stdout + result.stderr


# ── 15: Superwhisper running ───────────────────────────────────────────────
def test_superwhisper_not_running_exits_15(host: Harness) -> None:
    result = host.run({"FAKE_OSASCRIPT_OUTPUT": "false"})
    assert_failure(result, 15, "Superwhisper is not running", "open -a Superwhisper")


def test_superwhisper_probe_error_exits_15(host: Harness) -> None:
    result = host.run({"FAKE_OSASCRIPT_RC": "1", "FAKE_OSASCRIPT_OUTPUT": ""})
    assert_failure(result, 15, "Superwhisper is not running")


def test_superwhisper_true_passes(host: Harness) -> None:
    result = host.run({"FAKE_OSASCRIPT_OUTPUT": "TRUE"})
    assert result.returncode == 0, result.stdout + result.stderr


# ── 16: recordings directory ───────────────────────────────────────────────
def test_missing_recordings_dir_exits_16(host: Harness, tmp_path: Path) -> None:
    missing = tmp_path / "no-such-recordings"
    result = host.run({"VERIFY_RECORDINGS_DIR": str(missing)})
    assert_failure(result, 16, "recordings directory missing or unreadable", str(missing), "Full Disk Access")


@pytest.mark.skipif(IS_ROOT, reason="root bypasses permission bits")
def test_unreadable_recordings_dir_exits_16(host: Harness) -> None:
    host.recordings.chmod(0o000)
    try:
        result = host.run()
        assert_failure(result, 16, "recordings directory missing or unreadable", str(host.recordings))
    finally:
        host.recordings.chmod(0o755)


# ── 17: output roots writable via nearest ancestor ─────────────────────────
def test_healthy_nonexistent_output_root_resolves_to_writable_ancestor(host: Harness) -> None:
    # host.output_nested does not exist; outputs/ does and is writable.
    assert not host.output_nested.exists()
    result = host.run()
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(IS_ROOT, reason="root bypasses permission bits")
def test_first_failing_output_root_is_named_with_remediation(host: Harness, tmp_path: Path) -> None:
    bad_first = tmp_path / "readonly-first"
    bad_second = tmp_path / "readonly-second"
    bad_first.mkdir()
    bad_second.mkdir()
    bad_first.chmod(0o555)
    bad_second.chmod(0o555)
    try:
        roots = f"{host.output_a}:{bad_first}:{bad_second}"
        result = host.run({"VERIFY_OUTPUT_ROOTS": roots})
        assert_failure(result, 17, f"output root not writable: {bad_first}", str(bad_first))
        assert str(bad_second) not in result.stdout + result.stderr
        remediation = next(line for line in result.stdout.splitlines() if line.startswith("REMEDIATION:"))
        assert str(bad_first) in remediation
    finally:
        bad_first.chmod(0o755)
        bad_second.chmod(0o755)


@pytest.mark.skipif(IS_ROOT, reason="root bypasses permission bits")
def test_output_root_resolves_through_nearest_existing_ancestor(host: Harness, tmp_path: Path) -> None:
    readonly = tmp_path / "readonly-parent"
    readonly.mkdir()
    readonly.chmod(0o555)
    failing_root = readonly / "deep" / "nested"
    try:
        result = host.run({"VERIFY_OUTPUT_ROOTS": str(failing_root)})
        assert_failure(
            result,
            17,
            f"output root not writable: {failing_root}",
            f"nearest existing ancestor: {readonly}",
        )
    finally:
        readonly.chmod(0o755)


def test_output_root_that_is_a_file_exits_17(host: Harness, tmp_path: Path) -> None:
    not_a_dir = tmp_path / "output-file"
    not_a_dir.write_text("x", encoding="utf-8")
    result = host.run({"VERIFY_OUTPUT_ROOTS": str(not_a_dir)})
    assert_failure(result, 17, f"output root not writable: {not_a_dir}", f"nearest existing ancestor: {not_a_dir}")


# ── 18: disk floor (PF-18 reuse) ───────────────────────────────────────────
def test_disk_below_floor_exits_18_with_preflight_remediation(host: Harness) -> None:
    result = host.run({"FAKE_DF_FREE_KIB": str(LOW_FREE_KIB)})
    assert_failure(
        result,
        18,
        "below the 2.0 GiB floor",
        "cleanup-recordings",
        "docs/runbooks/enospc.md",
    )


def test_disk_healthy_passes(host: Harness) -> None:
    result = host.run({"FAKE_DF_FREE_KIB": str(HEALTHY_FREE_KIB)})
    assert result.returncode == 0, result.stdout + result.stderr


# ── Healthy end-to-end with the full contract exercised ────────────────────
def test_healthy_end_to_end_summary_with_pending_and_backlog(host: Harness) -> None:
    host.write_heartbeat(pending_count=2, oldest_pending_age_h=12.5)
    result = host.run()
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1
    assert "pending=2" in lines[0]
    assert "oldest_pending_age_h=12.5" in lines[0]
    assert "disk=OK" in lines[0]

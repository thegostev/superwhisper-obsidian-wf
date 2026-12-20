"""Lint all launchd deployment templates without loading a service (LAG-922)."""

import plistlib
import subprocess
import sys
from pathlib import Path
from xml.parsers.expat import ExpatError

import pytest

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "docs" / "launchd"
DAEMON = "com.alex.transcriber.plist.template"
PERIODIC = {
    "com.alex.transcriber.watchdog.plist.template": 300,
    "com.alex.transcriber.supervisor.plist.template": 60,
}
TEMPLATES = sorted(set(TEMPLATE_DIR.glob("*.plist")) | set(TEMPLATE_DIR.glob("*.plist.template")))


def assert_valid_plist(path: Path) -> None:
    """Use native syntax validation on macOS and check the service contract everywhere."""
    if sys.platform == "darwin":
        result = subprocess.run(
            ["/usr/bin/plutil", "-lint", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        assert result.returncode == 0, f"{path.name}: plutil -lint failed: {result.stdout} {result.stderr}"

    try:
        job = plistlib.loads(path.read_bytes())
    except (plistlib.InvalidFileException, ExpatError, ValueError) as error:
        raise AssertionError(f"{path.name}: invalid plist: {error}") from error
    assert isinstance(job, dict), f"{path.name}: launchd plist must be a dictionary"
    assert job.get("RunAtLoad") is True, f"{path.name}: RunAtLoad must be true"

    # The known periodic jobs must remain periodic even if StartInterval is
    # accidentally deleted. Future periodic jobs use the same contract.
    if path.name in PERIODIC or (path.name != DAEMON and "StartInterval" in job):
        interval = job.get("StartInterval")
        assert type(interval) is int and interval > 0, f"{path.name}: StartInterval must be a positive integer"
        if path.name in PERIODIC:
            assert interval == PERIODIC[path.name], f"{path.name}: StartInterval must be {PERIODIC[path.name]}"
        assert "KeepAlive" not in job, f"{path.name}: periodic jobs must not use KeepAlive"
    else:
        assert "StartInterval" not in job, f"{path.name}: long-running daemon must not use StartInterval"
        keepalive = job.get("KeepAlive")
        assert isinstance(keepalive, dict) and keepalive.get("SuccessfulExit") is False, (
            f"{path.name}: KeepAlive.SuccessfulExit must be false"
        )
        assert job.get("ProcessType") == "Interactive", f"{path.name}: ProcessType must be Interactive"
        throttle = job.get("ThrottleInterval")
        assert type(throttle) is int and throttle >= 10, f"{path.name}: ThrottleInterval must be at least 10 seconds"


def test_required_templates_exist() -> None:
    missing = {DAEMON, *PERIODIC} - {path.name for path in TEMPLATES}
    assert not missing, f"Missing launchd templates: {sorted(missing)}"


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda path: path.name)
def test_committed_plist_is_valid(path: Path) -> None:
    assert_valid_plist(path)


def test_malformed_plist_rejected(tmp_path: Path) -> None:
    broken = tmp_path / DAEMON
    broken.write_text("<plist><dict><key>RunAtLoad</key>", encoding="utf-8")
    with pytest.raises(AssertionError, match=r"(?:plutil -lint failed|invalid plist)"):
        assert_valid_plist(broken)


@pytest.mark.parametrize(
    ("name", "key"),
    [
        (DAEMON, "RunAtLoad"),
        (DAEMON, "KeepAlive"),
        (DAEMON, "ProcessType"),
        (DAEMON, "ThrottleInterval"),
        *((name, key) for name in PERIODIC for key in ("RunAtLoad", "StartInterval")),
    ],
)
def test_missing_required_key_rejected(tmp_path: Path, name: str, key: str) -> None:
    job = plistlib.loads((TEMPLATE_DIR / name).read_bytes())
    del job[key]
    broken = tmp_path / name
    broken.write_bytes(plistlib.dumps(job))
    with pytest.raises(AssertionError, match=key):
        assert_valid_plist(broken)


@pytest.mark.parametrize("name", PERIODIC)
def test_periodic_job_with_keepalive_rejected(tmp_path: Path, name: str) -> None:
    job = plistlib.loads((TEMPLATE_DIR / name).read_bytes())
    job["KeepAlive"] = True
    broken = tmp_path / name
    broken.write_bytes(plistlib.dumps(job))
    with pytest.raises(AssertionError, match="periodic jobs must not use KeepAlive"):
        assert_valid_plist(broken)


def test_future_daemon_without_required_keys_rejected(tmp_path: Path) -> None:
    broken = tmp_path / "com.example.future.plist.template"
    broken.write_bytes(plistlib.dumps({"Label": "com.example.future", "RunAtLoad": True}))
    with pytest.raises(AssertionError, match="KeepAlive.SuccessfulExit"):
        assert_valid_plist(broken)

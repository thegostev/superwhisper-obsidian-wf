"""Shared pipeline: Superwhisper handoff, parsing, file I/O, state management.

All entry points (daemon, on-demand CLI, maintenance CLI) import from here.
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from config import (
    CIRCUIT_BREAKER_NOTIFY_COOLDOWN,
    CIRCUIT_BREAKER_THRESHOLD,
    DEPENDENCY_DOWN_ATTEMPT_TIMEOUT,
    DISK_MIN_FREE_GB,
    FOLDERS,
    HEARTBEAT_FILE,
    MAX_RETRIES,
    MIN_AUDIO_DURATION_S,
    PER_ATTEMPT_BUDGET_S,
    STATE_FILE,
    SUPERWHISPER_ACCEPT_TIMEOUT,
    SUPERWHISPER_AUTO_RELAUNCH,
    SUPERWHISPER_MODE_KEY,
    SUPERWHISPER_POLL_INTERVAL,
    SUPERWHISPER_RECORDINGS_DIR,
    SUPERWHISPER_RELAUNCH_COOLDOWN,
    SUPERWHISPER_TIMEOUT,
)
from media_preflight import MediaPreflightError, MediaTooShortError, preflight_media
from superwhisper_client import Segment, superwhisper_lock

TIMESTAMP_FORMAT = "%y-%m-%d %H.%M"

# ── Heartbeat (ADR 0009, spec HB-*) ────────────────────────────────────────
# The heartbeat file is the daemon's liveness signal: written only by Python
# code executing inside the running daemon, so a dyld-aborting interpreter can
# never produce one. Staleness of the FILE MTIME (not the embedded timestamps)
# is what health_check.py judges; updated_at/started_at are diagnostic.
HEARTBEAT_SCHEMA_VERSION = 2  # v2 (LAG-910, DS-6): adds disk_free_bytes/recordings_bytes/disk_free_gb/disk_volumes
HEARTBEAT_MIN_INTERVAL = 15.0  # HB-8: self-throttle so call sites need not reason about write amplification
HEARTBEAT_WRITE_FAILURE_WARN_THRESHOLD = 4  # HB-10: consecutive failures before the runbook warning
HEARTBEAT_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"  # HB-9: RFC 3339 UTC with explicit offset
STARTUP_GAP_THRESHOLD_S = 3600.0  # LAG-908: report absences longer than one hour
STARTUP_GAP_NOTIFY_COOLDOWN_S = 3600.0  # Persistent across daemon restart loops
STARTUP_GAP_NOTIFY_TITLE = "Transcriber startup gap"

# HB-12 (LAG-675): who wrote this heartbeat. Ops scripts (on-demand runs,
# redrives, salvage) reach this writer through the shared pipeline functions and
# so refresh the very file the watchdog reads — during the 26-09-16 forensics a
# heartbeat refreshed that way looked like proof of life. The default is
# "manual" on purpose: only the daemon entry point declares itself, so a caller
# that forgets to declare cannot masquerade as the daemon.
HEARTBEAT_WRITERS: tuple[str, ...] = ("daemon", "manual")
DEFAULT_HEARTBEAT_WRITER = "manual"

# Writer state (module-level because write_heartbeat is called from many call
# sites that must not thread state through). Tests reset these via the
# fresh_writer_state fixture in tests/unit/test_heartbeat.py.
_heartbeat_last_write: float = 0.0
_heartbeat_failures: int = 0
_heartbeat_started_at: float | None = None
_heartbeat_context: dict[str, int] = {"cycle": 0, "failed_permanent": 0, "state_complete": 0}
_heartbeat_writer: str = DEFAULT_HEARTBEAT_WRITER
_heartbeat_dependency_down: bool = False  # CB-6 (LAG-801): last known breaker flag
_heartbeat_last_outcome: str | None = None  # CB-13 (LAG-802): last classified attempt outcome
_heartbeat_last_gap_s: float | None = None  # LAG-908: age of the heartbeat replaced at daemon startup
# HB-13 (LAG-807): the attempt process_audio is running right now, or None.
# Shape: {"path": str, "attempt": int, "started": epoch float}.
_heartbeat_in_flight: dict | None = None

# CB-21 (LAG-807): per-file status while an attempt is running. Persisted at
# attempt start, so a crash inside the wait leaves a truthful attempt count.
# Not terminal, so discovery re-queues an abandoned attempt.
STATUS_IN_PROGRESS = "in_progress"

# STB-10 (LAG-916): a clip below the minimum audio duration is recorded as
# ``ignored`` — deliberately terminal, because re-queueing a 1 s JPR stub every
# scan cycle is the bug this status exists to prevent. Discovery treats it
# like the other terminal statuses; redrive can still force the path.
STATUS_IGNORED = "ignored"
TERMINAL_STATUSES = frozenset({"complete", "failed_permanent", STATUS_IGNORED})

# HB-14 (LAG-814): last iCloud placeholder count {"total", "by_date_dir"}; None until first count.
_heartbeat_icloud_placeholders: dict | None = None
_heartbeat_icloud_downloads_requested: int = 0  # IC-5 (LAG-813): latest preflight pass

# HB-16 (LAG-915): the pending queue's depth and the oldest recording's age.
# None until the daemon's first scan-cycle sample; the pair is updated together
# so an empty queue (0, None) cannot leave a stale age behind.
_heartbeat_pending_count: int | None = None
_heartbeat_oldest_pending_age_h: float | None = None

# HB-14: Just Press Record recordings not yet downloaded by iCloud exist only as
# `.<name>.m4a.icloud` stubs. Matching is on the file NAME only: a substring test
# on the full path is the known path-scope trap.
ICLOUD_PLACEHOLDER_SUFFIX = ".icloud"
AUDIO_EXT = ".m4a"

# Output-contract markers emitted by the Superwhisper Custom Mode prompt.
# The parser reads the header lines; everything after is the analysis body.
CATEGORY_HEADER = "CATEGORY:"
FILENAME_HEADER = "FILENAME:"
CATEGORY_SECTION_MARKER = "---CATEGORY---"  # section-marker fallback format
# Obsidian forbids `: [ ] # ^ | \ * " ? < >` in file names — they break wikilinks
# (``[``/``]``), headers/anchors (``#``), table cells (``|``), link syntax (``<``/``>``),
# and block refs (``^``). The LLM emits FILENAME: from arbitrary meeting titles, so we
# map `/ \ :` → `- - .` and delete `? " * [ ] # ^ | < >`. CATEGORY: values are already
# non-ASCII-stripped before folder lookup; this table protects the FILENAME path.
_FILENAME_SANITIZE = str.maketrans("/\\:", "--.", '?"*[]#^|<>')

DEFAULT_CATEGORY = "DEFAULT"
DEFAULT_FILENAME = "Unknown Meeting"

MARKDOWN_EXT = ".md"
ANALYSIS_SUFFIX = " - Analysis.md"  # legacy two-file output, skipped during indexing
TIMESTAMP_KEY_LENGTH = 14  # leading chars of a filename forming the "YY-MM-DD HH.MM" key

MDLS_TIMEOUT_SECONDS = 5  # macOS metadata lookup

# Just Press Record names iCloud-synced files using CET (UTC+1) year-round, ignoring
# Norway's DST (CEST in summer = UTC+2). A Jul 14:31 CEST meeting gets filename "13-31-25".
# Parsing the filename as naive local time silently shifts output .md filenames 1 hour
# behind in summer. JPR_FIXED_CET is the fixed UTC+1 offset; OSLO_TZ is the user's zone.
JPR_FIXED_CET = timezone(timedelta(hours=1))
OSLO_TZ = ZoneInfo("Europe/Oslo")
MODE_SWITCH_SETTLE_SECONDS = 1.0  # let Superwhisper apply the mode before handoff
FILE_STABILITY_WAIT_SECONDS = 2  # iCloud sync settle check
RECORDING_STABILITY_POLLS = 10  # consecutive polls with unchanged mtime → recording is done

# R5: write-stability check — require N consecutive polls with unchanged mtime AND
# unchanged llmResult byte length before returning CATEGORY text. Prevents truncated
# reads when Superwhisper is still appending to llmResult mid-stream.
WRITE_STABILITY_POLLS = 2

# R3: duration-based correlation tolerance. Recording dirs whose `duration` field
# differs from the source audio's duration by more than this fraction are skipped
# during result polling. Each recording dir's duration is set by Superwhisper from
# the source audio, so a correct match is within a few ms; a wrong match (off-by-one
# shift to another handoff's recording) is off by minutes.
DURATION_MATCH_TOLERANCE = 0.05

# R4: sentinel file written into a recording dir after its result has been consumed,
# so a later retry handoff does not re-match the same dir and write a duplicate output.
CONSUMED_SENTINEL = ".pipeline-consumed"

# R7: idle-check tuning for sequencing handoffs to Superwhisper.
SUPERWHISPER_IDLE_CHECK_INTERVAL = 1.0  # seconds between idle checks
SUPERWHISPER_IDLE_CHECK_TIMEOUT = 300  # max wait for Superwhisper to become idle

# R6: scaled poll budget for empty-stub fast-fail. Short audio needs the default 10
# polls (~15s) for stub creation + LLM warmup; long audio needs proportionally more
# for the LLM pass to even start. Bounded to keep the queue moving.
STABILITY_POLLS_FLOOR = 10
STABILITY_POLLS_CEILING = 120
STABILITY_POLLS_PER_30S = 1  # add 1 poll per 30s of audio duration

# LAG-913 (spec CB-25): class-D fast-fail. A session dir with no `meta.json` at
# all is invisible to the empty-stub tracker above, so the attempt used to burn
# the full wait budget (3600 s) while three real meetings queued behind it — the
# 2026-10-30 disk-full handoff left a 197 MB `output.wav` and no metadata. Only
# dirs created after handoff delivery are candidates (a stale stub from an
# earlier attempt is not this attempt's session), and the budget shares R6's
# 10..120 poll bounds: ~30 s for a short clip, at most ~6 min for a long meeting
# at the 3 s poll interval.
CLASS_D_FASTFAIL_POLLS_FLOOR = 10
CLASS_D_FASTFAIL_POLLS_CEILING = 120

# R8: salvage-pass re-check interval. recover_failed_permanent runs at daemon startup
# and every N scan cycles, so a stub that completes after startup is still salvaged.
SALVAGE_PASS_EVERY_N_CYCLES = 10

AFINFO_TIMEOUT_SECONDS = 10  # macOS afinfo lookup for audio duration

# LAG-805: a failed attempt's transcript (meta.json ``rawResult``) is kept in
# the state record's ``recovery`` key as triage/redrive material — never saved
# as a note. Capped so one long meeting cannot bloat the state file: ~100k
# chars covers a 2 h meeting; longer transcripts keep their head and are
# flagged ``truncated`` (the full text stays in the Superwhisper recording dir).
RAW_RESULT_MAX_CHARS = 100_000


class FatalAPIError(Exception):
    """Error that should stop the entire service (unrecoverable, e.g. misconfiguration)."""


class PermanentFileError(Exception):
    """Error specific to one file that retrying won't fix (bad format, corrupt audio, etc)."""


class SuperwhisperNotAcceptingError(TimeoutError):
    """No new Superwhisper session dir appeared within the accept window (LAG-802, CB-10/CB-11).

    A ``TimeoutError`` subclass so every existing retry path treats it as
    transient (failed_retry, re-queued next cycle); ``classify_outcome`` gives it
    its own outcome class so the failure is nameable in state, log and heartbeat.
    """


def _now_local() -> datetime:
    """Current Europe/Oslo wall-clock as a naive datetime.

    R10 contract: every datetime that flows into state or compares against another
    pipeline datetime is naive Europe/Oslo wall-clock. Using this helper (instead of
    `datetime.now()`) makes the timezone explicit so the daemon doesn't silently
    inherit the host system's tz if it ever changes.
    """
    return datetime.now(tz=OSLO_TZ).replace(tzinfo=None)


def load_state():
    if Path(STATE_FILE).exists():
        try:
            return json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            print(f"⚠️  Warning: Could not load state file, starting fresh: {e}", flush=True)
    return {"processed": {}}


def save_state(state):
    """Persist state atomically: write a temp file in the same directory, then rename.

    A non-atomic `write_text` truncates the canonical file before writing; a crash,
    SIGKILL (launchd unload), or disk-full mid-write would leave state.json empty or
    partial, and `load_state` would fall back to fresh — re-queueing every audio in
    the scan window for reprocessing. Writing to a sibling temp and `os.replace`-ing
    it into place makes the swap atomic on POSIX (same filesystem), so the canonical
    file is either the previous version or the new one, never a partial write.
    """
    state_path = Path(STATE_FILE)
    tmp = state_path.with_suffix(state_path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError as e:
        print(f"⚠️  Warning: Could not save state file: {e}", flush=True)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


# ── Disk safety (LAG-909/LAG-910, spec DS-*) ──────────────────────────────
GIB = 1024**3

# The recordings-store size walk is the expensive part of a disk snapshot and is
# diagnostic only; 60 s keeps a 15 s heartbeat throttle from walking the store
# while staying far inside the watchdog's hourly disk-alert cooldown.
RECORDINGS_BYTES_TTL = 60.0
_recordings_bytes_cache: dict | None = None


class InsufficientDiskError(Exception):
    """Free space below ``disk_min_free_gb``: no handoff this attempt (DS-2).

    Carries the snapshot that tripped the gate so the state record can name the
    free space and the floor without re-probing the filesystem.
    """

    def __init__(self, message: str, *, snapshot: dict):
        super().__init__(message)
        self.snapshot = snapshot

    @property
    def free_gb(self) -> float | None:
        return self.snapshot.get("min_free_gb")


def _disk_anchor(path: str) -> Path | None:
    """Nearest existing ancestor of *path* — what ``disk_usage`` can probe (DS-5).

    The gate must work before the first date folder of the day exists, and an
    output root may be created on demand, so walking up to an existing parent is
    expected rather than an error.
    """
    candidate = Path(path).expanduser()
    for parent in (candidate, *candidate.parents):
        try:
            if parent.exists():
                return parent
        except OSError:
            continue
    return None


def disk_free_bytes(path: str) -> int | None:
    """Free bytes on the volume holding *path*, or None when unknowable (DS-5)."""
    anchor = _disk_anchor(path)
    if anchor is None:
        return None
    try:
        return shutil.disk_usage(anchor).free
    except OSError:
        return None


def disk_roots() -> dict[str, str]:
    """Probe roles → paths: the recordings store plus every output root (DS-1)."""
    roots = {"recordings": SUPERWHISPER_RECORDINGS_DIR}
    for category, folder in FOLDERS.items():
        roots[f"output:{category}"] = folder
    return roots


def recordings_store_bytes(path: str | None = None, *, now: float | None = None) -> int | None:
    """Bytes under the recordings store, cached for ``RECORDINGS_BYTES_TTL`` (DS-6).

    ``None`` means the walk failed; the heartbeat carries it as unknown rather
    than as a misleading zero.
    """
    global _recordings_bytes_cache
    path = SUPERWHISPER_RECORDINGS_DIR if path is None else path
    now = time.time() if now is None else now
    if (
        _recordings_bytes_cache is not None
        and _recordings_bytes_cache.get("path") == path
        and (now - _recordings_bytes_cache.get("at", 0.0)) < RECORDINGS_BYTES_TTL
    ):
        return _recordings_bytes_cache.get("bytes")
    try:
        total = sum(os.path.getsize(os.path.join(root, name)) for root, _dirs, files in os.walk(path) for name in files)
    except OSError:
        total = None
    _recordings_bytes_cache = {"path": path, "at": now, "bytes": total}
    return total


def disk_snapshot(*, roots: dict[str, str] | None = None, now: float | None = None) -> dict:
    """Probe every disk root once (DS-1/DS-5/DS-6).

    "Lowest wins": free space is the minimum across the recordings store and
    all output roots, so a tight vault volume blocks the handoff even when the
    recordings volume has room. Unprobeable roots are reported as ``None`` and
    never counted as zero — an unreadable path must not stop the service.
    """
    roots = disk_roots() if roots is None else roots
    volumes: dict[str, dict] = {}
    free_values: list[int] = []
    for role, path in roots.items():
        free = disk_free_bytes(path)
        volumes[role] = {
            "path": path,
            "free_bytes": free,
            "free_gb": None if free is None else free / GIB,
        }
        if free is not None:
            free_values.append(free)
    lowest = min(free_values) if free_values else None
    return {
        "volumes": volumes,
        "min_free_bytes": lowest,
        "min_free_gb": None if lowest is None else lowest / GIB,
        "recordings_bytes": recordings_store_bytes(now=now),
    }


def _disk_snapshot_or_unknown(*, now: float | None = None) -> tuple[dict, str | None]:
    """Return disk telemetry or an all-unknown snapshot and the failure text."""
    try:
        return disk_snapshot(now=now), None
    except Exception as error:  # noqa: BLE001 — telemetry must never stop the daemon
        snapshot: dict = {
            "volumes": {},
            "min_free_bytes": None,
            "min_free_gb": None,
            "recordings_bytes": None,
        }
        return snapshot, str(error)


def check_disk_space(*, min_free_gb: float | None = None) -> dict:
    """DS-2: refuse the handoff while the tightest root is below the floor.

    Raises:
        InsufficientDiskError: the lowest free space is below
            ``disk_min_free_gb``. The caller records ``failed_retry`` with
            ``outcome=insufficient_disk`` and retries next cycle.
    """
    floor_gb = DISK_MIN_FREE_GB if min_free_gb is None else min_free_gb
    snapshot = disk_snapshot()
    free_bytes = snapshot["min_free_bytes"]
    if free_bytes is not None and free_bytes < floor_gb * GIB:
        raise InsufficientDiskError(
            f"free space {snapshot['min_free_gb']:.2f} GiB is below disk_min_free_gb={floor_gb:.2f} GiB"
            " — no Superwhisper handoff this attempt",
            snapshot=snapshot,
        )
    return snapshot


def set_heartbeat_writer(writer: str) -> None:
    """Declare which process writes heartbeats from here on (HB-12).

    Called once by the daemon entry point. Every other caller inherits
    ``DEFAULT_HEARTBEAT_WRITER`` ("manual"), so an ops script cannot pass its
    heartbeat off as the daemon's by omission.

    Args:
        writer: One of ``HEARTBEAT_WRITERS``.

    Raises:
        ValueError: If the writer is not a known identity. This is a wiring
            mistake in an entry point, caught at startup rather than silently
            producing heartbeats the reader cannot classify.
    """
    global _heartbeat_writer
    if writer not in HEARTBEAT_WRITERS:
        raise ValueError(f"unknown heartbeat writer {writer!r}: expected one of {HEARTBEAT_WRITERS}")
    _heartbeat_writer = writer


def _in_flight_payload(now: float) -> dict | None:
    """HB-13: the heartbeat's ``in_flight`` object, or None between attempts."""
    if _heartbeat_in_flight is None:
        return None
    started = _heartbeat_in_flight["started"]
    return {
        "path": _heartbeat_in_flight["path"],
        "attempt": _heartbeat_in_flight["attempt"],
        "started_at": datetime.fromtimestamp(started, tz=timezone.utc).strftime(HEARTBEAT_TIME_FORMAT),
        "elapsed_s": max(0, int(now - started)),
    }


def _log_telemetry_event(event: str, now: float, **fields) -> None:
    """Emit one timestamped, machine-parseable daemon telemetry event."""
    timestamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime(HEARTBEAT_TIME_FORMAT)
    print(json.dumps({"event": event, "timestamp": timestamp, **fields}, sort_keys=True), flush=True)


def measure_startup_gap(*, now: float | None = None) -> float | None:
    """Measure and cache the age of the heartbeat being replaced at startup.

    The file mtime is authoritative (HC-1): unlike the embedded ``updated_at``,
    it is kernel-written and cannot be distorted by timestamp formatting. A
    missing, unreadable, or non-object heartbeat yields ``None`` and one
    structured ``gap_s=null`` log line; telemetry must never prevent startup.
    """
    global _heartbeat_last_gap_s
    heartbeat_path = Path(HEARTBEAT_FILE)
    now = time.time() if now is None else now
    reason = None
    try:
        previous_mtime = heartbeat_path.stat().st_mtime
        payload = json.loads(heartbeat_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("heartbeat payload is not an object")
    except FileNotFoundError:
        reason = "heartbeat_missing"
    except (OSError, ValueError):
        reason = "heartbeat_unreadable"

    if reason is None:
        _heartbeat_last_gap_s = max(0.0, now - previous_mtime)
    else:
        _heartbeat_last_gap_s = None
        _log_telemetry_event("startup_gap", now, gap_s=None, reason=reason)
    return _heartbeat_last_gap_s


def _cache_pending_horizon(pending_count: int | None, oldest_pending_age_h: float | None) -> None:
    """HB-16: cache the scan cycle's pending-horizon sample.

    The pair moves together, so an empty queue ``(0, None)`` overwrites the
    previous cycle's age; a call that does not know the sample (``None``) leaves
    the caches alone.
    """
    global _heartbeat_pending_count, _heartbeat_oldest_pending_age_h
    if pending_count is None:
        return
    _heartbeat_pending_count = pending_count
    _heartbeat_oldest_pending_age_h = oldest_pending_age_h


def write_heartbeat(
    phase: str,
    *,
    cycle: int | None = None,
    failed_permanent: int | None = None,
    state_complete: int | None = None,
    fatal_reason: str | None = None,
    dependency_down: bool | None = None,
    last_outcome: str | None = None,
    icloud_placeholders: dict | None = None,
    icloud_downloads_requested: int | None = None,
    pending_count: int | None = None,
    oldest_pending_age_h: float | None = None,
    force: bool = False,
    min_interval: float = HEARTBEAT_MIN_INTERVAL,
) -> bool:
    """Write the daemon heartbeat file (ADR 0009, schema v1). Returns True if written.

    Atomic: a temp file in the same directory, then ``os.replace`` (HB-2) — a
    half-written heartbeat must never read as valid JSON to the watchdog.

    Self-throttled to one write per ``min_interval`` seconds unless ``force``
    (HB-8), so call sites need not reason about write amplification. A
    ``phase="fatal"`` write is always forced (PF-16): the fatal heartbeat must
    land before the process exits.

    A failed write never raises (HB-3): it logs a ``⚠️`` warning and continues.
    Consecutive failures are counted; past
    ``HEARTBEAT_WRITE_FAILURE_WARN_THRESHOLD`` the warning names the runbook
    cause (disk full, permission denied) — a daemon that cannot write its
    heartbeat is indistinguishable from a dead one (HB-10).

    Every payload carries ``writer`` (HB-12): the daemon entry point declares
    itself via ``set_heartbeat_writer``, and everything else is "manual", so the
    watchdog can tell a daemon heartbeat from one an ops run refreshed.

    ``cycle``/``failed_permanent``/``state_complete`` are cached module-level:
    call sites that know them pass them in; call sites that don't (poll loop,
    handoff) still emit the last known values, so the heartbeat always carries
    ``failed_permanent`` (HB-6).

    ``dependency_down`` (CB-6, LAG-801) is cached the same way: call sites that
    know the circuit-breaker flag pass it in; the rest emit the last known
    value, so a trip is visible from the next heartbeat onward and a later
    completion clears it.

    ``last_outcome`` (CB-13, LAG-802) is the class of the most recent attempt
    outcome (``classify_outcome``), ``null`` until the first attempt. Unlike
    the other cached fields it is updated even when the write is throttled, so
    a throttled call cannot lose the outcome: the next write carries it.

    ``in_flight`` (HB-13, LAG-807) names the attempt ``process_audio`` is
    running right now (path, attempt number, start time, elapsed seconds at
    write time), ``null`` between attempts.

    ``icloud_placeholders`` (HB-14, LAG-814) is the latest
    ``count_icloud_placeholders`` result for the scan window, ``null`` until
    the first count; cached before the throttle check like ``last_outcome``.

    ``last_gap_s`` (LAG-908) is the age of the previous heartbeat captured by
    ``measure_startup_gap`` before the daemon's first write, ``null`` when that
    heartbeat was missing or unreadable. It remains cached for this process.

    ``pending_count`` and ``oldest_pending_age_h`` (HB-16, LAG-915) are the
    daemon's per-scan-cycle pending-horizon sample: how many recordings are
    waiting and how old the oldest one is, in hours (``null`` when the queue is
    empty). They are cached before the throttle check and updated together, so
    a throttled write cannot lose the sample and an empty queue cannot leave a
    stale age behind.

    Args:
        phase: One of "starting" | "scanning" | "processing" | "fatal".
        cycle: Scan-cycle number, when the caller knows it.
        failed_permanent: Count of permanently failed files, when known.
        state_complete: Count of completed files in state, when known.
        fatal_reason: Why the service is unrecoverable; written only when given.
        dependency_down: Circuit-breaker flag (CB-6), when the caller knows it.
        last_outcome: Last attempt outcome class (CB-13), when the caller knows it.
        icloud_placeholders: iCloud placeholder count (HB-14), when the caller knows it.
        icloud_downloads_requested: ``brctl download`` requests issued by the
            latest iCloud preflight pass (IC-5), when the caller knows it.
        force: Bypass the throttle.
        min_interval: Throttle window in seconds.

    Returns:
        True if the heartbeat file was written, False if throttled or failed.
    """
    global _heartbeat_last_write, _heartbeat_failures, _heartbeat_started_at
    global _heartbeat_dependency_down, _heartbeat_last_outcome, _heartbeat_icloud_placeholders
    global _heartbeat_icloud_downloads_requested
    now = time.time()
    if last_outcome is not None:
        _heartbeat_last_outcome = last_outcome  # CB-13: cached before the throttle check
    if icloud_placeholders is not None:
        _heartbeat_icloud_placeholders = icloud_placeholders  # HB-14: cached before the throttle check
    if icloud_downloads_requested is not None:
        # IC-5: cached before the throttle check — the preflight count is
        # reported once per cycle, and a throttled write must not drop it.
        _heartbeat_icloud_downloads_requested = icloud_downloads_requested
    _cache_pending_horizon(pending_count, oldest_pending_age_h)  # HB-16, before the throttle check
    if phase == "fatal":
        force = True
    if not force and (now - _heartbeat_last_write) < min_interval:
        return False
    if _heartbeat_started_at is None:
        _heartbeat_started_at = now
    if cycle is not None:
        _heartbeat_context["cycle"] = cycle
    if failed_permanent is not None:
        _heartbeat_context["failed_permanent"] = failed_permanent
    if state_complete is not None:
        _heartbeat_context["state_complete"] = state_complete
    if dependency_down is not None:
        _heartbeat_dependency_down = dependency_down
    disk, disk_error = _disk_snapshot_or_unknown(now=now)  # DS-6: schema v2 disk telemetry
    if disk_error is not None:
        _log_telemetry_event("heartbeat_disk_failed", now, error=disk_error)
    in_flight = _in_flight_payload(now)  # HB-13 / LAG-917
    payload = {
        "schema": HEARTBEAT_SCHEMA_VERSION,
        "pid": os.getpid(),
        "phase": phase,
        "writer": _heartbeat_writer,  # HB-12
        "cycle": _heartbeat_context["cycle"],
        "updated_at": datetime.now(timezone.utc).strftime(HEARTBEAT_TIME_FORMAT),
        "started_at": datetime.fromtimestamp(_heartbeat_started_at, tz=timezone.utc).strftime(HEARTBEAT_TIME_FORMAT),
        "state_complete": _heartbeat_context["state_complete"],
        "failed_permanent": _heartbeat_context["failed_permanent"],
        "dependency_down": _heartbeat_dependency_down,  # CB-6
        "last_outcome": _heartbeat_last_outcome,  # CB-13
        "in_flight": in_flight,  # HB-13
        # LAG-917: top-level mirror of in_flight.elapsed_s (whole seconds), null
        # between attempts. Additive within schema v2, so older readers are
        # unaffected; a reader that only wants the elapsed time need not parse
        # the nested object.
        "in_flight_elapsed_s": in_flight["elapsed_s"] if in_flight is not None else None,
        "icloud_placeholders": _heartbeat_icloud_placeholders,  # HB-14
        "icloud_downloads_requested": _heartbeat_icloud_downloads_requested,  # IC-5
        "last_gap_s": _heartbeat_last_gap_s,  # LAG-908
        "pending_count": _heartbeat_pending_count,  # HB-16
        "oldest_pending_age_h": _heartbeat_oldest_pending_age_h,  # HB-16
        # DS-6 (LAG-909/LAG-910): disk telemetry, schema v2. ``disk_free_*`` is
        # the lowest across the recordings store and all output roots;
        # ``disk_volumes`` carries the per-role detail the operator needs to
        # know which volume is tight. None means unprobeable — never zero.
        "disk_free_bytes": disk["min_free_bytes"],
        "disk_free_gb": disk["min_free_gb"],
        "recordings_bytes": disk["recordings_bytes"],
        "disk_volumes": disk["volumes"],
    }
    if fatal_reason is not None:
        payload["fatal_reason"] = fatal_reason

    path = Path(HEARTBEAT_FILE)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
        _heartbeat_last_write = now
        _heartbeat_failures = 0
        return True
    except OSError as e:
        _heartbeat_failures += 1
        if _heartbeat_failures >= HEARTBEAT_WRITE_FAILURE_WARN_THRESHOLD:
            print(
                f"⚠️  Heartbeat write failed {_heartbeat_failures}× consecutively: {e}. "
                "A daemon that cannot write its heartbeat is indistinguishable from a dead one — "
                "check disk space and the heartbeat file's directory permissions before trusting a restart "
                "as the fix (HB-10).",
                flush=True,
            )
        else:
            print(f"⚠️  Warning: Could not write heartbeat: {e}", flush=True)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        return False


def timestamp_from_path(audio_path: str) -> datetime | None:
    """Parse Just Press Record's ``YYYY-MM-DD/HH-MM-SS.m4a`` naming, cheaply.

    No subprocess and no filesystem access — the pending-horizon telemetry
    (HB-16) dates every queued recording once per scan cycle, so ``mdls``
    cannot be in this path. Returns naive Europe/Oslo wall-clock (the R10
    contract), or None when the path does not carry the JPR naming.
    """
    try:
        for part in reversed(Path(audio_path).parts):
            if len(part) == 10 and part[4] == "-" and part[7] == "-":
                try:
                    dp, tp = part.split("-"), Path(audio_path).stem.split()[0].split("-")
                    naive_jpr = datetime(int(dp[0]), int(dp[1]), int(dp[2]), int(tp[0]), int(tp[1]), int(tp[2]))
                    # JPR filenames use CET (UTC+1 fixed). Convert to Europe/Oslo
                    # so summer recordings (CEST) shift +1h to the meeting time.
                    return naive_jpr.replace(tzinfo=JPR_FIXED_CET).astimezone(OSLO_TZ).replace(tzinfo=None)
                except (ValueError, IndexError):
                    continue
    except Exception:  # noqa: BLE001 — a path that cannot be parsed has no timestamp
        pass
    return None


def get_audio_timestamp(audio_path: str) -> datetime:
    """Extract recording timestamp via mdls → dir/filename parse → file ctime.

    Returns a NAIVE Europe/Oslo wall-clock datetime (tzinfo=None) so callers can
    strftime it for filenames or compare against naive date-folder timestamps.

    Just Press Record names iCloud files using CET (UTC+1) year-round, ignoring
    Norway's DST. The filename fallback path parses the JPR time as JPR_FIXED_CET
    then converts to Europe/Oslo, so a "13-31-25" Jul filename → 14:31:25 CEST.
    The mdls path returns UTC (with +0000 suffix when iCloud sync is complete) and
    is converted to Europe/Oslo. All three paths strip tzinfo before returning.
    """
    try:
        result = subprocess.run(
            ["mdls", "-name", "kMDItemContentCreationDate", "-raw", audio_path],
            capture_output=True,
            text=True,
            timeout=MDLS_TIMEOUT_SECONDS,
        )
        if result.returncode == 0 and (raw := result.stdout.strip()):
            for fmt in ["%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M:%S"]:
                try:
                    parsed = datetime.strptime(raw, fmt)
                    # mdls returns kMDItemContentCreationDate in UTC. When the suffix
                    # is present (+0000) astimezone converts to Europe/Oslo. When iCloud
                    # sync is incomplete mdls can return a naive datetime — assume UTC
                    # rather than returning raw (which would silently shift the output
                    # filename by the UTC offset, e.g. 12:00 UTC → "12.00" instead of
                    # "14.00" CEST).
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    return parsed.astimezone(OSLO_TZ).replace(tzinfo=None)
                except ValueError:
                    pass
    except Exception:
        pass

    from_path = timestamp_from_path(audio_path)
    if from_path is not None:
        return from_path

    try:
        return datetime.fromtimestamp(Path(audio_path).stat().st_ctime, tz=OSLO_TZ).replace(tzinfo=None)
    except Exception:
        return datetime.now(tz=OSLO_TZ).replace(tzinfo=None)


def save_output(category: str, filename: str, content: str) -> str | None:
    dest = Path(FOLDERS.get(category, FOLDERS[DEFAULT_CATEGORY]))
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"⚠️  Warning: Could not create output folder: {e}", flush=True)

    out = dest / filename
    # Write to a sibling temp then os.replace so the canonical note is never seen
    # half-written by Obsidian or iCloud (which syncs a truncated note to every
    # device). The temp suffix is ".tmp", NOT ".md", so the `*.md` globs in
    # build_transcript_index / verify_integrity never observe it mid-flight.
    tmp = dest / (filename + ".tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, out)
        return str(out)
    except OSError as e:
        print(f"⚠️  Warning: Failed to save output: {e}", flush=True)
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        return None


def build_transcript_index(folders: dict[str, str]) -> dict[str, dict]:
    """Scan category folders; return lookup dict keyed by "YY-MM-DD HH.MM" for deduplication."""
    index: dict[str, dict] = {}
    for category, base_path in folders.items():
        if (base := Path(base_path)).exists():
            # HB-7: throttled heartbeat during the walk — a slow iCloud-backed
            # index build must not look like a dead daemon between milestones.
            write_heartbeat("starting")
            try:
                for filepath in base.glob(f"*{MARKDOWN_EXT}"):
                    if (name := filepath.name).endswith(ANALYSIS_SUFFIX) or len(name) < TIMESTAMP_KEY_LENGTH:
                        continue
                    index[name[:TIMESTAMP_KEY_LENGTH]] = {"category": category, "output_path": str(filepath)}
            except OSError as e:
                print(f"⚠️  Warning: Could not scan {base_path}: {e}", flush=True)
    return index


def is_file_stable(path: str, wait_seconds: int = FILE_STABILITY_WAIT_SECONDS) -> bool:
    """Check if file has finished syncing (not still downloading from iCloud)."""
    try:
        if not (size1 := Path(path).stat().st_size):
            return False
        time.sleep(wait_seconds)
        return size1 == Path(path).stat().st_size
    except OSError:
        return False


def discover_recent_folders(watch_folder: str, days_back: int = 7) -> list[str]:
    """Find date-based subfolders from the last N days, sorted oldest-first."""
    cutoff = _now_local() - timedelta(days=days_back)
    dated = []
    try:
        for child in Path(watch_folder).iterdir():
            if child.is_dir():
                try:
                    if (d := datetime.strptime(child.name, "%Y-%m-%d")) >= cutoff:
                        dated.append((d, str(child)))
                except ValueError:
                    pass
    except OSError as e:
        print(f"❌ Cannot list watch folder: {e}", flush=True)
        return []

    return [path for _, path in sorted(dated)]


def is_icloud_audio_placeholder(path: Path) -> bool:
    """True for a ``.<name>.m4a.icloud`` stub (HB-14). Decided by the file name only."""
    name = path.name
    if not (name.startswith(".") and name.endswith(ICLOUD_PLACEHOLDER_SUFFIX)):
        return False
    real = name[1 : -len(ICLOUD_PLACEHOLDER_SUFFIX)]
    return bool(real) and not real.startswith(".") and Path(real).suffix.lower() == AUDIO_EXT


def count_icloud_placeholders(folders) -> dict:
    """Count iCloud audio placeholder stubs under ``folders`` (HB-14, LAG-814).

    ``folders`` are the date dirs the daemon scans (``discover_recent_folders``),
    so stubs Optimize Mac Storage left on old recordings are not reported as
    pending. Stubs in nested dirs roll up to their date dir. Keys are the date
    dir names as JPR writes them (its fixed UTC+1 naming, see JPR_FIXED_CET) —
    reported verbatim, not converted. Never raises: an unreadable folder is
    logged and skipped.

    Returns:
        ``{"total": int, "by_date_dir": {dir_name: count}}``; only dirs with at
        least one placeholder appear in ``by_date_dir``.
    """
    by_dir: dict[str, int] = {}
    for folder in folders:
        root = Path(folder)
        try:
            n = sum(
                1
                for candidate in root.rglob(f".*{ICLOUD_PLACEHOLDER_SUFFIX}")
                if is_icloud_audio_placeholder(candidate) and candidate.is_file()
            )
        except OSError as e:
            print(f"   ⚠️  iCloud placeholder count: cannot scan {root}: {e}", flush=True)
            continue
        if n:
            by_dir[root.name] = by_dir.get(root.name, 0) + n
    return {"total": sum(by_dir.values()), "by_date_dir": by_dir}


def switch_superwhisper_mode(mode_key: str | None = None) -> None:
    """Switch Superwhisper to a Custom Mode via deep link.

    ``mode_key=None`` uses the configured ``SUPERWHISPER_MODE_KEY`` (the daemon
    path, unchanged). ``analyze_file`` passes its own key so it never reads the
    daemon's mode setting.
    """
    key = SUPERWHISPER_MODE_KEY if mode_key is None else mode_key
    if not key:
        raise FatalAPIError(
            "superwhisper_mode_key is not set in config.yaml. Default value is 'meeting' — verify in ~/Documents/superwhisper/modes."
        )
    subprocess.run(["open", f"superwhisper://mode?key={key}"], check=True)
    time.sleep(MODE_SWITCH_SETTLE_SECONDS)  # allow mode switch to settle before file handoff


def handoff_to_superwhisper(
    file_path: str,
    *,
    recordings_dir: Path | str | None = None,
    heartbeat: bool = True,
) -> float:
    """Hand the audio file to Superwhisper; return the delivery time (epoch seconds).

    The delivery time is taken after ``open`` returns, i.e. after the mode
    settle and the R7 idle wait: it is when the accept window opens (CB-10,
    LAG-802). ``open`` exiting 0 means only that LaunchServices queued the
    event — whether Superwhisper actually took it is decided by the wait loop.
    """
    if not Path(file_path).exists():
        raise PermanentFileError(f"Audio file not found: {file_path}")
    # HB-11: forced write at the top of each handoff — the handoff window
    # (mode settle + idle wait + Superwhisper startup) can otherwise breach the
    # staleness threshold on a healthy busy daemon. ``heartbeat=False`` is for
    # analyze_file (LAG-1057): a caller outside the daemon must not refresh the
    # daemon's liveness file.
    if heartbeat:
        write_heartbeat("processing", force=True)
    # R7: wait for Superwhisper to finish any in-flight LLM pass before issuing the
    # next `open -a Superwhisper`. Rapid successive opens while Superwhisper is busy
    # create empty recording stubs that never get filled — the documented known issue.
    # The daemon path calls with no arguments (tests patch that exact call shape);
    # an alternative recordings dir or heartbeat suppression takes the explicit path.
    if recordings_dir is None and heartbeat:
        _wait_for_superwhisper_idle()
    else:
        _wait_for_superwhisper_idle(recordings_dir=recordings_dir, heartbeat=heartbeat)
    subprocess.run(["open", file_path, "-a", "Superwhisper"], check=True)
    return time.time()


def _read_superwhisper_entry(path: Path) -> str | None:
    try:
        result = json.loads((path / "meta.json").read_text(encoding="utf-8")).get("llmResult")
        return str(result) if result is not None else None
    except (OSError, ValueError):
        return None


def _read_recording_meta(path: Path) -> dict[str, str | int | None] | None:
    """Read meta.json and return the fields relevant to result detection.

    Returns None if meta.json is missing or unreadable. Otherwise a dict with:
      - llm_result: str | None (the Custom Mode LLM output, may be empty/absent)
      - processing_time: int | None (Superwhisper's processingTime field; 0 = stub)
      - llm_processing_time: int | None (languageModelProcessingTime; None = LLM pass not started/finished)
      - duration_ms: int | None (audio duration in milliseconds; 0/None = stub or unknown)
      - raw_result: str | None (the transcript; LAG-805 recovery material)
      - app_version: str | None (Superwhisper appVersion; LAG-805 matching key)
    """
    try:
        meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    llm = meta.get("llmResult")
    pt = meta.get("processingTime")
    lpt = meta.get("languageModelProcessingTime")
    duration = meta.get("duration")
    raw = meta.get("rawResult")
    app_version = meta.get("appVersion")
    return {
        "llm_result": str(llm) if llm is not None else None,
        "processing_time": int(pt) if isinstance(pt, (int, float)) else None,
        "llm_processing_time": int(lpt) if isinstance(lpt, (int, float)) else None,
        "duration_ms": int(duration) if isinstance(duration, (int, float)) else None,
        "raw_result": str(raw) if raw is not None else None,
        "app_version": str(app_version) if app_version is not None else None,
    }


def _read_recording_segments(path: Path) -> tuple[Segment, ...]:
    """Best-effort word-level segments from a recording's ``meta.json``.

    Only used on the success path (once per analyzed file). Entries that are
    not ``{"start": float, "end": float, "text": str}``-shaped are skipped, so a
    Superwhisper schema change degrades to an empty tuple instead of failing the
    analysis that already succeeded.
    """
    try:
        meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    raw = meta.get("segments") if isinstance(meta, dict) else None
    if not isinstance(raw, list):
        return ()
    segments: list[Segment] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        if text is None:
            continue
        try:
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        segments.append(Segment(start=start, end=end, text=str(text)))
    return tuple(segments)


def _recovery_material(info: dict[str, str | int | None], entry: Path) -> dict[str, str | int | bool | None] | None:
    """LAG-805: the recovery payload for a failed attempt, or None without a transcript.

    Carries the (capped) ``rawResult`` plus duration and ``appVersion`` so a later
    triage/redrive or salvage pass can match it back to its source audio.
    """
    raw = info.get("raw_result")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return {
        "raw_result": raw[:RAW_RESULT_MAX_CHARS],
        "raw_result_chars": len(raw),
        "truncated": len(raw) > RAW_RESULT_MAX_CHARS,
        "duration_ms": info.get("duration_ms"),
        "app_version": info.get("app_version"),
        "recording_dir": entry.name,
    }


def _attach_recovery(error: BaseException, recovery: dict | None) -> BaseException:
    """LAG-805: hang the attempt's recovery material on the error process_audio records."""
    error.recovery = recovery  # type: ignore[attr-defined]
    return error


def get_audio_duration_ms(audio_path: str) -> int | None:
    """Get audio duration in milliseconds via macOS `afinfo`. Returns None on failure."""
    try:
        result = subprocess.run(["afinfo", audio_path], capture_output=True, text=True, timeout=AFINFO_TIMEOUT_SECONDS)
        if result.returncode != 0:
            return None
        for line in result.stdout.splitlines():
            low = line.lower()
            if "estimated duration" in low or "duration" in low and "sec" in low:
                # afinfo prints: "estimated duration: 606.000000 sec"
                try:
                    seconds = float(line.split(":", 1)[1].strip().split()[0])
                    return int(seconds * 1000)
                except (ValueError, IndexError):
                    continue
    except Exception:
        pass
    return None


def _is_consumed(recording_dir: Path) -> bool:
    """True if this recording dir has been marked consumed by the pipeline."""
    return (recording_dir / CONSUMED_SENTINEL).exists()


def _mark_consumed(recording_dir: Path) -> None:
    """Write a sentinel file so a later retry does not re-match this recording."""
    try:
        (recording_dir / CONSUMED_SENTINEL).write_text(f"consumed at {_now_local().isoformat()}\n", encoding="utf-8")
    except OSError as e:
        print(f"   ⚠️  Could not mark {recording_dir.name} as consumed: {e}", flush=True)


def _is_superwhisper_idle(recordings_dir: Path | str | None = None) -> bool:
    """True if no recording dir has an in-flight LLM pass (lpt present, llmResult absent).

    R7: gate for sequencing handoffs. `open -a Superwhisper` arriving while a prior
    LLM pass is in flight is the documented cause of empty-stub abandonment.
    ``recordings_dir=None`` uses the configured ``SUPERWHISPER_RECORDINGS_DIR``.
    """
    resolved = Path(SUPERWHISPER_RECORDINGS_DIR) if recordings_dir is None else Path(recordings_dir)
    if not resolved.exists():
        return True
    try:
        for entry in resolved.iterdir():
            if not entry.is_dir() or entry.name.startswith("consumed-") or _is_consumed(entry):
                continue
            info = _read_recording_meta(entry)
            if info and info["llm_processing_time"] is not None and not info["llm_result"]:
                return False
    except OSError:
        pass
    return True


def _wait_for_superwhisper_idle(
    timeout: int = SUPERWHISPER_IDLE_CHECK_TIMEOUT,
    *,
    recordings_dir: Path | str | None = None,
    heartbeat: bool = True,
) -> None:
    """Block until Superwhisper has no in-flight LLM pass, or timeout. R7.

    ``heartbeat=False`` suppresses the loop's heartbeat writes for callers
    outside the daemon (LAG-1057 ``analyze_file``): the daemon's liveness file
    must only be refreshed by daemon code, or a podscribe run would look like
    proof of daemon life.

    The default call shape (no arguments, no heartbeat suppression) is kept for
    the daemon path and its tests.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        # HB-11: throttled heartbeat inside the inter-file idle-wait loop, so the
        # wait for a busy Superwhisper cannot breach the staleness threshold.
        if heartbeat:
            write_heartbeat("processing")
        idle = _is_superwhisper_idle() if recordings_dir is None else _is_superwhisper_idle(recordings_dir)
        if idle:
            return
        time.sleep(SUPERWHISPER_IDLE_CHECK_INTERVAL)
    print(
        f"   ⚠️  Superwhisper still busy after {timeout}s wait, proceeding anyway",
        flush=True,
    )


class SuperwhisperResult(str):
    """A contract-satisfying llmResult plus its recording provenance (LAG-911).

    Subclasses ``str`` so every caller that only needs the text keeps working
    unchanged. ``recording_dir`` is persisted with a successful state entry as
    retention provenance; cleanup.py otherwise cannot tell which store dir a
    completed audio file used.

    LAG-1057 (``analyze_file``) additionally consumes ``transcript``
    (``meta.json.rawResult``), ``analysis`` (the returned llmResult),
    ``duration_ms`` (``meta.json.duration``) and ``segments``. The daemon path
    only reads the string value and ``recording_dir``; all new fields have
    defaults so positional construction is unchanged.
    """

    recording_dir: str
    transcript: str | None
    analysis: str | None
    duration_ms: int | None
    segments: tuple[Segment, ...]

    def __new__(
        cls,
        text: str,
        recording_dir: str,
        *,
        transcript: str | None = None,
        analysis: str | None = None,
        duration_ms: int | None = None,
        segments: tuple[Segment, ...] = (),
    ) -> "SuperwhisperResult":
        result: SuperwhisperResult = super().__new__(cls, text)
        result.recording_dir = recording_dir
        result.transcript = transcript
        result.analysis = analysis
        result.duration_ms = duration_ms
        result.segments = segments
        return result


def _scaled_poll_budget(expected_duration_ms: int | None, floor: int, ceiling: int) -> int:
    """Scale a poll budget with audio duration using R6's one-poll-per-30s rule.

    Short audio gets ``floor`` polls; long audio gets proportionally more so the
    LLM pass has time to start; the result is bounded to ``ceiling`` so a stuck
    dependency cannot hold the queue for hours. Used by the class-D fast-fail
    (CB-25), whose bounds are 10..120 polls — about 30 s to 6 min at the 3 s poll.
    """
    if not expected_duration_ms or expected_duration_ms <= 0:
        return floor
    scaled = floor + int(expected_duration_ms / 1000 / 30) * STABILITY_POLLS_PER_30S
    return min(ceiling, max(floor, scaled))


def _scaled_stability_polls(expected_duration_ms: int | None) -> int:
    """R6: empty-stub stability threshold, scaled by audio duration.

    Kept as a helper so ``wait_for_superwhisper_result`` stays within the
    repo's mccabe budget while LAG-1057 adds the contract/lock parameters.
    """
    if expected_duration_ms and expected_duration_ms > 0:
        scaled = STABILITY_POLLS_FLOOR + int(expected_duration_ms / 1000 / 30) * STABILITY_POLLS_PER_30S
        return min(STABILITY_POLLS_CEILING, max(STABILITY_POLLS_FLOOR, scaled))
    return RECORDING_STABILITY_POLLS


def _satisfies_contract(text: str, contract_check: Callable[[str], bool] | None) -> bool:
    """LAG-1057: success predicate for an llmResult.

    ``contract_check=None`` is the daemon's historical rule: a ``CATEGORY:`` or
    ``---CATEGORY---`` header. Callers that supply a check (``analyze_file``)
    define their own contract.
    """
    if contract_check is None:
        return CATEGORY_HEADER in text or CATEGORY_SECTION_MARKER in text
    return bool(contract_check(text))


def _contract_failure_reason(contract_check: Callable[[str], bool] | None) -> str:
    """Describe the contract an llmResult failed, for the permanent-error message."""
    if contract_check is None:
        return f"without the {CATEGORY_HEADER} contract header"
    return "that fails the caller's contract_check"


def wait_for_superwhisper_result(
    file_path: str,
    since: float,
    expected_duration_ms: int | None = None,
    handed_off_at: float | None = None,
    timeout: float | None = None,
    *,
    contract_check: Callable[[str], bool] | None = None,
    recordings_dir: Path | str | None = None,
    heartbeat: bool = True,
    extend_for_proof_of_life: bool = True,
) -> SuperwhisperResult:
    """Poll until Superwhisper finishes; `since` = time.time() before handoff_to_superwhisper().

    Detection strategy (fast-fail, avoids blocking the queue for SUPERWHISPER_TIMEOUT):
      - llmResult satisfying the contract → success, return it (after write-stability check)
      - llmResult present but not satisfying the contract → PermanentFileError
      - No llmResult but meta.json mtime stable for stability_polls polls and
        transcription completed → analysis pass did not run → PermanentFileError
      - Otherwise keep polling until SUPERWHISPER_TIMEOUT → TimeoutError (transient retry)

    Contract (LAG-1057): ``contract_check`` is the success predicate over
    ``llmResult``. ``None`` keeps the daemon's historical rule — a ``CATEGORY:``
    or ``---CATEGORY---`` header — byte-for-byte. ``analyze_file`` passes its
    own check (default "non-empty"), so modes that emit cleaned text instead of
    the meetings header still succeed.

    ``recordings_dir=None`` uses ``SUPERWHISPER_RECORDINGS_DIR``; ``heartbeat=False``
    suppresses the poll-loop heartbeat so callers outside the daemon never write
    the daemon's liveness file. Both defaults preserve the daemon call shape.

    R3: if `expected_duration_ms` is provided, recording dirs whose `duration` field
        differs by more than DURATION_MATCH_TOLERANCE are skipped. Prevents the
        off-by-one misroute where a retry handoff matches another handoff's recording.

    R5: a recording whose llmResult first contains CATEGORY: is NOT returned immediately.
        We require WRITE_STABILITY_POLLS consecutive polls with unchanged mtime AND
        unchanged llmResult byte length before returning. Prevents truncated reads
        when Superwhisper is still appending to llmResult mid-stream.

    R4: matched recordings are marked consumed via a sentinel file so a later retry
        does not re-match the same dir and write a duplicate output.

    R13: the success log line includes the dir name, byte count, and a short hash of
        the first 200 chars of llmResult so post-hoc content attribution is verifiable.

    R6: empty-stub stability threshold scales with audio duration — long audio needs
        more polls for the LLM pass to even start. Floor and ceiling bound the budget.

    CB-10 (LAG-802): accept window. If no new session dir (a directory newer
        than `since`, not consumed) appears within SUPERWHISPER_ACCEPT_TIMEOUT
        seconds of `handed_off_at` — the delivery time ``handoff_to_superwhisper``
        returns; defaults to when this wait starts — Superwhisper never took
        the handoff (zombie app, LaunchServices queueing the open event) and
        the attempt fails fast with SuperwhisperNotAcceptingError instead of
        burning SUPERWHISPER_TIMEOUT. Any session dir counts, even one the R3
        duration filter later skips: the window asks "is Superwhisper alive?",
        not "is this our result?". A window <= 0 disables the check.

    CB-22 (LAG-803): ``timeout`` is this attempt's wait budget; None means
        SUPERWHISPER_TIMEOUT. ``process_audio`` passes the fast-fail budget
        while the circuit breaker's ``dependency_down`` flag is up.

    CB-24 (LAG-803): proof of life. When the budget is below
        SUPERWHISPER_TIMEOUT and a recording that passed the R3 duration
        filter shows its LLM pass in flight, the deadline extends to
        SUPERWHISPER_TIMEOUT from the start of this wait - Superwhisper is
        demonstrably working on our file, so a stale flag must not fail a
        healthy long meeting. ``extend_for_proof_of_life=False`` disables that
        extension, so the caller's ``timeout`` is a hard ceiling; the
        programmatic seam (LAG-1057) uses it to keep ``analyze_file(timeout=)``
        meaningful. The daemon keeps the default.

    CB-25 (LAG-913): class-D fast-fail. A session dir created after handoff
        delivery that still has no `meta.json` after `class_d_fastfail_polls`
        (scaled 10..120 by audio duration) is a truncated handoff, not a
        recording in progress: fail the attempt with PermanentFileError
        instead of waiting out the full deadline. `languageModelProcessingTime`
        in a readable meta.json is proof of life and is never class D.
    """
    resolved_dir = Path(SUPERWHISPER_RECORDINGS_DIR) if recordings_dir is None else Path(recordings_dir)
    if not resolved_dir.exists():
        raise FatalAPIError(
            f"Superwhisper recordings folder not found: {resolved_dir}. Verify Superwhisper is installed and has been used at least once."
        )

    wait_started = time.time()
    budget = SUPERWHISPER_TIMEOUT if timeout is None else timeout
    deadline = wait_started + budget
    full_deadline = wait_started + (SUPERWHISPER_TIMEOUT if extend_for_proof_of_life else budget)  # CB-24 ceiling
    print(f"   ⏳ Waiting for Superwhisper (timeout: {budget}s)...", flush=True)

    # CB-10: the accept window opens at handoff delivery, not at `since` (which
    # precedes the mode settle and the R7 idle wait).
    accept_from = time.time() if handed_off_at is None else handed_off_at
    accept_deadline = accept_from + SUPERWHISPER_ACCEPT_TIMEOUT if SUPERWHISPER_ACCEPT_TIMEOUT > 0 else None
    session_seen = False

    # R6: scale empty-stub stability threshold to audio duration.
    stability_polls = _scaled_stability_polls(expected_duration_ms)

    # CB-25: class-D budget, scaled 10..120 by duration like R6.
    class_d_fastfail_polls = _scaled_poll_budget(
        expected_duration_ms, CLASS_D_FASTFAIL_POLLS_FLOOR, CLASS_D_FASTFAIL_POLLS_CEILING
    )

    # Empty-stub stability tracker: dir name → (last_mtime, count).
    stub_stability: dict[str, tuple[float, int]] = {}
    # CB-25: meta-less (class D) stability tracker: dir name → (last_mtime, count).
    class_d_stability: dict[str, tuple[float, int]] = {}
    # R5: write-stability tracker for CATEGORY-bearing llmResults: dir name → (last_mtime, last_size, count).
    write_stability: dict[str, tuple[float, int, int]] = {}
    # LAG-805: newest transcript seen in a matched dir, attached to a deadline /
    # accept-window failure so process_audio can persist it as recovery material.
    last_recovery: dict | None = None

    while time.time() < deadline:
        time.sleep(SUPERWHISPER_POLL_INTERVAL)
        # HB-1: heartbeat from inside the Superwhisper poll loop (every 3 s,
        # throttled to 15 s). This is the load-bearing busy-state call site: a
        # legitimately busy daemon would otherwise look dead for up to
        # SUPERWHISPER_TIMEOUT × MAX_FILES_PER_CYCLE ≈ 5 hours. Suppressed for
        # callers outside the daemon (LAG-1057 analyze_file, heartbeat=False).
        if heartbeat:
            write_heartbeat("processing")
        try:
            entries = sorted(resolved_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            continue

        poll_recovery: dict | None = None
        for entry in entries:
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime <= since:
                break  # all remaining entries are older than our handoff

            # R4: skip recordings we've already consumed.
            if _is_consumed(entry):
                continue

            # CB-10: a new, unconsumed session dir proves Superwhisper took a handoff.
            session_seen = session_seen or entry.is_dir()

            info = _read_recording_meta(entry)
            if info is None:
                # CB-25 (LAG-913): a dir created after handoff delivery with no
                # meta.json at all is class D. A corrupt/partial meta.json is a
                # write in progress, not class D, so only a *missing* file
                # advances the tracker. Dirs older than the handoff are stale
                # stubs from an earlier attempt and are not this session.
                _track_class_d(entry, mtime, accept_from, class_d_stability, class_d_fastfail_polls, file_path)
                continue  # meta.json not ready yet

            # CB-25: meta.json arrived — this dir is no longer class D.
            class_d_stability.pop(entry.name, None)

            # R3: duration-based correlation. Skip recordings whose duration doesn't
            # match the source audio within tolerance.
            duration_ms = info["duration_ms"]
            if (
                expected_duration_ms
                and isinstance(duration_ms, int)
                and duration_ms > 0
                and abs(duration_ms - expected_duration_ms) > expected_duration_ms * DURATION_MATCH_TOLERANCE
            ):
                continue

            # LAG-805: transcript of this matched dir, if Superwhisper wrote one.
            entry_recovery = _recovery_material(info, entry)
            poll_recovery = poll_recovery or entry_recovery  # newest matched dir wins

            raw_text = info["llm_result"]
            text = raw_text if isinstance(raw_text, str) else None
            if text:
                # R5: require WRITE_STABILITY_POLLS consecutive polls with unchanged
                # mtime AND unchanged llmResult byte length before evaluating the
                # contract. A caller-supplied contract_check (LAG-1057) may depend on
                # a later section of the output; evaluating a partial, still-growing
                # llmResult would fast-fail a run that would eventually succeed.
                stable_text = _check_write_stability(write_stability, entry, mtime, text)
                if stable_text is None:
                    continue
                if _satisfies_contract(stable_text, contract_check):
                    # Stable — safe to return. R13: log dir + hash + bytes for post-hoc verification.
                    content_hash = hashlib.sha256(stable_text[:200].encode("utf-8")).hexdigest()[:8]
                    print(
                        f"   📄 Got result from: {entry.name} (bytes={len(stable_text)}, hash={content_hash})",
                        flush=True,
                    )
                    # R4: mark this recording consumed so retries don't re-match it.
                    _mark_consumed(entry)
                    raw_transcript = info["raw_result"]
                    return SuperwhisperResult(
                        stable_text,
                        entry.name,
                        transcript=raw_transcript if isinstance(raw_transcript, str) else None,
                        analysis=stable_text,
                        duration_ms=duration_ms if isinstance(duration_ms, int) else None,
                        segments=_read_recording_segments(entry),
                    )

                # Stable and failing the contract: the LLM refused it. Fast-fail
                # only now that the file has stopped growing (R5).
                contract_expectation = _contract_failure_reason(contract_check)
                raise _attach_recovery(
                    PermanentFileError(
                        f"Superwhisper produced an llmResult {contract_expectation} "
                        f"for {Path(file_path).name}. The Custom Mode LLM likely refused the transcript "
                        f"(too short, wrong format, or non-meeting audio). First line: {stable_text.splitlines()[0][:120]!r}"
                    ),
                    entry_recovery,
                )

            # Fast-fail case 2: no llmResult but meta.json mtime is stable.
            # Superwhisper creates an empty stub when `open file -a Superwhisper` fires faster
            # than it can process; the stub is never filled in. This is transient — re-opening
            # the file later (when Superwhisper is idle) processes it correctly. Raise
            # TimeoutError so process_audio records failed_retry and re-queues on the next cycle.
            #
            # Important: do NOT fast-fail while the LLM pass is in flight. Superwhisper writes
            # languageModelProcessingTime into meta.json when the LLM pass starts and does not
            # touch mtime again until it writes llmResult — which can take 20-30s for a long
            # meeting. The previous logic (5 polls × 3s = 15s) fast-failed mid-inference,
            # declared the stub abandoned, and retried by re-opening the file, which interrupted
            # the in-flight LLM pass and created a new stub. Treat languageModelProcessingTime
            # present (even with processingTime still 0) as "still processing" and keep waiting.
            if info["llm_processing_time"] is not None:
                # LLM pass is in progress — reset stability counter, do not fast-fail.
                stub_stability.pop(entry.name, None)
                deadline = _extend_for_proof_of_life(deadline, full_deadline, entry.name)  # CB-24
                continue

            _check_stub_abandoned(stub_stability, entry, mtime, stability_polls, file_path, entry_recovery)

        last_recovery = poll_recovery or last_recovery
        _check_accept_window(session_seen, accept_deadline, accept_from, file_path, last_recovery)

    raise _attach_recovery(
        TimeoutError(
            f"Superwhisper did not return a result within {round(deadline - wait_started)}s for: {Path(file_path).name}"
        ),
        last_recovery,
    )


def _extend_for_proof_of_life(deadline: float, full_deadline: float, recording: str) -> float:
    """CB-24 (LAG-803): an in-flight LLM pass on our recording lifts a capped
    deadline to the full SUPERWHISPER_TIMEOUT ceiling. Returns the deadline to
    use; logs only on the actual extension, so once per attempt."""
    if deadline >= full_deadline:
        return deadline
    print(f"   ⏱️  LLM pass in flight on {recording}: extending wait to {SUPERWHISPER_TIMEOUT}s", flush=True)
    return full_deadline


def _check_accept_window(
    session_seen: bool,
    accept_deadline: float | None,
    accept_from: float,
    file_path: str,
    recovery: dict | None = None,
) -> None:
    """CB-10/CB-11: raise SuperwhisperNotAcceptingError once the accept window
    has elapsed with no new session dir. No-op once a session dir was seen or
    when the window is disabled (``accept_deadline`` is None). ``recovery`` is
    attached to the error (LAG-805)."""
    if session_seen or accept_deadline is None or time.time() < accept_deadline:
        return
    waited = int(time.time() - accept_from)
    raise _attach_recovery(
        SuperwhisperNotAcceptingError(
            f"{OUTCOME_NOT_ACCEPTING}: no Superwhisper session dir appeared within "
            f"{SUPERWHISPER_ACCEPT_TIMEOUT}s of handoff (waited {waited}s) for {Path(file_path).name}. "
            f"The open event was queued but never taken — Superwhisper is likely hung (zombie). "
            f"Will retry on the next scan cycle."
        ),
        recovery,
    )


def _check_write_stability(
    write_stability: dict[str, tuple[float, int, int]],
    entry: Path,
    mtime: float,
    text: str,
) -> str | None:
    """R5: require WRITE_STABILITY_POLLS consecutive polls with unchanged mtime AND
    unchanged llmResult byte length before returning the text. Returns the text
    once stable, None if still stabilizing (caller should `continue` the poll loop).
    """
    cur_size = len(text)
    prev = write_stability.get(entry.name)
    if prev is None:
        write_stability[entry.name] = (mtime, cur_size, 1)
        return None
    prev_mtime, prev_size, count = prev
    if mtime != prev_mtime or cur_size != prev_size:
        write_stability[entry.name] = (mtime, cur_size, 1)
        return None
    count += 1
    if count < WRITE_STABILITY_POLLS:
        write_stability[entry.name] = (mtime, cur_size, count)
        return None
    return text


def _check_stub_abandoned(
    stub_stability: dict[str, tuple[float, int]],
    entry: Path,
    mtime: float,
    stability_polls: int,
    file_path: str,
    recovery: dict | None = None,
) -> None:
    """Fast-fail case 2: empty stub whose meta.json mtime is stable across N polls.

    Raises TimeoutError if the stub has been stable for `stability_polls` consecutive
    polls (no llmResult, no LLM pass). Otherwise updates the stability tracker and
    returns None — caller should `continue` the poll loop.

    LAG-805: ``recovery`` (the stub's transcript, if transcription ran) is attached
    to the TimeoutError so process_audio keeps it instead of discarding it.
    """
    stub_prev = stub_stability.get(entry.name)
    if stub_prev is None:
        stub_stability[entry.name] = (mtime, 1)
        return
    prev_mtime, count = stub_prev
    if mtime != prev_mtime:
        stub_stability[entry.name] = (mtime, 1)  # reset — file still being written
        return
    count += 1
    stub_stability[entry.name] = (mtime, count)
    if count >= stability_polls:
        # meta.json hasn't changed across N polls → Superwhisper dropped this stub.
        # Transient: re-opening the audio file on a later cycle should work.
        raise _attach_recovery(
            TimeoutError(
                f"Superwhisper created an empty recording stub for {Path(file_path).name} "
                f"(meta.json stable for {count} polls, no llmResult, no LLM pass started). "
                f"The file-open likely arrived while Superwhisper was busy with a prior handoff. "
                f"Will retry on the next scan cycle. Recording dir: {entry.name}"
            ),
            recovery,
        )


def _track_class_d(
    entry: Path,
    mtime: float,
    accept_from: float,
    class_d_stability: dict[str, tuple[float, int]],
    polls: int,
    file_path: str,
) -> None:
    """CB-25: advance the class-D tracker for a meta-less session dir.

    Only a session *dir* that appeared after handoff delivery is this attempt's
    candidate; stray files (`.DS_Store`) and stale stubs from an earlier attempt
    are not. A present-but-unreadable meta.json is a write in progress, so it is
    not class D either. Raises permanently once the scaled budget is spent.
    """
    if entry.is_dir() and not (entry / "meta.json").exists() and mtime > accept_from:
        _check_class_d_abandoned(class_d_stability, entry, mtime, polls, file_path)


def _check_class_d_abandoned(
    class_d_stability: dict[str, tuple[float, int]],
    entry: Path,
    mtime: float,
    polls: int,
    file_path: str,
) -> None:
    """CB-25 (LAG-913): a session dir that never produced meta.json.

    Superwhisper creates the session dir first and writes ``meta.json`` once it
    has metadata to record. A dir that stays meta-less for the whole scaled
    budget is a truncated handoff — the 2026-10-30 disk-full case left a 197 MB
    ``output.wav`` and no metadata — so re-opening the audio file is the only
    way to get a result and this dir will never yield one. Raise
    ``PermanentFileError`` per CB-25 so the attempt fails now instead of burning
    the full wait budget; recovering the audio takes a fresh handoff (a manual
    redrive can open one).

    ``mtime`` stability guards against a dir being replaced mid-write; the
    tracker resets whenever the dir changes. Caller only passes dirs created
    after handoff delivery.
    """
    previous = class_d_stability.get(entry.name)
    if previous is None:
        class_d_stability[entry.name] = (mtime, 1)
        return
    previous_mtime, count = previous
    if mtime != previous_mtime:
        class_d_stability[entry.name] = (mtime, 1)
        return
    count += 1
    class_d_stability[entry.name] = (mtime, count)
    if count >= polls:
        raise PermanentFileError(
            f"Superwhisper session dir {entry.name} for {Path(file_path).name} has no "
            f"meta.json after {count} polls ({count * SUPERWHISPER_POLL_INTERVAL}s): the "
            f"handoff was opened but never materialized (truncated recording, e.g. a full "
            f"disk). This dir cannot yield a result; recovering the audio needs a fresh handoff (redrive)."
        )


# ── Circuit breaker (LAG-801, spec CB-*) ───────────────────────────────────
# MAX_RETRIES conflates "bad audio" with "dependency down": on a dead
# Superwhisper every attempt burns its full SUPERWHISPER_TIMEOUT and three
# 1 h burns per file flip otherwise-good files to failed_permanent — the
# 26-10-08 post-mortem saw nine identical timeout outcomes escalate nowhere.
# The breaker classifies every attempt outcome and, after K identical
# consecutive timeout outcomes, raises a dependency_down flag: state-persisted
# (CB-9), heartbeat-visible (CB-6), and announced once per notification
# cooldown (CB-4/CB-8). Only an actual completion clears the flag. While it is
# up, attempts are priced at the fast-fail budget (LAG-803, CB-22..CB-24,
# ``attempt_timeout_budget``); auto-relaunch on the flag is LAG-804.

CIRCUIT_BREAKER_NOTIFY_TITLE = "Transcriber circuit breaker"
OSASCRIPT_BIN = "/usr/bin/osascript"  # WD-8: absolute paths for every spawned binary
OPEN_BIN = "/usr/bin/open"

# CB-1 outcome classes. "timeout" is the dependency-down signal: both the poll
# deadline and the abandoned-stub fast-fail raise TimeoutError, so a streak of
# them means Superwhisper accepted handoffs but produced nothing.
OUTCOME_TIMEOUT = "timeout"
# CB-11 (LAG-802): no session dir within the accept window — Superwhisper never
# took the handoff. Its own class so a zombie app is nameable, distinct from
# "took it but produced nothing" (timeout).
OUTCOME_NOT_ACCEPTING = "superwhisper-not-accepting"
OUTCOME_PERMANENT = "permanent"
OUTCOME_TRANSIENT = "transient"
OUTCOME_SUCCESS = "success"
# DS-2 (LAG-909): the pre-handoff free-space gate refused the handoff. Not a
# dependency-down signal — Superwhisper is fine, the disk is not — so it resets
# the breaker streak like any other non-dependency outcome.
OUTCOME_INSUFFICIENT_DISK = "insufficient_disk"
# LAG-914: media preflight refused the source before any Superwhisper call.
# ``source_corrupt`` is a moov-less / truncated capture; ``source_missing`` is
# an absent or unreadable file; ``ignored`` is a too-short clip (STB-10). None
# of them is a dependency signal — Superwhisper was never involved.
OUTCOME_SOURCE_CORRUPT = "source_corrupt"
OUTCOME_SOURCE_MISSING = "source_missing"
OUTCOME_IGNORED = "ignored"
# CB-12: outcome classes that signal a down dependency. Each drives its own
# identical-outcome streak; switching between them restarts the streak.
DEPENDENCY_DOWN_OUTCOMES = frozenset({OUTCOME_TIMEOUT, OUTCOME_NOT_ACCEPTING})


def classify_outcome(error: BaseException) -> str:
    """CB-1: map an attempt's exception to its outcome class.

    SuperwhisperNotAcceptingError → "superwhisper-not-accepting" (CB-11: no
    session dir within the accept window; checked first, it is a TimeoutError
    subclass), TimeoutError → "timeout" (poll deadline or abandoned stub),
    PermanentFileError → "permanent" (LLM refused the contract; not a
    dependency signal), everything else → "transient".

    A ``PermanentFileError`` converted from a media-preflight refusal carries
    that refusal's class (``source_corrupt`` / ``source_missing``) as an
    ``outcome`` attribute; it is returned instead of the generic "permanent"
    so the state says why the source was refused (LAG-914).
    """
    if isinstance(error, SuperwhisperNotAcceptingError):
        return OUTCOME_NOT_ACCEPTING
    if isinstance(error, TimeoutError):
        return OUTCOME_TIMEOUT
    if isinstance(error, PermanentFileError):
        return getattr(error, "outcome", OUTCOME_PERMANENT)
    return OUTCOME_TRANSIENT


def _price_attempt_budget(state: dict) -> tuple[float, str]:
    """LAG-917 / CB-22: the next attempt's wait budget and which ceiling set it.

    Ceilings apply in order, the smallest winning:
      - SUPERWHISPER_TIMEOUT (the full budget);
      - PER_ATTEMPT_BUDGET_S (LAG-917, default 1800 s) unless <= 0;
      - DEPENDENCY_DOWN_ATTEMPT_TIMEOUT (CB-22, default 600 s) only while the
        circuit breaker's ``dependency_down`` flag is up (and > 0).

    The per-attempt cap's proof-of-life exemption lives in the wait itself
    (CB-24): an in-flight LLM pass on our recording lifts the deadline to
    SUPERWHISPER_TIMEOUT, so a genuine long meeting is never cut short.

    Returns:
        ``(budget_seconds, reason)`` where ``reason`` is "full",
        "per_attempt_budget", or "dependency_down".
    """
    budget = float(SUPERWHISPER_TIMEOUT)
    reason = "full"
    if 0 < PER_ATTEMPT_BUDGET_S < budget:
        budget = float(PER_ATTEMPT_BUDGET_S)
        reason = "per_attempt_budget"
    if state.get("circuit_breaker", {}).get("dependency_down") and 0 < DEPENDENCY_DOWN_ATTEMPT_TIMEOUT < budget:
        budget = float(DEPENDENCY_DOWN_ATTEMPT_TIMEOUT)
        reason = "dependency_down"
    return budget, reason


def attempt_timeout_budget(state: dict) -> float:
    """CB-22 (LAG-803) / LAG-917: the wait budget for the next attempt.

    An attempt is capped at PER_ATTEMPT_BUDGET_S (default 1800 s) so a single
    hung input cannot burn SUPERWHISPER_TIMEOUT (3600 s) per attempt and starve
    the queue. While the circuit breaker's ``dependency_down`` flag is up, the
    smaller fast-fail budget (DEPENDENCY_DOWN_ATTEMPT_TIMEOUT, default 600 s)
    wins. A non-positive cap disables that ceiling. Never longer than the full
    budget. The flag clears on the first completion (CB-3), so the attempt
    after a success is priced at the full budget again (CB-23). Pure: reads
    state only.

    Args:
        state: The pipeline state dict (reads the ``circuit_breaker`` sub-dict).

    Returns:
        The per-attempt wait budget in seconds.
    """
    return _price_attempt_budget(state)[0]


def _compose_breaker_notification(state: dict) -> str:
    """CB-4: the dependency-down page copy, naming the retry-queue size."""
    retry_queue = sum(1 for v in state.get("processed", {}).values() if v.get("status") == "failed_retry")
    return f"Superwhisper not producing results — {retry_queue} files in retry queue"


def _notify(message: str, title: str) -> bool:
    """One osascript notification, text passed as argv and never interpolated
    into AppleScript source (ES-2). Failure returns False, never raises (ES-6)."""
    try:
        result = subprocess.run(
            [
                OSASCRIPT_BIN,
                "-e",
                "on run argv",
                "-e",
                "display notification (item 1 of argv) with title (item 2 of argv)",
                "-e",
                "end run",
                message,
                title,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError) as error:
        print(f"⚠️  notification failed ({title}): {error}", flush=True)
        return False


def report_startup_gap(
    state: dict,
    gap_s: float | None,
    *,
    pending_count: int | None,
    pending_error: str | None = None,
    now: float | None = None,
) -> bool:
    """Emit one gap event and notify for absences beyond the threshold.

    Returns True only when a notification was delivered. The cooldown epoch is
    persisted before the notification attempt, matching CB-8: a crash or a
    launchd restart loop cannot send the same alert repeatedly. Unknown and
    fresh gaps need no report; ``measure_startup_gap`` already logs unknowns.
    Pending/disk/notification failures are fields on the single gap event.
    """
    if gap_s is None or gap_s <= STARTUP_GAP_THRESHOLD_S:
        return False

    now = time.time() if now is None else now
    disk, disk_error = _disk_snapshot_or_unknown(now=now)
    notification_error = None
    gap_state = state.setdefault("startup_gap", {})
    last_notified = gap_state.get("last_notified_epoch")
    cooldown = (
        isinstance(last_notified, (int, float))
        and not isinstance(last_notified, bool)
        and now - last_notified < STARTUP_GAP_NOTIFY_COOLDOWN_S
    )
    notified = False
    if not cooldown:
        gap_state["last_notified_epoch"] = now
        save_state(state)
        pending_text = "unknown" if pending_count is None else f"{pending_count} pending file(s)"
        free_text = "unknown" if disk["min_free_gb"] is None else f"{disk['min_free_gb']:.1f} GiB"
        duration = str(timedelta(seconds=int(gap_s)))
        try:
            notified = _notify(
                f"Daemon resumed after {duration} — {pending_text}; disk free {free_text}",
                STARTUP_GAP_NOTIFY_TITLE,
            )
            if not notified:
                notification_error = "notifier returned false"
        except Exception as error:  # noqa: BLE001 — startup telemetry must never stop the daemon
            notification_error = str(error)

    _log_telemetry_event(
        "startup_gap",
        now,
        gap_s=gap_s,
        pending_count=pending_count,
        disk_free_bytes=disk["min_free_bytes"],
        disk_free_gb=disk["min_free_gb"],
        pending_error=pending_error,
        disk_error=disk_error,
        notification_error=notification_error,
    )
    return notified


def _notify_dependency_down(state: dict) -> bool:
    """CB-4: the dependency-down page. Failure returns False, never raises."""
    return _notify(_compose_breaker_notification(state), CIRCUIT_BREAKER_NOTIFY_TITLE)


def record_attempt_result(state: dict, outcome: str, *, now: float | None = None) -> bool:
    """CB-2/3/4/8: record an attempt outcome; return True exactly when the flag trips.

    A non-dependency outcome resets the streak (CB-5) but does not count toward
    a new one — only *identical consecutive* dependency-down outcomes drive the
    breaker: K ``timeout`` in a row, or K ``superwhisper-not-accepting`` in a
    row (CB-12). Switching from one to the other restarts the streak at 1, so
    ``flagged_by_outcome`` always names a single, consistent failure shape.
    Every outcome is also mirrored to the heartbeat's ``last_outcome`` (CB-13).
    On a trip: set ``dependency_down`` (sticky until a completion), stamp the
    notification epoch for the shared cooldown (CB-8, persisted in state so a
    daemon restart cannot re-page), fire one notification (CB-4), and force a
    heartbeat so the flag is visible from the next write onward (CB-6). The
    notification is guarded: a failed page must not break attempt bookkeeping.

    Args:
        state: The pipeline state dict (``circuit_breaker`` sub-dict maintained here).
        outcome: One of ``OUTCOME_TIMEOUT`` / ``OUTCOME_NOT_ACCEPTING`` /
            ``OUTCOME_PERMANENT`` / ``OUTCOME_TRANSIENT`` / ``OUTCOME_SUCCESS``.
        now: Bookkeeping clock (epoch seconds); defaults to ``time.time()``. Tests
            inject a fixed clock.

    Returns:
        True exactly on the attempt that trips the breaker.
    """
    breaker = state.setdefault("circuit_breaker", {})
    now = time.time() if now is None else now
    write_heartbeat("processing", last_outcome=outcome)  # CB-13 (throttled; outcome cached regardless)

    if outcome == OUTCOME_SUCCESS:
        breaker["streak"] = 0
        breaker["last_outcome"] = OUTCOME_SUCCESS
        breaker["relaunch_used"] = False  # CB-17: only a completion ends the relaunch episode
        if breaker.get("dependency_down"):
            breaker["dependency_down"] = False
            write_heartbeat("processing", dependency_down=False, force=True)
        return False

    if outcome not in DEPENDENCY_DOWN_OUTCOMES:
        breaker["streak"] = 0
        breaker["last_outcome"] = outcome
        return False

    if breaker.get("last_outcome") != outcome:
        breaker["streak"] = 0  # CB-12: a different dependency-down class starts a new streak
    breaker["last_outcome"] = outcome
    breaker["streak"] = breaker.get("streak", 0) + 1
    if breaker["streak"] < CIRCUIT_BREAKER_THRESHOLD:
        return False
    last_notified = breaker.get("last_notified_epoch")

    now_is_new_epoch = last_notified is None or (now - last_notified) >= CIRCUIT_BREAKER_NOTIFY_COOLDOWN
    if not breaker.get("dependency_down"):
        # First trip: raise the flag (sticky until a completion clears it).
        breaker["dependency_down"] = True
        breaker["flagged_by_outcome"] = outcome
        breaker["flagged_at"] = now
    elif not now_is_new_epoch:
        return False  # still down, reminder suppressed inside the cooldown window
    if now_is_new_epoch:
        # First page or a cooldown-expired reminder while still down (CB-8):
        # stamp the shared epoch BEFORE paging, so a restart mid-page cannot
        # double-fire, then page. The sender itself is failure-guarded.
        breaker["last_notified_epoch"] = now
        try:
            _notify_dependency_down(state)
        except Exception as error:  # noqa: BLE001 — CB-4: never abort attempt bookkeeping
            print(f"⚠️  circuit breaker: notification failed: {error}", flush=True)
        write_heartbeat("processing", dependency_down=True, force=True)
    return True


# ── Guarded auto-relaunch (LAG-804, spec CB-14..CB-20) ─────────────────────
# Circuit-breaker action 3: the known cure for a zombie Superwhisper (quit the
# app, open it again) ran by hand on Sep 13 and Oct 8. The daemon now runs it
# itself - once per dependency-down episode, only while the idle gate is clear,
# never inside the cooldown. Every guard fails closed: a refusal leaves the
# CB-4 page as the escalation. No daemon kickstart: the remedy runs between
# attempts, so no wait is in flight, and `kickstart -k` on our own label would
# kill the remedy mid-step (see the spec's LAG-804 deviation note).

SUPERWHISPER_APP_NAME = "Superwhisper"
RELAUNCH_NOTIFY_TITLE = "Transcriber auto-relaunch"
# CB-14: only "never took the handoff" has a confirmed relaunch cure.
RELAUNCH_OUTCOMES = frozenset({OUTCOME_NOT_ACCEPTING})
RELAUNCH_QUIT_TIMEOUT = 30  # seconds for the osascript quit call (WD-7)
RELAUNCH_CHECK_TIMEOUT = 10  # seconds for one "is running" probe
RELAUNCH_OPEN_TIMEOUT = 30  # seconds for `open -a`
RELAUNCH_QUIT_GRACE = 30  # seconds the app gets to exit before quit_failed
RELAUNCH_POLL_INTERVAL = 1.0
RELAUNCH_WARMUP_SECONDS = 20  # let the relaunched app settle before the next handoff

# Guard results: refusals (nothing ran) and remedy results (the remedy ran).
RELAUNCH_NOT_ELIGIBLE = "not_eligible"
RELAUNCH_DISABLED = "disabled"
RELAUNCH_ALREADY_USED = "already_used"
RELAUNCH_COOLDOWN = "cooldown"
RELAUNCH_BUSY = "busy"
RELAUNCH_IN_PROGRESS = "in_progress"  # persisted before the remedy; left behind only by a crash
RELAUNCH_RELAUNCHED = "relaunched"
RELAUNCH_QUIT_FAILED = "quit_failed"
RELAUNCH_FAILED = "relaunch_failed"


def _superwhisper_is_running() -> bool:
    """True unless osascript positively reports Superwhisper is not running.

    Fails closed (CB-18): a probe that errors or times out reads as "still
    running", so the remedy never opens the app on top of a live instance.
    """
    try:
        result = subprocess.run(
            [OSASCRIPT_BIN, "-e", f'application "{SUPERWHISPER_APP_NAME}" is running'],
            capture_output=True,
            text=True,
            check=False,
            timeout=RELAUNCH_CHECK_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as error:
        print(f"   ⚠️  auto-relaunch: running check failed: {error}", flush=True)
        return True
    return result.returncode != 0 or result.stdout.strip() != "false"


def _relaunch_superwhisper() -> str:
    """CB-18: quit Superwhisper, wait for it to exit, open it again, warm up.

    Returns ``relaunched``, ``quit_failed`` (still running after the grace
    period - never force-killed, never reopened) or ``relaunch_failed``
    (``open`` failed). Never raises.
    """
    write_heartbeat("processing", force=True)  # HB-11: the remedy blocks for up to ~2 min
    try:
        subprocess.run(
            [OSASCRIPT_BIN, "-e", f'tell application "{SUPERWHISPER_APP_NAME}" to quit'],
            capture_output=True,
            text=True,
            check=False,
            timeout=RELAUNCH_QUIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as error:
        # A hung quit can still have worked: the running check below decides.
        print(f"   ⚠️  auto-relaunch: quit call failed: {error}", flush=True)

    deadline = time.time() + RELAUNCH_QUIT_GRACE
    while _superwhisper_is_running():
        if time.time() >= deadline:
            write_heartbeat("processing", force=True)
            return RELAUNCH_QUIT_FAILED
        write_heartbeat("processing")
        time.sleep(RELAUNCH_POLL_INTERVAL)

    try:
        opened = subprocess.run(
            [OPEN_BIN, "-a", SUPERWHISPER_APP_NAME],
            capture_output=True,
            text=True,
            check=False,
            timeout=RELAUNCH_OPEN_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as error:
        print(f"   ⚠️  auto-relaunch: open failed: {error}", flush=True)
        write_heartbeat("processing", force=True)
        return RELAUNCH_FAILED
    if opened.returncode != 0:
        print(f"   ⚠️  auto-relaunch: open exited {opened.returncode}: {opened.stderr.strip()}", flush=True)
        write_heartbeat("processing", force=True)
        return RELAUNCH_FAILED

    time.sleep(RELAUNCH_WARMUP_SECONDS)
    write_heartbeat("processing", force=True)
    return RELAUNCH_RELAUNCHED


def _relaunch_refusal(breaker: dict, now: float) -> str | None:
    """CB-15/16/17/20: the first guard that refuses, or None when all are green.

    Cheap guards first; the idle gate (a filesystem read) runs last and is a
    single read - a busy gate blocks, it never waits and proceeds (CB-15).
    """
    if not SUPERWHISPER_AUTO_RELAUNCH:
        return RELAUNCH_DISABLED
    if breaker.get("relaunch_used"):
        return RELAUNCH_ALREADY_USED
    last = breaker.get("last_relaunch_epoch")
    if last is not None and (now - last) < SUPERWHISPER_RELAUNCH_COOLDOWN:
        return RELAUNCH_COOLDOWN
    if not _is_superwhisper_idle():
        return RELAUNCH_BUSY
    return None


def _notify_relaunch(message: str) -> None:
    """CB-19: a failed notification never stops the remedy or its bookkeeping."""
    try:
        _notify(message, RELAUNCH_NOTIFY_TITLE)
    except Exception as error:  # noqa: BLE001 — ES-6
        print(f"⚠️  auto-relaunch: notification failed: {error}", flush=True)


def maybe_relaunch_superwhisper(state: dict, *, now: float | None = None) -> str:
    """CB-14..CB-20: run the guarded relaunch if this attempt made it due.

    Call after ``record_attempt_result``. Eligible only while the breaker's
    current streak is a relaunch outcome at or above K (CB-14). The cap is
    stamped and saved BEFORE the remedy (CB-17), so a crash cannot fire it
    twice; only a completion clears it (``record_attempt_result``).

    Args:
        state: The pipeline state dict (``circuit_breaker`` sub-dict maintained here).
        now: Bookkeeping clock (epoch seconds); defaults to ``time.time()``.

    Returns:
        ``not_eligible``, a refusal (``disabled``, ``already_used``,
        ``cooldown``, ``busy``) or a remedy result (``relaunched``,
        ``quit_failed``, ``relaunch_failed``).
    """
    breaker = state.get("circuit_breaker") or {}
    if breaker.get("last_outcome") not in RELAUNCH_OUTCOMES or breaker.get("streak", 0) < CIRCUIT_BREAKER_THRESHOLD:
        return RELAUNCH_NOT_ELIGIBLE
    now = time.time() if now is None else now

    if refusal := _relaunch_refusal(breaker, now):
        print(f"   ⚡ auto-relaunch refused ({refusal}): Superwhisper not accepting handoffs", flush=True)
        return refusal

    breaker["relaunch_used"] = True
    breaker["last_relaunch_epoch"] = now
    breaker["last_relaunch_result"] = RELAUNCH_IN_PROGRESS
    save_state(state)  # CB-17: persisted before the remedy runs

    retry_queue = sum(1 for v in state.get("processed", {}).values() if v.get("status") == "failed_retry")
    print("   ⚡ auto-relaunch: quitting and reopening Superwhisper", flush=True)
    _notify_relaunch(f"Superwhisper not accepting handoffs - relaunching it ({retry_queue} files in retry queue)")
    try:
        result = _relaunch_superwhisper()
    except Exception as error:  # noqa: BLE001 — the remedy must never break attempt bookkeeping
        print(f"   ⚠️  auto-relaunch: remedy crashed: {error}", flush=True)
        result = RELAUNCH_FAILED
    breaker["last_relaunch_result"] = result
    print(f"   ⚡ auto-relaunch result: {result}", flush=True)

    if result == RELAUNCH_RELAUNCHED:
        _notify_relaunch("Superwhisper relaunched - queued files retry on the next attempt")
    else:
        _notify_relaunch(f"Superwhisper relaunch failed ({result}) - quit and reopen it by hand")
    return result


def parse_superwhisper_output(raw_output: str) -> tuple[str, str, str]:
    """Parse Superwhisper output → (category, filename, analysis).

    Expects CATEGORY:<name> / FILENAME:<title> header lines followed by the analysis body.
    Falls back to DEFAULT/'Unknown Meeting'; raises PermanentFileError if no body.
    """
    lines = raw_output.strip().split("\n")
    category, filename, analysis_start = DEFAULT_CATEGORY, DEFAULT_FILENAME, 0

    for i, line in enumerate(lines):
        if line.startswith(CATEGORY_HEADER):
            category = re.sub(r"[^\x00-\x7F]", "", line.split(CATEGORY_HEADER, 1)[1].strip().upper()).strip()
            if category not in FOLDERS:
                print(f"   ⚠️  Unknown category '{category}', falling back to DEFAULT", flush=True)
                category = DEFAULT_CATEGORY
        elif line.startswith(FILENAME_HEADER):
            filename = line.split(FILENAME_HEADER, 1)[1].strip().translate(_FILENAME_SANITIZE) or filename
        else:
            continue
        analysis_start = i + 1

    analysis_start = next((i for i in range(analysis_start, len(lines)) if lines[i].strip()), len(lines))
    if not (analysis := "\n".join(lines[analysis_start:]).strip()):
        raise PermanentFileError(
            "Superwhisper output has no analysis body. Check the Custom Mode prompt outputs CATEGORY: / FILENAME: followed by content."
        )
    return category, filename, analysis


def _media_preflight_failure(error: MediaPreflightError) -> PermanentFileError:
    """LAG-914: carry a preflight refusal's outcome onto the permanent error.

    The existing ``PermanentFileError`` handler records ``failed_permanent``;
    ``classify_outcome`` reads the attached ``outcome`` so the state names
    ``source_corrupt`` or ``source_missing`` instead of a generic "permanent".
    """
    failure = PermanentFileError(str(error))
    failure.outcome = error.outcome  # type: ignore[attr-defined]
    return failure


def _recovery_for_record(error: BaseException, previous: dict | None, attempt: int) -> dict | None:
    """LAG-805: the ``recovery`` value a failed state record stores.

    The error's transcript (attached by wait_for_superwhisper_result), stamped
    with the attempt that produced it. A later attempt that yields no transcript
    keeps the earlier one — a retry must not erase the only copy of a
    transcript. None when no attempt has produced one. Never saved as a note.
    """
    recovery = getattr(error, "recovery", None)
    if isinstance(recovery, dict):
        return {**recovery, "attempt": attempt}
    return previous if isinstance(previous, dict) else None


def process_audio(file_path: str, timestamp, state: dict) -> tuple[bool, str | None]:
    """Full pipeline: mode switch → handoff → parse → save; returns (success, category|None).

    Every attempt outcome is classified (CB-1) and recorded through the circuit
    breaker (LAG-801, spec CB-*): the per-file record carries the outcome class,
    and a streak of identical timeout outcomes trips ``dependency_down``.

    The attempt is counted at its start (CB-21, LAG-807): the incremented
    ``attempts`` is persisted with ``status: "in_progress"`` before the
    Superwhisper wait begins, and the outcome bookkeeping reuses that number,
    so a crash or kickstart inside the wait cannot lose the attempt and a
    failure cannot count it twice. The heartbeat names the attempt while it
    runs (HB-13). A ``FatalAPIError`` is a service fault, not an attempt on
    this file: the previous record is restored.

    While the breaker's ``dependency_down`` flag is up the attempt is priced
    at the fast-fail budget instead of the full one (CB-22, LAG-803) — see
    ``attempt_timeout_budget``.
    """
    global _heartbeat_in_flight
    processed = state.setdefault("processed", {})
    previous = processed.get(file_path)
    previous_recovery = (previous or {}).get("recovery")  # LAG-805: carried for _recovery_for_record
    attempts = (previous or {}).get("attempts", 0) + 1  # CB-21: this attempt's number
    budget, price = _price_attempt_budget(state)  # CB-22 / LAG-917: which ceiling priced this attempt
    if price == "dependency_down":
        print(
            f"   ⚡ dependency_down: attempt priced at {budget:g}s fast-fail budget (full: {SUPERWHISPER_TIMEOUT}s)",
            flush=True,
        )
    elif price == "per_attempt_budget":
        print(
            f"   ⏱️  attempt priced at {budget:g}s per-attempt budget (full: {SUPERWHISPER_TIMEOUT}s)",
            flush=True,
        )
    started = time.time()
    processed[file_path] = {
        **(previous or {}),
        "status": STATUS_IN_PROGRESS,
        "attempts": attempts,
        "attempt_started_at": _now_local().isoformat(),
    }
    save_state(state)  # CB-21: on disk before the wait begins
    _heartbeat_in_flight = {"path": file_path, "attempt": attempts, "started": started}  # HB-13

    try:
        return _run_attempt(file_path, timestamp, state, attempts, previous_recovery, budget)
    except FatalAPIError:
        if previous is None:
            processed.pop(file_path, None)
        else:
            processed[file_path] = previous
        save_state(state)
        raise
    finally:
        _heartbeat_in_flight = None


def _run_attempt(
    file_path: str,
    timestamp,
    state: dict,
    attempts: int,
    previous_recovery: dict | None,
    budget: float,
) -> tuple[bool, str | None]:
    """One counted attempt for ``process_audio``; ``attempts`` already includes it (CB-21).

    ``previous_recovery`` is the prior record's ``recovery`` value (LAG-805): a
    retry that yields no transcript must not erase the earlier one.
    ``budget`` is this attempt's wait budget (CB-22, LAG-803), priced by
    ``attempt_timeout_budget`` before the wait.
    """
    processed = state["processed"]
    expected_duration_ms: int | None = None
    try:
        # LAG-914: media preflight before ANY Superwhisper call (the mode
        # switch and idle wait are calls too). A moov-less capture or missing
        # file is permanently refused; a below-minimum clip becomes ``ignored``
        # (STB-10). A healthy atom table also yields the duration R3/R6 need,
        # so afinfo runs only when the table cannot supply it.
        try:
            media = preflight_media(file_path, min_duration_s=MIN_AUDIO_DURATION_S)
        except MediaPreflightError as exc:
            if isinstance(exc, MediaTooShortError):
                raise
            raise _media_preflight_failure(exc) from exc
        # R3+R6: compute source audio duration for correlation + scaled poll budget.
        expected_duration_ms = media.duration_ms
        if expected_duration_ms is None:
            expected_duration_ms = get_audio_duration_ms(file_path)
        if expected_duration_ms:
            print(f"   📏 Source audio duration: {expected_duration_ms} ms", flush=True)

        check_disk_space()  # DS-2: no Superwhisper handoff below the floor
        # LAG-1057: the same cross-process lock analyze_file holds, so a podscribe
        # run and the meetings daemon never interleave mode switches/handoffs.
        # Held from mode switch through the result; released before the outcome
        # bookkeeping and any auto-relaunch. Acquisition retries non-blocking while
        # refreshing the heartbeat: a blocking flock here left the daemon looking
        # dead to health_check (DEFAULT_MAX_AGE=300) whenever podscribe held the
        # lock for minutes, so the watchdog kickstarted it in a loop.
        lock_waited: list[bool] = []

        def _heartbeat_while_lock_waiting() -> None:
            lock_waited.append(True)
            write_heartbeat("processing")

        lock_entry = time.time()
        with superwhisper_lock(timeout=budget, on_wait=_heartbeat_while_lock_waiting):
            # LAG-1057 review: `since` must postdate lock acquisition. Set before
            # the lock, it let a leftover recording from a failed podscribe run
            # pass the R3 duration match and be adopted as this session.
            since = time.time()
            # When the lock was contended, its wait comes out of this attempt's
            # existing budget; an uncontended acquire leaves the budget untouched.
            remaining = max(0.0, budget - (since - lock_entry)) if lock_waited else budget
            if remaining <= 0:
                raise TimeoutError(
                    f"Superwhisper attempt budget of {budget:.0f}s was consumed waiting for the shared "
                    f"Superwhisper lock; {Path(file_path).name} will retry on the next cycle"
                )
            switch_superwhisper_mode()
            handed_off_at = handoff_to_superwhisper(file_path)  # CB-10: accept window opens here
            raw_result = wait_for_superwhisper_result(
                file_path,
                since=since,
                expected_duration_ms=expected_duration_ms,
                handed_off_at=handed_off_at,
                timeout=remaining,
            )
        category, ai_filename, analysis = parse_superwhisper_output(raw_result)

        fname = f"{timestamp.strftime(TIMESTAMP_FORMAT)} - {ai_filename.removesuffix(MARKDOWN_EXT)}{MARKDOWN_EXT}"
        if output_path := save_output(category, fname, analysis):
            print(f"   ✅ Analysis saved: {output_path}", flush=True)

        processed[file_path] = {
            "status": "complete",
            "category": category,
            "timestamp": timestamp.isoformat(),
            "processed_at": _now_local().isoformat(),
            "attempts": attempts,  # CB-21: counted at start, never re-incremented
            "outcome": OUTCOME_SUCCESS,  # CB-7: LAG-801 attempt classification
            "recording_dir": getattr(raw_result, "recording_dir", None),  # LAG-911 provenance
        }
        record_attempt_result(state, OUTCOME_SUCCESS)
        save_state(state)
        return True, category
    except FatalAPIError:
        raise
    except InsufficientDiskError as e:
        # DS-3 (LAG-909): environmental, never permanent. Fixing the disk is the
        # remedy, so a long low-disk window must not age the file into
        # failed_permanent (the generic branch would, at MAX_RETRIES).
        outcome = OUTCOME_INSUFFICIENT_DISK
        print(
            f"   💾 Disk gate for {Path(file_path).name}: {e} — will retry on next cycle "
            f"(attempt {attempts}; never escalates to permanent)",
            flush=True,
        )
        processed[file_path] = {
            "status": "failed_retry",  # DS-3: never failed_permanent
            "error": str(e),
            "processed_at": _now_local().isoformat(),
            "attempts": attempts,  # CB-21: counted at start, never re-incremented
            "expected_duration_ms": expected_duration_ms,
            "outcome": outcome,
            "recovery": previous_recovery,  # DS-4: keep an earlier transcript, never invent one
            "disk_free_gb": e.free_gb,
            "attempt_budget_s": budget,  # CB-22: priced at attempt start like every attempt
        }
        record_attempt_result(state, outcome)
    except MediaTooShortError as e:
        # STB-10 (LAG-916): below the minimum duration is not a Superwhisper
        # attempt — no handoff happened, so the circuit-breaker streak is not
        # touched (an ``ignored`` stub between two timeouts must not hide a
        # dependence) and the status is terminal so discovery stops re-queueing.
        print(f"   ⏭️  Ignoring {Path(file_path).name}: {e}", flush=True)
        processed[file_path] = {
            "status": STATUS_IGNORED,
            "error": str(e),
            "processed_at": _now_local().isoformat(),
            "attempts": attempts,
            "duration_ms": e.duration_ms,
            "outcome": OUTCOME_IGNORED,
            "attempt_budget_s": budget,
        }
    except PermanentFileError as e:
        outcome = classify_outcome(e)
        print(f"   🛑 Permanent error for {Path(file_path).name}: {e}", flush=True)
        processed[file_path] = {
            "status": "failed_permanent",
            "error": str(e),
            "processed_at": _now_local().isoformat(),
            "attempts": attempts,  # CB-21: counted at start, never re-incremented
            "expected_duration_ms": expected_duration_ms,
            "outcome": outcome,  # CB-7: LAG-801 attempt classification
            "recovery": _recovery_for_record(e, previous_recovery, attempts),  # LAG-805
            "attempt_budget_s": budget,  # CB-22: LAG-803 wait budget this attempt was priced at
        }
        record_attempt_result(state, outcome)
    except Exception as e:
        outcome = classify_outcome(e)
        print(f"   ❌ Failed to process {Path(file_path).name} [{outcome}]: {e}", flush=True)
        processed[file_path] = {
            "status": "failed_permanent" if attempts >= MAX_RETRIES else "failed_retry",
            "error": str(e),
            "processed_at": _now_local().isoformat(),
            "attempts": attempts,
            "expected_duration_ms": expected_duration_ms,
            "outcome": outcome,  # CB-7: LAG-801 attempt classification
            "recovery": _recovery_for_record(e, previous_recovery, attempts),  # LAG-805
            "attempt_budget_s": budget,  # CB-22: LAG-803 wait budget this attempt was priced at
        }
        record_attempt_result(state, outcome)
        try:
            maybe_relaunch_superwhisper(state)  # CB-14..CB-20 (LAG-804)
        except Exception as relaunch_error:  # noqa: BLE001 — never break attempt bookkeeping
            print(f"   ⚠️  auto-relaunch guard failed: {relaunch_error}", flush=True)
        print(
            "   "
            + (
                f"🛑 Permanently failed after {attempts} attempts"
                if attempts >= MAX_RETRIES
                else f"🔄 Will retry on next cycle (attempt {attempts}/{MAX_RETRIES})"
            ),
            flush=True,
        )
    save_state(state)
    return False, None


def _parse_recovery_candidate(entry: Path, mtime: float) -> tuple[float, datetime, int, str, Path] | None:
    """Return (mtime, rec_start, duration_ms, llmResult, entry) for a stub with a valid contract, else None.

    The recording `entry` Path is threaded as the 5th element so the caller can mark
    the stub consumed after a successful recovery (R4 closure on the salvage path).

    Reads meta.json exactly once and derives llmResult, datetime, and duration from
    the same parse. Salvage scans every recording dir on startup and every
    SALVAGE_PASS_EVERY_N_CYCLES, so the previous double read compounded as the
    recordings dir filled with completed stubs.
    """
    try:
        meta = json.loads((entry / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    llm = meta.get("llmResult")
    text = str(llm) if llm is not None else None
    if not isinstance(text, str) or (CATEGORY_HEADER not in text and CATEGORY_SECTION_MARKER not in text):
        return None
    try:
        rec_start = datetime.fromisoformat(str(meta.get("datetime")).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        rec_start = datetime.fromtimestamp(mtime, tz=timezone.utc)
    return mtime, rec_start, int(meta.get("duration") or 0), text, entry


def _collect_recovery_candidates(
    recordings_dir: Path, cutoff: float
) -> list[tuple[float, datetime, int, str, Path]] | None:
    """Scan the recordings dir for stubs newer than cutoff with a CATEGORY: contract.

    Skips dirs already marked consumed (R4): the main path writes a stub's output and
    marks it consumed, so re-using it from salvage would duplicate the .md under a
    different audio's timestamp — a salvage-path misroute. Returns None on OSError
    (recordings dir unreadable); empty list if no candidates match.
    """
    candidates: list[tuple[float, datetime, int, str, Path]] = []
    try:
        for entry in recordings_dir.iterdir():
            if not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                continue
            if _is_consumed(entry):
                continue  # R4: main path already wrote this stub's output
            if (cand := _parse_recovery_candidate(entry, mtime)) is not None:
                candidates.append(cand)
    except OSError as e:
        print(f"⚠️  Recovery scan: could not list recordings dir: {e}", flush=True)
        return None
    return candidates


def _derive_audio_ts(path: str, entry: dict) -> datetime | None:
    """Derive the audio recording timestamp from a failed entry's state.

    Failed entries don't carry a `timestamp` field (the success path sets it). Fall
    back to get_audio_timestamp() on the audio path, then to the state's processed_at.
    """
    if entry.get("timestamp"):
        try:
            return datetime.fromisoformat(entry["timestamp"])
        except ValueError:
            pass
    if Path(path).exists():
        return get_audio_timestamp(path)
    try:
        return datetime.fromisoformat(entry["processed_at"])
    except (ValueError, KeyError):
        return None


def _find_best_candidate_by_duration(
    candidates, expected_duration_ms: int | None
) -> tuple[float, datetime, int, str, Path] | None:
    """R8: Pick the most-recently-modified candidate whose duration matches expected within tolerance.

    The previous datetime-window match was unreliable because meta.json's `datetime` field
    is the recording dir's creation time (set by Superwhisper at handoff), not the audio's
    recording start time. When iCloud sync delays the .m4a arrival by ~20h (as on Jul 23),
    the dir creation time is ~20h off from the audio recording time, and the window match
    fails. Duration is a stable per-audio identifier set by Superwhisper from the source
    audio file, so it survives sync delays and dir-creation-time skew.

    Index-based (not unpacked) so the helper tolerates both the 4-tuples constructed
    directly in tests and the 5-tuples produced by `_collect_recovery_candidates`.
    """
    if not expected_duration_ms:
        return None
    best = None
    for cand in candidates:
        mtime, duration_ms = cand[0], cand[2]
        if (
            duration_ms
            and abs(duration_ms - expected_duration_ms) <= expected_duration_ms * DURATION_MATCH_TOLERANCE
            and (best is None or mtime > best[0])
        ):
            best = cand
    return best


def _find_best_candidate(candidates, audio_utc: datetime) -> tuple[float, datetime, int, str, Path] | None:
    """Legacy datetime-window match — kept as fallback when duration is unavailable.

    Window: [audio_start - 5min, audio_start + duration + 30min]. The wide upper
    bound covers JPR's recording start → stop → SW handoff → LLM pass start.

    Index-based (not unpacked) so the helper tolerates both 4- and 5-tuple candidates.
    """
    best = None
    for cand in candidates:
        mtime, rec_start, duration_ms = cand[0], cand[1], cand[2]
        if rec_start.tzinfo is None:
            # meta.datetime is written by Superwhisper on the user's Mac in local
            # time (Europe/Oslo). Treat naive as Oslo, not UTC — the previous UTC
            # assumption contributed to the legacy match being unreliable.
            rec_start = rec_start.replace(tzinfo=OSLO_TZ)
        delta = (rec_start - audio_utc).total_seconds()
        upper = duration_ms / 1000 + 1800
        if -300 <= delta <= upper and (best is None or mtime > best[0]):
            best = cand
    return best


def recover_failed_permanent(state: dict, max_age_days: int = 7) -> int:
    """Salvage analysis from failed_permanent entries whose Superwhisper stubs later completed.

    The stability fast-fail can mark a file failed_permanent while Superwhisper is still
    writing the LLM result. The stubs eventually get a valid llmResult; without recovery,
    that work is silently lost. This scans the recordings dir for stubs newer than
    max_age_days whose meta.json has a CATEGORY: contract, matches each against a
    failed_permanent entry by audio duration (R8 — datetime-window match was unreliable
    when iCloud sync delayed the .m4a arrival), and — if matched — parses, saves the
    .md, and flips the state entry to complete.

    Returns the number of entries recovered.
    """
    recordings_dir = Path(SUPERWHISPER_RECORDINGS_DIR)
    if not recordings_dir.exists():
        return 0

    processed = state.get("processed", {})
    failed = {path: entry for path, entry in processed.items() if entry.get("status") == "failed_permanent"}
    if not failed:
        return 0

    cutoff = time.time() - max_age_days * 86400
    candidates = _collect_recovery_candidates(recordings_dir, cutoff)
    if not candidates:
        return 0

    recovered = 0
    for path, entry in failed.items():
        # R8: prefer duration match. Try state-stored duration first, then re-derive
        # from the audio file if it still exists.
        expected_duration_ms = entry.get("expected_duration_ms")
        if not expected_duration_ms and Path(path).exists():
            expected_duration_ms = get_audio_duration_ms(path)

        match = _match_recovery_candidate(candidates, path, entry, expected_duration_ms)
        if match is None:
            continue
        best, matched_by_duration, audio_ts_fallback = match
        text = best[3]
        try:
            category, ai_filename, analysis = parse_superwhisper_output(text)
        except PermanentFileError:
            continue

        fname = (
            f"{audio_ts_fallback.strftime(TIMESTAMP_FORMAT)} - {ai_filename.removesuffix(MARKDOWN_EXT)}{MARKDOWN_EXT}"
        )
        if not (output_path := save_output(category, fname, analysis)):
            continue
        note = (
            "recovered from late-arriving Superwhisper llmResult (duration match)"
            if matched_by_duration
            else "recovered from late-arriving Superwhisper llmResult"
        )
        print(f"   ♻️  {note} for {Path(path).name}: {output_path}", flush=True)
        # R4: mark the matched stub consumed so a later salvage pass (or a near-matching
        # failed entry) cannot re-match it and write a duplicate .md under another audio.
        _mark_consumed(best[4])
        processed[path] = {
            "status": "complete",
            "category": category,
            "timestamp": audio_ts_fallback.isoformat(),
            "processed_at": _now_local().isoformat(),
            "attempts": entry.get("attempts", 0) + 1,
            "expected_duration_ms": expected_duration_ms,
            "note": note,
        }
        recovered += 1

    if recovered:
        save_state(state)
    return recovered


def _match_recovery_candidate(
    candidates: list[tuple[float, datetime, int, str, Path]],
    path: str,
    entry: dict,
    expected_duration_ms: int | None,
) -> tuple[tuple[float, datetime, int, str, Path], bool, datetime] | None:
    """Find the best Superwhisper stub for a failed_permanent entry.

    Tries duration match first (R8); falls back to legacy datetime-window match if
    duration is unavailable. Returns (best_candidate, matched_by_duration, audio_ts)
    or None if no match. `audio_ts` is Europe/Oslo-aware (naive state timestamps
    are treated as Oslo wall-clock per R10).
    """
    best: tuple[float, datetime, int, str, Path] | None = None
    matched_by_duration = False
    if expected_duration_ms:
        best = _find_best_candidate_by_duration(candidates, expected_duration_ms)
        if best is not None:
            matched_by_duration = True
    if best is None:
        # Fallback to legacy datetime-window match if duration unavailable.
        if (audio_ts := _derive_audio_ts(path, entry)) is None:
            return None
        if audio_ts.tzinfo is None:
            audio_ts = audio_ts.replace(tzinfo=OSLO_TZ)
        audio_utc = audio_ts.astimezone(timezone.utc)
        best = _find_best_candidate(candidates, audio_utc)
        if best is None:
            return None
        return best, False, audio_ts

    # For duration-matched recoveries, still need a timestamp for the output filename.
    audio_ts_fallback = _derive_audio_ts(path, entry)
    if audio_ts_fallback is None:
        return None
    if audio_ts_fallback.tzinfo is None:
        audio_ts_fallback = audio_ts_fallback.replace(tzinfo=OSLO_TZ)
    return best, matched_by_duration, audio_ts_fallback

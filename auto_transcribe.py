"""Auto-transcription daemon: continuously scans for new audio files and processes them.

Runs as a launchd service. See README.md for setup instructions.
"""

import itertools
import sys
import time
from datetime import datetime
from pathlib import Path

from config import (
    DELAY_BETWEEN_FILES,
    FOLDERS,
    ICLOUD_DOWNLOAD_COOLDOWN,
    ICLOUD_DOWNLOAD_TIMEOUT,
    ICLOUD_MAX_DOWNLOADS_PER_CYCLE,
    ICLOUD_PREFLIGHT_DRY_RUN,
    ICLOUD_PREFLIGHT_ENABLED,
    MAX_FILES_PER_CYCLE,
    MAX_RETRIES,
    PER_CYCLE_BUDGET_S,
    SCAN_DAYS_BACK,
    SCAN_INTERVAL,
    STATE_FILE,
    SUPERWHISPER_TIMEOUT,
    WATCH_FOLDER,
)
from icloud_preflight import run_preflight
from pipeline import (
    OSLO_TZ,
    SALVAGE_PASS_EVERY_N_CYCLES,
    STARTUP_GAP_THRESHOLD_S,
    TERMINAL_STATUSES,
    TIMESTAMP_FORMAT,
    FatalAPIError,
    _now_local,
    build_transcript_index,
    count_icloud_placeholders,
    discover_recent_folders,
    get_audio_timestamp,
    is_file_stable,
    load_state,
    measure_startup_gap,
    process_audio,
    recover_failed_permanent,
    report_startup_gap,
    save_state,
    set_heartbeat_writer,
    timestamp_from_path,
    write_heartbeat,
)


def _heartbeat_counts(state: dict) -> dict:
    """Heartbeat context values derived from the pipeline state (HB-6, CB-7)."""
    statuses = [v.get("status") for v in state.get("processed", {}).values()]
    return {
        "state_complete": statuses.count("complete"),
        "failed_permanent": statuses.count("failed_permanent"),
        "dependency_down": bool(state.get("circuit_breaker", {}).get("dependency_down", False)),
    }


def _icloud_placeholder_count() -> dict | None:
    """HB-14 (LAG-814): placeholder count for the scan window; None if counting failed.

    Never raises: telemetry must not cost the scan cycle. None leaves the
    heartbeat carrying the last known count.
    """
    try:
        return count_icloud_placeholders(discover_recent_folders(WATCH_FOLDER, SCAN_DAYS_BACK))
    except Exception as e:  # noqa: BLE001 — telemetry must never break the scan cycle
        print(f"   ⚠️  iCloud placeholder count failed, continuing scan: {e}", flush=True)
        return None


# Emit a heartbeat log line every Nth idle cycle (keeps logs quiet but alive).
IDLE_HEARTBEAT_EVERY_N_CYCLES = 10

# IC-3: stub path -> monotonic time of its last `brctl download` request. Lives
# for the daemon's lifetime; a restart re-requests once, which is harmless.
_icloud_last_requested: dict[str, float] = {}


def run_icloud_preflight() -> int:
    """Request iCloud downloads for placeholder stubs in the scan window (LAG-813, IC-*).

    Returns the number of ``brctl download`` requests issued. Never raises (IC-4):
    a preflight fault must not cost the scan cycle that follows it.
    """
    if not ICLOUD_PREFLIGHT_ENABLED:
        return 0
    try:
        result = run_preflight(
            discover_recent_folders(WATCH_FOLDER, SCAN_DAYS_BACK),
            dry_run=ICLOUD_PREFLIGHT_DRY_RUN,
            timeout=ICLOUD_DOWNLOAD_TIMEOUT,
            cooldown=ICLOUD_DOWNLOAD_COOLDOWN,
            max_requests=ICLOUD_MAX_DOWNLOADS_PER_CYCLE,
            last_requested=_icloud_last_requested,
        )
    except Exception as e:
        print(f"   ⚠️  iCloud preflight failed, continuing scan: {e}", flush=True)
        return 0
    return result.requested


def _iter_unprocessed_audio(watch_folder, state):
    """Yield nonterminal audio paths using the daemon's single discovery filter."""
    for folder_path in discover_recent_folders(watch_folder, SCAN_DAYS_BACK):
        for fp in Path(folder_path).glob("*.m4a"):
            if ".icloud" in (file_path := str(fp)) or ".tmp" in file_path or fp.name.startswith("."):
                continue
            if state.get("processed", {}).get(file_path, {}).get("status") in TERMINAL_STATUSES:
                continue
            yield file_path


def _pending_paths(state) -> set[str]:
    """Queued state entries plus not-yet-terminal audio in the scan window."""
    processed = state.get("processed", {})
    pending = {path for path, record in processed.items() if record.get("status") not in TERMINAL_STATUSES}
    pending.update(_iter_unprocessed_audio(WATCH_FOLDER, state))
    return pending


def _pending_file_count(state):
    """Count queued state entries plus not-yet-terminal audio in the scan window."""
    return len(_pending_paths(state))


def _recording_timestamp(path: str, record: dict | None) -> datetime | None:
    """The recording's own time, from the cheapest source that knows it.

    The state record's ``timestamp`` (set at discovery from the recording
    metadata) wins; then JPR's path naming, which costs no subprocess; the
    caller falls back to the file's mtime. ``processed_at`` is only a last
    resort inside the state record — it is later than the recording, so it
    under-estimates the age and cannot page early.
    """
    for key in ("timestamp", "processed_at"):
        raw = (record or {}).get(key)
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            continue
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(OSLO_TZ).replace(tzinfo=None)
        return parsed
    from_path = timestamp_from_path(path)
    if from_path is not None:
        return from_path
    try:
        return datetime.fromtimestamp(Path(path).stat().st_mtime, tz=OSLO_TZ).replace(tzinfo=None)
    except OSError:
        return None


def _pending_horizon(state, now: datetime | None = None) -> dict:
    """HB-16: the pending queue's depth and oldest recording age, in hours.

    Age derives from each recording's own timestamp, never from discovery
    order: folders are scanned oldest-first, but that says nothing about a
    recording that synced into a newer folder late. Sampled once per scan
    cycle; a failure logs a warning and returns nothing, so the heartbeat keeps
    the previous sample rather than breaking the scan (HB-16).
    """
    try:
        pending = _pending_paths(state)
        now_local = now if now is not None else _now_local()
        oldest_h = None
        for path in pending:
            # A pending entry whose audio and metadata are both gone still
            # counts; dating it "now" is conservative (age 0) and keeps count>0
            # from pairing with a null age, which the reader would take for an
            # empty queue.
            timestamp = _recording_timestamp(path, state.get("processed", {}).get(path)) or now_local
            age_h = max(0.0, (now_local - timestamp).total_seconds() / 3600.0)
            oldest_h = age_h if oldest_h is None else max(oldest_h, age_h)
        return {"pending_count": len(pending), "oldest_pending_age_h": oldest_h}
    except Exception as e:  # noqa: BLE001 — telemetry must never break the scan cycle
        print(f"   ⚠️  Pending horizon sample failed, continuing scan: {e}", flush=True)
        return {}


def _startup_pending_context(state, gap_s):
    """Return (count, error) only when an old gap needs a pending report."""
    if gap_s is None or gap_s <= STARTUP_GAP_THRESHOLD_S:
        return None, None
    try:
        return _pending_file_count(state), None
    except Exception as error:  # noqa: BLE001 — report the failure inside the single gap event
        return None, str(error)


def discover_audio_files(watch_folder, state, transcript_index):
    """Find unprocessed .m4a files; return (path, timestamp) tuples oldest-first, capped at MAX_FILES_PER_CYCLE."""
    audio_files, state_dirty = [], False

    for file_path in _iter_unprocessed_audio(watch_folder, state):
        timestamp = get_audio_timestamp(file_path)
        if (existing := transcript_index.get(timestamp.strftime(TIMESTAMP_FORMAT))) and existing.get("output_path"):
            state.setdefault("processed", {})[file_path] = {
                "status": "complete",
                "category": existing["category"],
                "timestamp": timestamp.isoformat(),
                "processed_at": _now_local().isoformat(),
                "attempts": 0,
                "note": "found in transcript index",
            }
            state_dirty = True
            continue

        if is_file_stable(file_path, wait_seconds=1):
            audio_files.append((file_path, timestamp))

    if state_dirty:
        save_state(state)

    if len(audio_files) > MAX_FILES_PER_CYCLE:
        print(
            f"   📋 {len(audio_files)} files found, processing {MAX_FILES_PER_CYCLE} this cycle ({len(audio_files) - MAX_FILES_PER_CYCLE} deferred to next cycle)",
            flush=True,
        )
    return sorted(audio_files, key=lambda x: x[1])[:MAX_FILES_PER_CYCLE]


def run_scan_cycle(state, transcript_index, cycle_number):
    # LAG-917: the per-cycle budget runs from cycle start, so discovery and
    # preflight time count toward the burn this cycle is allowed to spend.
    cycle_started = time.time()
    # HB-1: at least one heartbeat attempt per scan cycle. The throttle (15 s)
    # may suppress the file write; the 30 s scan interval keeps the file fresh.
    write_heartbeat(
        "scanning",
        cycle=cycle_number,
        icloud_placeholders=_icloud_placeholder_count(),
        **_pending_horizon(state),  # HB-16: one sample per scan cycle
        **_heartbeat_counts(state),
    )
    # IC-5: the request count rides on the next heartbeat — the writer caches it
    # before its throttle check, so a throttled write here still surfaces it on
    # the following one.
    write_heartbeat("scanning", icloud_downloads_requested=run_icloud_preflight())
    new_files = discover_audio_files(WATCH_FOLDER, state, transcript_index)

    if not new_files:
        if cycle_number % IDLE_HEARTBEAT_EVERY_N_CYCLES == 0:
            print(f"[Cycle {cycle_number}] {_now_local().strftime('%H:%M:%S')} - No new files", flush=True)
        return 0

    print(
        f"\n[Cycle {cycle_number}] {_now_local().strftime('%H:%M:%S')} - Found {len(new_files)} file(s) to process",
        flush=True,
    )

    success_count = 0
    processed_count = 0
    deferred_count = 0
    for i, (audio_path, timestamp) in enumerate(new_files, 1):
        # LAG-917: once the cycle budget is spent, defer every remaining file.
        # They get no state record, so discovery re-queues them next cycle;
        # records for files already handled are untouched.
        if PER_CYCLE_BUDGET_S > 0 and (time.time() - cycle_started) >= PER_CYCLE_BUDGET_S:
            deferred_count = len(new_files) - i + 1
            print(
                f"   ⏳ Cycle budget {PER_CYCLE_BUDGET_S:g}s reached — deferring {deferred_count} file(s) to the next cycle",
                flush=True,
            )
            break

        print(f"\n📂 [{i}/{len(new_files)}] {Path(audio_path).parent.name}/{Path(audio_path).name}", flush=True)

        success, category = process_audio(audio_path, timestamp, state)
        processed_count += 1

        success_count += success
        if success:
            transcript_index[timestamp.strftime(TIMESTAMP_FORMAT)] = {"category": category}

        if i < len(new_files):
            print(f"   ⏸️  Pausing {DELAY_BETWEEN_FILES}s before next file...", flush=True)
            time.sleep(DELAY_BETWEEN_FILES)

    failed_count = processed_count - success_count
    print(
        f"\n{'=' * 50}\nCycle {cycle_number} complete: {success_count} succeeded, {failed_count} failed, {deferred_count} deferred\n{'=' * 50}",
        flush=True,
    )

    return success_count


def main():
    print(
        f"{'=' * 60}\n🎙️  Auto-Transcription Service (Superwhisper)\n{'=' * 60}\n"
        f"Watch folder: {WATCH_FOLDER}\nScanning last {SCAN_DAYS_BACK} days of recordings\nScan interval: {SCAN_INTERVAL}s | Delay between files: {DELAY_BETWEEN_FILES}s\n"
        f"Max retries: {MAX_RETRIES} per file | Max files/cycle: {MAX_FILES_PER_CYCLE}\nSuperwhisper timeout: {SUPERWHISPER_TIMEOUT}s | State file: {STATE_FILE}\n{'=' * 60}",
        flush=True,
    )

    # HB-12: this process is the daemon. Declared before the first heartbeat —
    # the writer defaults to "manual", so a heartbeat written ahead of this call
    # would read as an ops run and cost the watchdog a PID probe (HC-17).
    set_heartbeat_writer("daemon")

    # LAG-908: capture the previous heartbeat before milestone 1 replaces it.
    startup_gap_s = measure_startup_gap()

    # HB-7 startup milestone 1/4: configuration loaded (imports/config resolved
    # before main() runs). Forced writes bracket the slow windows of startup so
    # a slow start is not mistaken for a dead daemon.
    write_heartbeat("starting", force=True)

    state = load_state()
    pending_count, pending_error = _startup_pending_context(state, startup_gap_s)
    report_startup_gap(state, startup_gap_s, pending_count=pending_count, pending_error=pending_error)
    statuses = [v.get("status") for v in state.get("processed", {}).values()]
    # HB-7 startup milestone 2/4: state loaded.
    write_heartbeat("starting", **_heartbeat_counts(state), force=True)
    print(
        f"\n📚 Loaded state: {statuses.count('complete')} completed, {statuses.count('failed_permanent')} permanently failed",
        flush=True,
    )

    if statuses.count("failed_permanent") > 0:
        print("♻️  Scanning for late-arriving Superwhisper results to salvage failed_permanent entries...", flush=True)
        recovered = recover_failed_permanent(state)
        if recovered:
            print(f"   ♻️  Recovered {recovered} analysis file(s) from completed Superwhisper stubs", flush=True)
        else:
            print("   — no salvageable stubs found", flush=True)

    # CB-7 (LAG-801): surface a carried-over dependency_down at startup — state
    # persists the flag across restarts, so operators see it before the first scan.
    if state.get("circuit_breaker", {}).get("dependency_down"):
        print(
            "⚡ Circuit breaker: Superwhisper dependency_down carried over from the previous run — "
            "attempts keep failing without producing results. Check that Superwhisper is running and healthy.",
            flush=True,
        )

    print("📚 Building transcript index...", flush=True)
    transcript_index = build_transcript_index(FOLDERS)
    # HB-7 startup milestone 3/4: transcript index built — build_transcript_index
    # walks iCloud-backed vault folders and may stall; its walk also emits
    # throttled heartbeats.
    write_heartbeat("starting", **_heartbeat_counts(state), force=True)
    print(
        f"Found {len(transcript_index)} existing transcripts\n\n🔄 Starting scan loop (every {SCAN_INTERVAL}s)...\n",
        flush=True,
    )

    # HB-7 startup milestone 4/4: scan loop entered.
    write_heartbeat("scanning", force=True)

    for cycle in itertools.count(1):
        try:
            # R8: periodically re-scan for late-arriving Superwhisper stubs to salvage.
            # Runs at startup (above) and every SALVAGE_PASS_EVERY_N_CYCLES cycles, so a
            # stub that completes after daemon start is still recovered.
            if cycle > 1 and (cycle % SALVAGE_PASS_EVERY_N_CYCLES) == 0:
                failed_count = sum(
                    1 for v in state.get("processed", {}).values() if v.get("status") == "failed_permanent"
                )
                if failed_count > 0:
                    print(
                        f"\n♻️  Periodic salvage pass (cycle {cycle}): {failed_count} failed_permanent entries to check",
                        flush=True,
                    )
                    recovered = recover_failed_permanent(state)
                    if recovered:
                        print(f"   ♻️  Recovered {recovered} analysis file(s)", flush=True)

            run_scan_cycle(state, transcript_index, cycle)
        except FatalAPIError as e:
            # PF-16 (writer half): before exiting on a post-exec fatal error, write
            # a phase="fatal" heartbeat so the watchdog escalates instead of
            # kickstarting — the class KeepAlive{SuccessfulExit:false} would
            # otherwise respawn forever. write_heartbeat always forces phase="fatal".
            write_heartbeat("fatal", fatal_reason=str(e))
            print(f"\n🛑 FATAL: {e}\n   Unrecoverable error. Service stopping.", flush=True)
            sys.exit(1)
        except Exception as e:
            print(f"\n❌ Scan cycle {cycle} error: {e}\n   Continuing to next cycle...", flush=True)

        time.sleep(SCAN_INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\n👋 Stopping auto-transcription service...", flush=True)
        sys.exit(0)

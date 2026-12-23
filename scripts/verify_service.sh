#!/bin/bash
# End-to-end, read-only health check for the transcriber service (LAG-921).
#
# Runs the post-incident verification probes in one command:
#   plist lint -> availability -> live daemon PID -> heartbeat -> state ->
#   pending backlog -> Superwhisper -> recordings -> output roots -> disk floor.
#
# Checks run in order and stop at the first failure. A failure prints a
# diagnostic and one REMEDIATION line; success prints one summary line.
#
# Exit codes: 0 healthy, 10-19 the first failed check (see README table).
#
# Read-only contract: this script never writes, creates, moves, or deletes any
# file. It only reads files, queries launchctl/osascript/plutil, and invokes
# preflight.sh's read-only availability and disk-space verbs.
#
# Every path is env-overridable for tests and non-default deployments:
#   VERIFY_PLIST / VERIFY_DAEMON_PLIST   installed daemon plist
#   VERIFY_LABEL                         launchd job label
#   VERIFY_PREFLIGHT                     preflight.sh path
#   VERIFY_HEARTBEAT / VERIFY_HEARTBEAT_FILE
#   VERIFY_STATE / VERIFY_STATE_FILE
#   VERIFY_RECORDINGS_DIR                Superwhisper recordings directory
#   VERIFY_OUTPUT_ROOTS                  colon-separated output roots
#   VERIFY_HEARTBEAT_MAX_AGE_S           heartbeat staleness threshold (300)
#   VERIFY_HEARTBEAT_SCHEMA              expected heartbeat schema version (2)
#   VERIFY_BACKLOG_MAX_AGE_H             pending backlog threshold in hours (120)
#   VERIFY_PLUTIL / VERIFY_SCUTIL / VERIFY_LAUNCHCTL / VERIFY_OSASCRIPT
#   VERIFY_PYTHON                        interpreter for JSON/config probes
#
# Unset path overrides fall back to locations/config.yaml (or config.yaml) via
# the same path resolution rules as config.py.

set -u -o pipefail
# Keep every Python probe (and preflight's) bytecode-cache-free: the checker is
# strictly read-only, and macOS's system Python otherwise writes bytecode into
# $HOME/Library/Caches/com.apple.python on first import of stdlib modules.
export PYTHONDONTWRITEBYTECODE=1

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

LABEL="${VERIFY_LABEL:-com.alex.transcriber}"
PLIST_PATH="${VERIFY_PLIST:-${VERIFY_DAEMON_PLIST:-$HOME/Library/LaunchAgents/$LABEL.plist}}"
PREFLIGHT_BIN="${VERIFY_PREFLIGHT:-$REPO_DIR/preflight.sh}"

PLUTIL_BIN="${VERIFY_PLUTIL:-plutil}"
SCUTIL_BIN="${VERIFY_SCUTIL:-${PREFLIGHT_SCUTIL:-scutil}}"
LAUNCHCTL_BIN="${VERIFY_LAUNCHCTL:-${PREFLIGHT_LAUNCHCTL:-launchctl}}"
OSASCRIPT_BIN="${VERIFY_OSASCRIPT:-osascript}"
PYTHON_BIN="${VERIFY_PYTHON:-python3}"

HEARTBEAT_MAX_AGE_S="${VERIFY_HEARTBEAT_MAX_AGE_S:-${VERIFY_HEARTBEAT_MAX_AGE:-300}}"
HEARTBEAT_SCHEMA="${VERIFY_HEARTBEAT_SCHEMA:-2}"
BACKLOG_MAX_AGE_H="${VERIFY_BACKLOG_MAX_AGE_H:-${VERIFY_PENDING_MAX_AGE_H:-120}}"

expand_path() {
    case "$1" in
        "~") printf '%s\n' "$HOME" ;;
        "~/"*) printf '%s\n' "$HOME/${1#\~/}" ;;
        *) printf '%s\n' "$1" ;;
    esac
}

PLIST_PATH="$(expand_path "$PLIST_PATH")"

fail() {
    local code="$1" message="$2" remediation="$3"
    printf 'FAIL [%s] %s\n' "$code" "$message"
    printf 'REMEDIATION: %s\n' "$remediation"
    exit "$code"
}

# ── Config defaults (only read when a path override is unset) ──────────────
CONFIG_HEARTBEAT=""
CONFIG_STATE=""
CONFIG_RECORDINGS=""
CONFIG_ROOTS=""
CONFIG_ERROR=""

need_config=0
if [ -z "${VERIFY_HEARTBEAT:-}" ] && [ -z "${VERIFY_HEARTBEAT_FILE:-}" ]; then need_config=1; fi
if [ -z "${VERIFY_STATE:-}" ] && [ -z "${VERIFY_STATE_FILE:-}" ]; then need_config=1; fi
if [ -z "${VERIFY_RECORDINGS_DIR:-}" ]; then need_config=1; fi
if [ -z "${VERIFY_OUTPUT_ROOTS+x}" ]; then need_config=1; fi

load_config() {
    local py="$PYTHON_BIN"
    if [ -z "${VERIFY_PYTHON:-}" ] && [ -x "$REPO_DIR/venv/bin/python3" ]; then
        py="$REPO_DIR/venv/bin/python3"
    fi
    "$py" -B - "$REPO_DIR" "$HOME" <<'PY'
import os
import sys
from pathlib import Path

repo = Path(sys.argv[1])
cfg_env = os.environ.get("SWOWF_CONFIG_PATH")
if cfg_env:
    cfg_path = Path(cfg_env).expanduser()
elif (repo / "locations" / "config.yaml").exists():
    cfg_path = repo / "locations" / "config.yaml"
elif (repo / "config.yaml").exists():
    cfg_path = repo / "config.yaml"
else:
    cfg_path = None

if cfg_path is None or not cfg_path.exists():
    print("ERR\tconfig file not found")
    raise SystemExit(3)

try:
    import yaml
except ImportError as error:
    print(f"ERR\tPyYAML unavailable: {error}")
    raise SystemExit(3)

try:
    data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
except Exception as error:  # noqa: BLE001 - report any parse failure
    print(f"ERR\tcannot parse {cfg_path}: {error}")
    raise SystemExit(3)

if not isinstance(data, dict):
    print("ERR\tconfig root is not a mapping")
    raise SystemExit(3)

base_env = os.environ.get("SWOWF_OBSIDIAN_BASE")
if base_env:
    base = Path(base_env).expanduser()
else:
    base = None
    for parent in repo.resolve().parents:
        if parent.name == "Obsidian":
            base = parent.parent
            break
    if base is None:
        base = repo


def resolve(value: object) -> str:
    raw = Path(str(value)).expanduser()
    if raw.is_absolute():
        return str(raw)
    return str(base / raw)


def clean(value: object) -> str:
    return str(value).replace("\t", " ").replace("\n", " ")


heartbeat = data.get("heartbeat_file", "~/.superwhisper_transcriber_heartbeat.json")
state = data.get("state_file", "~/.superwhisper_transcriber_state.json")
recordings = data.get("superwhisper_recordings_dir", "~/Documents/superwhisper/recordings")
folders = data.get("folders") or {}
if not isinstance(folders, dict):
    print("ERR\tfolders is not a mapping")
    raise SystemExit(3)
print("HEARTBEAT\t" + clean(resolve(heartbeat)))
print("STATE\t" + clean(resolve(state)))
print("RECORDINGS\t" + clean(resolve(recordings)))
for _name, folder in folders.items():
    print("ROOT\t" + clean(resolve(folder)))
PY
}

if [ "$need_config" = "1" ]; then
    cfg_out="$(load_config)"
    cfg_rc=$?
    if [ "$cfg_rc" -ne 0 ]; then
        CONFIG_ERROR="$(printf '%s\n' "$cfg_out" | sed -n 's/^ERR\t//p' | head -n 1)"
        [ -n "$CONFIG_ERROR" ] || CONFIG_ERROR="config could not be read"
    else
        while IFS=$'\t' read -r cfg_key cfg_value; do
            case "$cfg_key" in
                HEARTBEAT) CONFIG_HEARTBEAT="$cfg_value" ;;
                STATE) CONFIG_STATE="$cfg_value" ;;
                RECORDINGS) CONFIG_RECORDINGS="$cfg_value" ;;
                ROOT) CONFIG_ROOTS="$(printf '%s\n%s' "$CONFIG_ROOTS" "$cfg_value")" ;;
            esac
        done <<< "$cfg_out"
    fi
fi

HEARTBEAT_PATH="${VERIFY_HEARTBEAT:-${VERIFY_HEARTBEAT_FILE:-${CONFIG_HEARTBEAT:-$HOME/.superwhisper_transcriber_heartbeat.json}}}"
STATE_PATH="${VERIFY_STATE:-${VERIFY_STATE_FILE:-${CONFIG_STATE:-$HOME/.superwhisper_transcriber_state.json}}}"
RECORDINGS_DIR="${VERIFY_RECORDINGS_DIR:-${CONFIG_RECORDINGS:-$HOME/Documents/superwhisper/recordings}}"
HEARTBEAT_PATH="$(expand_path "$HEARTBEAT_PATH")"
STATE_PATH="$(expand_path "$STATE_PATH")"
RECORDINGS_DIR="$(expand_path "$RECORDINGS_DIR")"

if [ -n "${VERIFY_OUTPUT_ROOTS+x}" ]; then
    OUTPUT_ROOTS="$(printf '%s' "$VERIFY_OUTPUT_ROOTS" | tr ':' '\n')"
else
    OUTPUT_ROOTS="$CONFIG_ROOTS"
fi

# ── 10: installed daemon plist lint ────────────────────────────────────────
check_plist() {
    local out rc
    if [ ! -f "$PLIST_PATH" ]; then
        fail 10 "daemon plist missing: $PLIST_PATH" \
            "Install the daemon plist from docs/launchd/com.alex.transcriber.plist.template to $PLIST_PATH, then run plutil -lint $PLIST_PATH."
    fi
    out="$("$PLUTIL_BIN" -lint "$PLIST_PATH" 2>&1)"
    rc=$?
    if [ "$rc" -ne 0 ]; then
        if [ -n "$out" ]; then printf '%s\n' "$out"; fi
        fail 10 "plutil -lint failed for $PLIST_PATH" \
            "Reinstall the daemon plist from docs/launchd/com.alex.transcriber.plist.template, then run plutil -lint $PLIST_PATH."
    fi
}

# ── 11: availability contract (STB-02 / PF-17 reuse) ───────────────────────
check_availability() {
    local out rc
    out="$(PREFLIGHT_SCUTIL="${PREFLIGHT_SCUTIL:-$SCUTIL_BIN}" \
        PREFLIGHT_LAUNCHCTL="${PREFLIGHT_LAUNCHCTL:-$LAUNCHCTL_BIN}" \
        PREFLIGHT_LABEL="$LABEL" \
        /bin/bash "$PREFLIGHT_BIN" availability 2>&1)"
    rc=$?
    if [ "$rc" -eq 0 ]; then
        return 0
    fi
    # Preserve the preflight's own remediation text for the 20/21 cases.
    if [ -n "$out" ]; then
        printf '%s\n' "$out"
    fi
    case "$rc" in
        20) fail 11 "availability contract unmet: no console user (preflight exit 20)" \
                "Log in at the Mac's console (not over SSH), then load the LaunchAgent: launchctl bootstrap gui/<uid> ~/Library/LaunchAgents/$LABEL.plist; re-run ./preflight.sh availability." ;;
        21) fail 11 "availability contract unmet: $LABEL is not loaded (preflight exit 21)" \
                "Bootstrap the job: launchctl bootstrap gui/<uid> ~/Library/LaunchAgents/$LABEL.plist, then re-run ./scripts/verify_service.sh." ;;
        *) fail 11 "availability contract check failed (preflight exit $rc)" \
                "Resolve the availability failure reported above (no console user or job not loaded), then re-run ./preflight.sh availability." ;;
    esac
}

console_uid() {
    "$SCUTIL_BIN" <<< "show State:/Users/ConsoleUser" 2>/dev/null | "$PYTHON_BIN" -B -c '
import re
import sys
text = sys.stdin.read()
name = re.search(r"^\s*Name\s*:\s*(\S+)\s*$", text, re.MULTILINE)
uid = re.search(r"^\s*UID\s*:\s*(\d+)\s*$", text, re.MULTILINE)
if name is None or uid is None:
    sys.exit(1)
if name.group(1) in {"loginwindow", "_mbsetupuser", "root", "_windowserver"}:
    sys.exit(1)
value = int(uid.group(1))
if value <= 0:
    sys.exit(1)
print(value)
'
}

# ── 12: loaded job has a live PID ──────────────────────────────────────────
UID_VALUE=""
DAEMON_PID=""
check_daemon_pid() {
    local uid print_out pid
    uid="$(console_uid)"
    if [ -z "$uid" ]; then
        fail 11 "availability contract unmet: cannot determine console user uid" \
            "Log in at the Mac's console (not over SSH) and re-run ./preflight.sh availability."
    fi
    UID_VALUE="$uid"
    print_out="$("$LAUNCHCTL_BIN" print "gui/$uid/$LABEL" 2>&1)"
    if [ $? -ne 0 ]; then
        fail 12 "$LABEL is loaded but launchctl print gui/$uid/$LABEL failed" \
            "Restart the daemon: launchctl kickstart -k gui/$uid/$LABEL, then re-run ./scripts/verify_service.sh."
    fi
    pid="$(printf '%s\n' "$print_out" | sed -n 's/^[[:space:]]*pid = \([0-9][0-9]*\).*/\1/p' | head -n 1)"
    if [ -z "$pid" ] || [ "$pid" -le 0 ]; then
        fail 12 "$LABEL is loaded but not running (no live pid in gui/$uid/$LABEL)" \
            "Restart the daemon: launchctl kickstart -k gui/$uid/$LABEL, then re-run ./scripts/verify_service.sh."
    fi
    if ! kill -0 "$pid" 2>/dev/null; then
        fail 12 "$LABEL loaded with dead pid $pid in gui/$uid/$LABEL" \
            "Restart the daemon: launchctl kickstart -k gui/$uid/$LABEL, then re-run ./scripts/verify_service.sh."
    fi
    DAEMON_PID="$pid"
}

# ── 13: heartbeat (missing/unreadable/stale/unknown-schema/fatal) ──────────
HB_AGE=""
HB_PENDING_COUNT=""
HB_OLDEST_AGE_H=""
HB_PHASE=""
check_heartbeat() {
    local hb_out hb_rc status reason detail
    hb_out="$("$PYTHON_BIN" -B - "$HEARTBEAT_PATH" "$HEARTBEAT_MAX_AGE_S" "$HEARTBEAT_SCHEMA" <<'PY'
import json
import os
import sys
import time

path = sys.argv[1]
max_age_s = float(sys.argv[2])
expected_schema = int(sys.argv[3])


def emit_err(reason: str, detail: object) -> None:
    clean = str(detail).replace("\t", " ").replace("\n", " ") or "-"
    print(f"ERR\t{reason}\t{clean}")
    raise SystemExit(1)


try:
    st = os.stat(path)
except FileNotFoundError:
    emit_err("missing", path)
except OSError as error:
    emit_err("unreadable", error)

if not os.path.isfile(path):
    emit_err("unreadable", "not a regular file")

try:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
except (OSError, ValueError) as error:
    emit_err("unreadable", error)

if not isinstance(payload, dict):
    emit_err("unreadable", "heartbeat payload is not a JSON object")

age = max(0.0, time.time() - st.st_mtime)
if age > max_age_s:
    emit_err("stale", f"{age:.1f}s old (limit {max_age_s:g}s)")

schema = payload.get("schema")
if schema != expected_schema:
    emit_err("unknown-schema", f"schema={schema!r} (expected {expected_schema})")

phase = payload.get("phase")
if phase == "fatal":
    emit_err("fatal", payload.get("fatal_reason") or "fatal phase without reason")

pending = payload.get("pending_count")
oldest = payload.get("oldest_pending_age_h")
pending_s = str(pending) if isinstance(pending, int) and not isinstance(pending, bool) else "null"
oldest_s = (
    f"{float(oldest):g}"
    if isinstance(oldest, (int, float)) and not isinstance(oldest, bool)
    else "null"
)
phase_s = str(phase or "unknown").replace("\t", " ").replace("\n", " ")
print(f"OK\t{age:.1f}\t{pending_s}\t{oldest_s}\t{phase_s}")
PY
)"
    hb_rc=$?
    if [ "$hb_rc" -ne 0 ]; then
        IFS=$'\t' read -r status reason detail <<< "$hb_out"
        if [ -z "${reason:-}" ]; then reason="unreadable"; fi
        if [ -z "${detail:-}" ]; then detail="-"; fi
        case "$reason" in
            missing) detail_text="heartbeat file missing: $HEARTBEAT_PATH" ;;
            unreadable) detail_text="heartbeat file unreadable: $HEARTBEAT_PATH ($detail)" ;;
            stale) detail_text="heartbeat stale: $HEARTBEAT_PATH ($detail)" ;;
            unknown-schema) detail_text="heartbeat has unknown schema: $HEARTBEAT_PATH ($detail)" ;;
            fatal) detail_text="heartbeat reports fatal phase: $detail" ;;
            *) detail_text="heartbeat check failed: $HEARTBEAT_PATH ($reason: $detail)" ;;
        esac
        fail 13 "$detail_text" \
            "Check the daemon log and restart it: launchctl kickstart -k gui/${UID_VALUE:-<uid>}/$LABEL; if the heartbeat is fatal, fix the named error first."
    fi
    IFS=$'\t' read -r status HB_AGE HB_PENDING_COUNT HB_OLDEST_AGE_H HB_PHASE <<< "$hb_out"
}

# ── 14: state file parses and processed is an object ───────────────────────
check_state() {
    local state_out state_rc status reason detail
    state_out="$("$PYTHON_BIN" -B - "$STATE_PATH" <<'PY'
import json
import os
import sys

path = sys.argv[1]


def emit_err(reason: str, detail: object) -> None:
    clean = str(detail).replace("\t", " ").replace("\n", " ") or "-"
    print(f"ERR\t{reason}\t{clean}")
    raise SystemExit(1)


try:
    st = os.stat(path)
except FileNotFoundError:
    emit_err("missing", path)
except OSError as error:
    emit_err("unreadable", error)

if not os.path.isfile(path):
    emit_err("unreadable", "not a regular file")

try:
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
except (OSError, ValueError) as error:
    emit_err("corrupt", error)

if not isinstance(state, dict):
    emit_err("corrupt", "state root is not a JSON object")

processed = state.get("processed")
if not isinstance(processed, dict):
    emit_err("non-object-processed", f"processed is {type(processed).__name__}")

print("OK")
PY
)"
    state_rc=$?
    if [ "$state_rc" -ne 0 ]; then
        IFS=$'\t' read -r status reason detail <<< "$state_out"
        if [ -z "${reason:-}" ]; then reason="corrupt"; fi
        if [ -z "${detail:-}" ]; then detail="-"; fi
        case "$reason" in
            missing) message="state file missing: $STATE_PATH" ;;
            unreadable) message="state file unreadable: $STATE_PATH ($detail)" ;;
            corrupt) message="state file corrupt: $STATE_PATH ($detail)" ;;
            non-object-processed) message="state file has non-object processed field: $STATE_PATH ($detail)" ;;
            *) message="state file check failed: $STATE_PATH ($reason: $detail)" ;;
        esac
        fail 14 "$message" \
            "Restore the state file from a known-good backup or remove the corrupt file and let the daemon rebuild it; check disk space first."
    fi
}

# ── 19: pending backlog horizon ────────────────────────────────────────────
check_backlog() {
    if [ "$HB_OLDEST_AGE_H" = "null" ] || [ -z "$HB_OLDEST_AGE_H" ]; then
        return 0
    fi
    if "$PYTHON_BIN" -B -c 'import sys; raise SystemExit(0 if float(sys.argv[1]) > float(sys.argv[2]) else 1)' \
        "$HB_OLDEST_AGE_H" "$BACKLOG_MAX_AGE_H"; then
        fail 19 "oldest pending recording is ${HB_OLDEST_AGE_H}h old (limit ${BACKLOG_MAX_AGE_H}h, pending ${HB_PENDING_COUNT:-?})" \
            "Drain the pending backlog: check the daemon log and run ./run_transcriber.sh catchup if needed; oldest pending is ${HB_OLDEST_AGE_H}h old (limit ${BACKLOG_MAX_AGE_H}h)."
    fi
}

# ── 15: Superwhisper is running ────────────────────────────────────────────
check_superwhisper() {
    local out rc state
    out="$("$OSASCRIPT_BIN" -e 'application "Superwhisper" is running' 2>/dev/null)"
    rc=$?
    state="$(printf '%s' "$out" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
    if [ "$rc" -ne 0 ] || [ "$state" != "true" ]; then
        fail 15 "Superwhisper is not running (osascript rc=$rc, output='$out')" \
            "Launch Superwhisper: open -a Superwhisper, confirm it is running, then re-run ./scripts/verify_service.sh."
    fi
}

# ── 16: recordings directory exists and is readable ────────────────────────
check_recordings() {
    if [ ! -d "$RECORDINGS_DIR" ] || [ ! -r "$RECORDINGS_DIR" ] || [ ! -x "$RECORDINGS_DIR" ] \
        || ! ls "$RECORDINGS_DIR" >/dev/null 2>&1; then
        fail 16 "recordings directory missing or unreadable: $RECORDINGS_DIR" \
            "Ensure $RECORDINGS_DIR exists and is readable: start Superwhisper once, check iCloud sync, and grant Full Disk Access to the terminal."
    fi
}

# ── 17: every output root is writable (via nearest existing ancestor) ──────
check_output_roots() {
    local roots root nearest parent
    if [ -z "$OUTPUT_ROOTS" ]; then
        if [ -n "$CONFIG_ERROR" ]; then
            fail 17 "no output roots configured ($CONFIG_ERROR)" \
                "Fix locations/config.yaml (folders:) or set VERIFY_OUTPUT_ROOTS to the writable output roots."
        fi
        fail 17 "no output roots configured" \
            "Add folders: entries to locations/config.yaml or set VERIFY_OUTPUT_ROOTS to the writable output roots."
    fi
    roots="$OUTPUT_ROOTS"
    while IFS= read -r root; do
        [ -n "$root" ] || continue
        root="$(expand_path "$root")"
        nearest="$root"
        while [ ! -e "$nearest" ] && [ "$nearest" != "/" ] && [ -n "$nearest" ]; do
            parent="$(dirname "$nearest")"
            if [ "$parent" = "$nearest" ]; then break; fi
            nearest="$parent"
        done
        if [ ! -d "$nearest" ] || [ ! -w "$nearest" ] || [ ! -x "$nearest" ]; then
            fail 17 "output root not writable: $root (nearest existing ancestor: $nearest)" \
                "Make $root writable (create it or chmod/chown $nearest), then re-run ./scripts/verify_service.sh."
        fi
    done <<< "$roots"
}

# ── 18: disk floor (STB-02 / PF-18 reuse) ──────────────────────────────────
check_disk() {
    local out rc
    out="$(/bin/bash "$PREFLIGHT_BIN" disk-space 2>&1)"
    rc=$?
    if [ "$rc" -eq 0 ]; then
        return 0
    fi
    if [ -n "$out" ]; then
        printf '%s\n' "$out"
    fi
    if [ "$rc" -eq 30 ]; then
        fail 18 "free disk space is below the preflight floor (preflight exit 30)" \
            "Free space with ./run_transcriber.sh cleanup-recordings --apply; see docs/runbooks/enospc.md"
    fi
    fail 18 "disk-space preflight failed (preflight exit $rc)" \
        "Free space with ./run_transcriber.sh cleanup-recordings --apply; see docs/runbooks/enospc.md"
}

main() {
    check_plist
    check_availability
    check_daemon_pid
    check_heartbeat
    check_state
    check_backlog
    check_superwhisper
    check_recordings
    check_output_roots
    check_disk

    local pending_display oldest_display
    pending_display="${HB_PENDING_COUNT:-null}"
    oldest_display="${HB_OLDEST_AGE_H:-null}"
    [ "$oldest_display" = "null" ] && oldest_display="none"
    printf 'OK: transcriber healthy (pid=%s, heartbeat_age=%ss, pending=%s, oldest_pending_age_h=%s, disk=OK)\n' \
        "$DAEMON_PID" "$HB_AGE" "$pending_display" "$oldest_display"
}

main "$@"

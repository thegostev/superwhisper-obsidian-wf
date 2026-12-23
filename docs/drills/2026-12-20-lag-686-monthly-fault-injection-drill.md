# LAG-686 monthly fault-injection drill - 2026-12-20

**Result: PASS** - self-heal in **159 s** (budget 900 s / 15 min). No manual help used.

Issue: LAG-686 "Recurring fault-injection drill (monthly): bootout, require self-heal ≤15 min"

## Drill performed

1. Pre-flight (all confirmed before injection):
   - Daemon `com.alex.transcriber` running (pid 90884, heartbeat `started_at` 06:51:43Z), phase `scanning`.
   - Idle: heartbeat `in_flight=null`, `pending_count=0` (last outcome `success`) - bootout could not interrupt a transcription.
   - Watchdog `com.alex.transcriber.watchdog` loaded, `StartInterval=300`, runs `health_check.py --heal --plist ~/Library/LaunchAgents/com.alex.transcriber.plist`.
   - No pause sentinel (`~/.superwhisper_transcriber_watchdog.pause` absent) and no rebuild marker - healing deliberately NOT paused (opposite of planned maintenance).
   - Watchdog state clean: `consecutive_failures=0`, `escalated=false`, last notify >1 h earlier (outside ES-3 cooldown).
   - `plutil -lint` OK on both plists (manual `maintenance-end`/bootstrap recovery path available if heal failed; it was not needed).
2. Injection at **2026-12-20T16:12:53Z** (17:12:53 CET):
   `launchctl bootout gui/501/com.alex.transcriber` (exit 0; service then absent: "Could not find service ... in domain for user gui: 501").

## Observed timeline (UTC)

| Elapsed | Time | Event |
|---|---|---|
| 0 s | 16:12:53Z | `bootout` injected; daemon absent from launchd |
| +159 s | 16:15:32Z | Watchdog tick: `verdict: unhealthy (service_not_loaded)`, action `bootstrap`; ALARM marker raised (`service_not_loaded`); notification dispatched (decision `notify=True`, `last_notify_at` set, `escalated=true`) |
| +159 s | 16:15:32Z | Daemon re-bootstrapped (`launchctl bootstrap gui/501 <plist>`), new pid 97574, fresh heartbeat `started_at=2026-12-20T16:15:32Z`, cycle 0 |
| +167 s | 16:15:39Z | External poll first observed healed state (20 s poll granularity) |
| +65 s after heal | 16:16:32Z | Heartbeat advancing (cycle 3, phase `scanning`, `in_flight=null`, `pending_count=0`); state intact (423 complete / 27 failed_permanent, unchanged) |
| +460 s | 16:20:33Z | Next watchdog tick: `verdict: healthy`, action `notify_recovery`, ALARM marker cleared, `consecutive_failures=0`, `escalated=false` (cycle 11, heartbeat age 1 s) |

Heal time (bootout → bootstrap tick / fresh heartbeat): **159 s ≤ 900 s**.

## Evidence

- `~/Library/Logs/superwhisper-transcriber/watchdog.log`: `watchdog: bootstrap`, `verdict: unhealthy (service_not_loaded)`, `launchctl: service not loaded`, `watchdog: ALARM marker raised (service_not_loaded)`.
- `~/.superwhisper_transcriber_watchdog.json` at bootstrap tick: `last_action=bootstrap`, `consecutive_failures=1`, `escalated=true`, `last_notify_at=last_kickstart_at=1797783332.252` (= 16:15:32.252Z).
- `~/.superwhisper_transcriber_ALARM`: `{"reason": "service_not_loaded", "created_at": 1797783332.252, ...}`.
- `~/Library/Logs/superwhisper-transcriber/transcriber.log`: clean startup banner for the new pid (preflight → daemon, loaded state 423/27, scan loop started).
- Recovery tick 16:20:33Z in watchdog.log: `watchdog: notify_recovery`, `verdict: healthy`, `watchdog: ALARM marker cleared — health restored`.

Caveat on notification proof: the watchdog sets the notify state in its decision and calls `osascript display notification` (`health_check.py: notify()`), but the `osascript` return code is not logged. "Notify dispatched" is therefore proven by the decision/state/ALARM trail; banner visibility on screen is not independently logged.

## Follow-up

- PASS - no gap bug filed.
- Next monthly drill due: **2027-01-20**. Repeat exactly as above (idle check → bootout with no pause sentinel → require notify + bootstrap ≤15 min → log here). Fail → file the gap as a Linear bug.

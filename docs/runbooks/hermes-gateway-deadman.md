# Optional Hermes gateway startup deadman (LAG-677)

The transcriber owns the one-shot observer in `hermes_gateway_deadmans_switch.py`. It can be called from a gateway launcher without importing or modifying Hermes. The existing supervisor and watchdog remain unchanged. The watchdog is periodic, so its loaded launchd row (including a dash PID between ticks) counts as present, not proof of a successful tick.

## Verify before deployment

Run as the same logged-in user as the transcriber, using an absolute path to this checkout:

```sh
/usr/bin/python3 /absolute/path/to/superwhisper-obsidian-wf/hermes_gateway_deadmans_switch.py --dry-run
```

Healthy means a fresh heartbeat explicitly written by the daemon and a loaded watchdog. Missing/invalid writer values fail closed. For compatibility with machines without the stack, an absent heartbeat and an active maintenance pause skip the check. Therefore this check cannot detect a stack that has never written a heartbeat; the independent availability supervisor covers the boot/login gap.

## Integrate on the maintenance Mac (opt-in)

In the existing local launcher for each Hermes gateway instance (before the existing exec), add the following command, preserving the original executable, arguments, working directory and environment:

```sh
/usr/bin/python3 /absolute/path/to/superwhisper-obsidian-wf/hermes_gateway_deadmans_switch.py || true
```

If both gateway plists share a launcher, add the call only once there. Do not edit the upstream Hermes source or install a second persistent service. It sends at most one notification per invocation; the subprocess probes have timeouts. Disable with `HERMES_GATEWAY_DEADMAN=0`. The original env overrides remain supported.

Check the dry-run first; then restart each instance separately and confirm healthy startup stays silent, and use an isolated synthetic heartbeat + missing watchdog on a test account to verify an alert. Do not disturb live transcriber jobs merely to test notifications. This repository change does not install or activate the launcher integration. The live two-instance acceptance remains a deployment task.


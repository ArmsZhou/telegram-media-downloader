# Botnick supervisor

`tools/botnickctl.py` supervises `tgdl-server` and `linkbot` without changing launchd or the existing runtime data. Commands use `BOTNICK_DATA_DIR` (default `~/Library/Application Support/BotnickTGDL`). Child commands can be injected with `BOTNICK_TGDL_CMD` and `BOTNICK_LINKBOT_CMD`.

## Lifecycle

`start` takes an exclusive `supervisor.lock` and rejects duplicate or concurrent starts. Detached start waits until the supervisor PID is written and alive, and reports the supervisor log when startup fails. `start --foreground` handles SIGTERM, SIGINT, and SIGHUP, terminates both children, records `expected: true`, `last_exit`, and `stopped_at`, then removes PID files. `stop` waits for graceful shutdown and escalates to SIGKILL. If the supervisor itself was killed, stop reads child PID files and state, terminates remaining children, and removes those files.

Children restart after crashes with `BOTNICK_BACKOFF` values (default `1,2,5,10,20,40,60` seconds). Set `BOTNICK_STOP_TIMEOUT` for tests. Spawn failures such as `FileNotFoundError` and `PermissionError` are captured in `state.json` as `last_failure`, logged, and retried. After running for at least the stable threshold, a child crash resets consecutive failures and schedules the first backoff interval.

## Files and logs

Supervisor files are `supervisor.pid`, `supervisor.lock`, `state.json`, `tgdl-server.pid`, and `linkbot.pid` under the selected data root. Logs are only `logs/supervisor.log`, `logs/tgdl-server.log`, and `logs/linkbot.log`. All three rotate once to `.1` at 5 MiB by default. Set `BOTNICK_LOG_LIMIT` to inject a smaller limit. Child output is copied by dedicated threads, with rotation performed while writing.

`health` probes `BOTNICK_TGDL_HEALTH_URL`, defaulting to `http://127.0.0.1:37591/health` (the port in the existing tgdl launch configuration), and requires the linkbot process to be alive. HTTP 2xx and a live linkbot return exit code 0.

The supervisor coexists with existing `Start.command`, `Stop.command`, `control`, `server.pid`, binaries, backups, `data/`, and `logs/botnick.jsonl`; it does not read or rewrite their contents.

## Migration and rollback

`migrate --dry-run` never invokes `launchctl`. `BOTNICK_LAUNCHD_DIR` can point to a staging directory. The command prints the actual paths for `com.arms.botnick.tgdl-server.plist` and `com.arms.botnick.linkbot.plist`, bootout commands, and reports missing files. Inspect both files and hashes before and after. During migration, run the printed bootout commands, start the supervisor, then verify `status --json`, `health`, and `logs`. Confirm both launchd jobs have been booted out. Roll back with `stop` followed by `launchctl bootstrap gui/$(id -u) <existing plist>` for each job. Plists are never modified by this tool.

## Troubleshooting

Use `status --json` for PIDs, restart counts, return codes, signals, expected-stop markers, and spawn failures. A supervisor SIGKILL can leave a short window before the fallback stop kills children. Port conflicts and processes spawned by children outside their direct session remain operator concerns.

Shutdown state records the actual child return code and terminating signal after the process exits, while retaining `expected: true` and `stopped_at`. A child that runs for at least `BOTNICK_STABLE_SECONDS` (default 60 seconds) resets its consecutive failure count and uses the first backoff interval on a later crash. The stop fallback updates `state.json` for every child after killing orphaned processes. Health requires a live supervisor in addition to a responsive tgdl endpoint and linkbot process.

The test suite covers foreground cleanup and exit status, crash and restart diagnostics, health failures, log rotation, migration dry-run immutability, and concurrent lifecycle operations. Migration verification should record plist hashes before and after, confirm both launchd jobs were booted out, run `status --json`, `health`, and `logs`, and roll back with `stop` followed by `launchctl bootstrap` using the unchanged plist files.

Health prints separate `supervisor`, `tgdl-server`, and `linkbot` results and returns success only when all three checks pass. Detached start uses a parent-held `start.lock` through readiness, while the foreground supervisor retains `supervisor.lock`, so near-concurrent starts have one winner. State exposes `consecutive_failures` and `backoff_seconds` after crashes, with stable-runtime reset controlled by `BOTNICK_STABLE_SECONDS`.

Tests include SIGKILL restart status, stable backoff reset, missing linkbot health, supervisor-kill stop fallback, concurrent start locking, all-log rotation with source-directory snapshots, migration dry-run hash and fake-launchctl isolation, HTTP-200 supervisor isolation, and graceful-stop exit records. Migration verification compares plist hashes, confirms no fake `launchctl` invocation, checks both bootout commands and service status, then rolls back with `stop` and `launchctl bootstrap` using unchanged plist files.

## launchd resident service

A user LaunchAgent `com.arms.botnick.supervisor` runs `tools/botnickctl.py start --foreground` with `RunAtLoad`, `KeepAlive`, `WorkingDirectory` set to the worktree, and launchd stdout/stderr paths under `~/Library/Application Support/BotnickTGDL/logs/launchd.{stdout,stderr}.log`. The plist stores only non-secret environment (`PATH`, `HOME`, `BOTNICK_DATA_DIR`, locale, Python UTF-8 settings); the link bot still sources `tools/.linkbot.env` from `botnickctl.py`, so no token, password, apiHash, session, or chat ID belongs in the plist. The repository copy is `tools/launchd/com.arms.botnick.supervisor.plist`.

Load, inspect, restart, and stop with launchd (not `botnickctl.py stop`, which would be relaunched by `KeepAlive`):

```sh
PLIST="$HOME/Library/LaunchAgents/com.arms.botnick.supervisor.plist"
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl print "gui/$(id -u)/com.arms.botnick.supervisor"
launchctl kickstart -k "gui/$(id -u)/com.arms.botnick.supervisor"
launchctl bootout "gui/$(id -u)/com.arms.botnick.supervisor"
python3 tools/botnickctl.py health
python3 tools/botnickctl.py status --json
```

If the supervisor is killed abnormally, launchd starts it again after `ThrottleInterval`. On startup the supervisor terminates any still-running children recorded in `state.json`/PID files whose command matches `tgdl-server` or `link_bot.py` before spawning fresh children, avoiding duplicate pollers and port conflicts after a supervisor SIGKILL. `launchctl bootout` sends SIGTERM so the supervisor stops both children gracefully.

# Botnick supervisor

`tools/botnickctl.py` is the single local control entry point. It supervises two independent children, `tgdl-server` and `linkbot`, so either child can restart without merging their processes. The supervisor does not use launchd APIs and does not alter existing plist files.

## Commands

```sh
python3 tools/botnickctl.py start              # detached supervisor
python3 tools/botnickctl.py start --foreground # run in this terminal
python3 tools/botnickctl.py status [--json]
python3 tools/botnickctl.py health
python3 tools/botnickctl.py logs
python3 tools/botnickctl.py stop
python3 tools/botnickctl.py restart
python3 tools/botnickctl.py migrate --dry-run
```

`BOTNICK_DATA_DIR` selects the runtime root. Defaults to `~/Library/Application Support/BotnickTGDL`. `BOTNICK_TGDL_CMD` and `BOTNICK_LINKBOT_CMD` override child command lines for upgrades and tests. `BOTNICK_TGDL_HEALTH_URL` overrides the short-timeout HTTP health URL. The default URL is `http://127.0.0.1:37591/health`. Child environment keeps `TGDL_DATA_DIR` under the runtime root and uses `BOTNICK_TGDL_PORT` when supplied.

Runtime files are `supervisor.pid`, `tgdl-server.pid`, `linkbot.pid`, and `state.json`. Logs are exclusively under `<data-root>/logs/` as `supervisor.log`, `tgdl-server.log`, and `linkbot.log`. Files are capped by rotating once at 5 MiB to `.1`. State records child PIDs, start times, uptime, restart count, recent exits, return code or signal, runtime, and expected-stop marker.

Foreground mode handles Ctrl-C, SIGTERM, and SIGHUP, sends SIGTERM to each child, then SIGKILL after ten seconds. Detached mode can be stopped or restarted through the same CLI. A duplicate start exits with an already-running message.

## Migration and rollback

First inspect the printed commands with `migrate --dry-run`. During a maintenance window, stop the two existing jobs with `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.arms.botnick.tgdl-server.plist` and the corresponding `com.arms.botnick.linkbot.plist`, then run `tools/botnickctl.py start`. Keep both plist files unchanged for rollback. Roll back by stopping the supervisor and running `launchctl bootstrap gui/$(id -u) <plist>` for each file. These commands are intentionally only documented and printed, never executed by this tool.

## Troubleshooting

Use `status --json` and `state.json` for restart and exit details. Read `logs/supervisor.log` for lifecycle decisions, and the two child logs for service errors. A failed health check identifies the HTTP probe or missing linkbot process. Port conflicts and child subprocesses spawned outside the direct child process group remain operator responsibilities.

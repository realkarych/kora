---
title: "Troubleshooting"
description: "Quick reference mapping Kora setup, compilation, input, output, branch, and timeout errors to causes and fixes."
sidebar: { label: "Troubleshooting" }
---

Search by error code or symptom below. Every entry lists the cause and the concrete fix.

## Setup and startup

| Error or symptom | Cause | Fix |
| --- | --- | --- |
| `executable_symlink` | An explicit `--codex`, `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX` or `KORA_PERSONAL_PI` path points to a symlink | Pass the resolved file path, for example `kora up --codex "$(realpath /opt/homebrew/bin/codex)"`. For Claude Code on `PATH`, unset `KORA_PERSONAL_CLAUDE` and use `kora up --claude` for automatic resolution. |
| `binary_mismatch` or `executable_missing` | Missing binary, wrapper script or SHA-256 mismatch against the pinned Apple silicon release | Install native Claude Code `2.1.302` separately, put `claude` on `PATH` and run `kora setup --claude`. For Codex `0.179.0` or Pi `1.10.0`, run `kora install-agent codex` or `kora install-agent pi` and follow the sign-in instructions. |
| `coding_configuration` | Invalid `KORA_REPOSITORIES` value or paths | Follow the [coding setup example](./coding.md) with an absolute Git project path and a full commit ID. Avoid symlinks in repository and worktree paths. |
| `codex_host` | Missing or unverified `codex-code-mode-host` next to the selected `codex` file | Rerun `kora install-agent codex` and select that installed `codex` file |
| `claude_mcp` | A registered project allows MCP and Kora cannot verify `~/.claude/mcp.json` | Use a regular file you own with no symlinks or additional hard links. Run `chmod 600 ~/.claude/mcp.json` and restart the service. If the project does not need MCP, remove the permission from [its registration](./coding.md). |
| `pi_mcp` | Pi could not verify the type or permissions of `~/.pi/agent/mcp.json` | Check that `~/.pi/agent/mcp.json` is a regular file you own and set mode `0600` |
| `unsupported_platform` | Personal `kora setup`, `kora up`, `kora api`, and `kora install-agent` support Apple silicon macOS (`Darwin arm64`) only | Run personal execution on an Apple silicon Mac, or use the CLI against a remote service or the offline compiler from [Install Kora](./install.md) on Intel macOS or Linux |
| Harness conflict | The state directory is running a different harness, or flags and environment variables select different clients | Choose one of Claude Code, Codex or Pi. Unset conflicting `KORA_PERSONAL_*` selectors. Run `kora down` before switching, or use a separate `--state-dir` and `--port`. |
| Unavailable personal profile or missing `KORA_URL` | The service stopped, the command needs a state directory, or permissions changed from `0700`/`0600` | Check the directory and set `KORA_STATE_DIR` for commands such as `events` and `cost` |
| `setup` or `demo --run` exits `78` and `doctor --personal` fails the service check with exit code `1` | Remote connection variables are still set or the namespace differs from `default` | Run the `unset` command below, then repeat `kora setup` and `kora doctor --personal` |
| `database_upgrade_required` | Installed Kora expects a newer `.kora-data/kora.db` schema | Stop all writers, back up the state directory per [Settings and state](./settings.md#back-up-and-upgrade-sqlite-state), and run the upgrade command in that guide |
| `kora doctor` fails on `.kora-data` | `kora doctor --state-root` checks local-runner directories with `runner.json` and `KORA_DATABASE_URL`, which personal directories omit | Run `kora doctor --personal` (with optional `--state-dir`, `--claude`, `--codex` or `--pi`) for personal installations and check `service.log` |
| Browser HTTP 403 after `kora open` over HTTPS | HTTPS sign-in links require `Sec-Fetch-User: ?1`, which some browser handoffs omit | Use the default loopback HTTP personal console, or switch to a browser that sends `Sec-Fetch-User: ?1` and run `kora open` again |

To reconnect to the default personal service with Codex, reset the connection settings in this shell.

```sh
unset KORA_URL KORA_TOKEN KORA_CA_BUNDLE KORA_MCP_TOKEN KORA_NAMESPACE
unset KORA_PERSONAL_CLAUDE KORA_PERSONAL_CODEX KORA_PERSONAL_PI
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora setup
kora doctor --personal
```

## Compilation and deployment

| Code | Cause | Fix |
| --- | --- | --- |
| `DSL003` | Unassigned `node.agent(...)`, missing input name, invalid path, or cycle | Assign the agent to a local variable and name each input, for example `inputs=[Input("data", PARAMS)]` |
| `DSL011` | Unknown keyword argument or `retry` set on fixed `feedback_report` | Match the keyword spelling from the hint, remove `retry` from `kora.standalone.feedback_report`, and place retries on the upstream agent |
| `DSL016` | Invalid import, more than 1,024 tokens, 64 KiB or 16 nesting levels, or a positional argument with `default=` in `Field(...)` | Group all Kora names in one `from kora.dsl import ...` statement. Use `BaseModel` for compact [schemas](./schemas.md) and trim unused fields. |
| `IR018` on `config.harness` | An agent uses a different harness from the running service | Set `harness=Harness.CLAUDE`, `harness=Harness.CODEX` or `harness=Harness.PI` on every agent to match the service and recompile |
| `IR028` | Disallowed personal option (`runtime.limits.budget_usd`, `tool_policy`, `sandbox`, `network_policy`, secrets) or invalid `feedback_report` `topic` | Remove unsupported personal fields. For `feedback_report` grouping, restrict `topic` to `billing` and `delivery` via `Literal`, `enum`, or `const`, or use a standalone agent. |

## Inputs and starts

| Code | Cause | Fix |
| --- | --- | --- |
| `API003` | Missing required parameter, unquoted or invalid JSON in `--param`, float precision loss on an integer, or canonical `params` over 65,536 bytes on agent runs (4 MiB general cap) | Inspect the schema with `kora launchable-graphs <graph>`, quote JSON strings inside shell quotes, and retry with corrected inputs |
| `API004` | Same `--idempotency-key` reused with different parameters or a different graph version | For a new run, omit the flag or choose a new key. To [recover the original run](./runs.md#retry-a-start-from-a-script), repeat the original request with its key |
| `API002` (`run_backlog_full`) | Namespace hit `max_pending_runs` | Check `kora runs --status running` and `kora runs --status pending`, wait for space, and retry |

For [the first graph](./first-graph.md), `kora launchable-graphs classify_support` shows the published input schema. To run the local file, pass `message` as a JSON string.

```sh
kora run graph.py --param 'message="My parcel is missing."'
```

## Output, schema, and branch errors

| Error or symptom | Cause | Fix |
| --- | --- | --- |
| Run succeeded with wrong label or `false` | `succeeded` proves valid JSON against `output_schema`, even when model judgment is wrong or `approved` is `false` | Check `kora inputs run_ID` and `kora trace run_ID --view prompt`, tighten the prompt in `graph.py`, and start a new run |
| `artifact_invalid` | Model output broke `output_schema`, `select(...)` hit a missing field, or `Coalesce` got zero or multiple active inputs | Run `kora trace run_ID` and match `attempt_id` to `standalone.personal_artifact_invalid` in `service.log` (`output_schema_*`, `missing_field`, `coalesce_requires_one_input`) |
| `unknown_message_id`, `duplicate_message_id`, `missing_message_id`, `invalid_topic`, `unknown_candidate_id`, `duplicate_candidate_id` | Built-in report check caught invented, omitted, or repeated IDs or a bad topic | Compare `kora inputs run_ID` with `kora artifacts run_ID` and `kora artifact art_ID`, or use **Compare with run inputs** in [Use the web console](./console.md) |
| `cel_bound_exceeded` | Projected branch input exceeded 256 values (including containers) or 4,096 UTF-8 bytes of compact JSON | Check `engine.branch.failed` in `service.log` (`values_limit_256` or `bytes_limit_4096`) and narrow the branch input with `select(...)` |
| `API002` reading result | Run is still `run_in_progress`, or finished as `run_failed` or `run_cancelled` without a result | Run `kora events run_ID`, `kora trace run_ID`, and `kora cost run_ID`, or wait with `kora result run_ID --wait` |
| `API001` or `API011` reading result | `API001` means wrong run ID, wrong namespace, missing payload, or past 30-day retention. `API011` after restoring files means `.kora-data/artifacts` or `artifacts/control.sqlite` changed filesystem or inode identity. | For `API001`, verify namespace and status with `kora runs`. For `API011`, stop the service, keep backups intact, and follow [SQLite recovery rules](https://github.com/realkarych/kora/blob/master/design/data.md#personal-sqlite-backups-and-upgrades) without editing manifests or recreating `control.sqlite`. |

```sh
kora inputs run_ID
kora trace run_ID --view prompt
kora artifacts run_ID
kora artifact art_ID
```

## Retries, timeouts, and restarts

| Error or symptom | Cause | Fix |
| --- | --- | --- |
| `CLT002` timeout or Ctrl-C | `kora run`, `trigger --wait`, and `result --wait` default to 120 seconds (`--timeout` allows `1` to `600`). Stopping the wait leaves the run active. | Resume with `kora result run_ID --wait --timeout 600`, inspect `kora events run_ID`, or cancel with `kora cancel run_ID --preview` |
| Step did not retry | The default is one attempt. `provider_limited` stops immediately. A wrong label that fits the schema never triggers `artifact_invalid`. | Add `Retry` to the `kora.dsl` import and set `retry=Retry(max_attempts=2)` on an [eligible step](./retries.md). Inspect `kora events run_ID` and wait before trying again after `provider_limited`. |
| `worker_shutdown` | Personal service stopped mid-step | Restart with `kora up`, check `kora cost run_ID` for recorded usage, and start a new run |
| HTTP 503 `API011` on deploy, start, or read | Graph preparation or read wait slots were temporarily busy | `kora deploy` and `kora run` auto-retry deploy up to 3 times. Retry reads directly. For a start, reuse the original key and inputs if supplied. Otherwise check `kora runs` before retrying. |

```sh
kora events run_ID
kora result run_ID --wait --timeout 600
kora cancel run_ID --preview
```

## Service logs

Managed personal services write JSON logs to `$HOME/.local/share/kora/personal/service.log` (or `<state-dir>/service.log`). Starting a new personal service truncates this file (reusing a running service with `kora setup` or `kora up` preserves it), so read or copy it before restarting after a failure.

```sh
tail -n 50 "$HOME/.local/share/kora/personal/service.log"
```

Useful log event names to filter on.

- `api.serving_bound` confirms the bound loopback port.
- `standalone.personal_startup_refused` and `api.serving_refused` explain exit code `78` on startup.
- `standalone.personal_artifact_invalid` maps `attempt_id` to the exact `artifact_invalid` rule without logging rejected values.
- `engine.branch.failed` reports `values_limit_256` or `bytes_limit_4096`.

Manual foreground `kora api` writes these logs to stderr and prints `KORA_TOKEN` and `KORA_MCP_TOKEN` to stdout once on first start. Keep `credentials` and `service.log` private.

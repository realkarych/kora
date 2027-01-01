---
title: "Troubleshooting"
description: "Quick reference mapping Kora setup, compilation, input, output, branch, and timeout errors to causes and fixes."
sidebar: { label: "Troubleshooting" }
---

[No response](./runs.md#lost) · [Wrong answer](./runs.md#wrong) · [Missing patch](./coding.md#patch) · [Cost](./runs.md#cost) · [Stop a run](./runs.md#stop)

## <span id="access"></span>I see the run but get 403 API005

Run `kora runs` in the original Team namespace. If the ID appears, check **Your session** for Viewer and Transcripts in that namespace. Viewer lists runs. Reading content also requires Transcripts. Ask an administrator for [the missing access](./team.md#sign-in-and-request-namespace-roles), refresh and check that `kora result run_ID` returns the saved output for a successful run.

An HTTP 403 opening a one-time link is a separate browser sign-in problem. See [setup](#setup-and-startup) for HTTPS handoffs.

## <span id="client"></span>Agent client error

Run `kora doctor --personal` with the [selected client](./install.md#client) in Personal. Check that the executable and service pass. Verify login separately in that same client and account. For Team, ask the [worker administrator](./team-setup.md) to check the pinned executable and credentials.

## Setup and startup

| Error or symptom | Cause | Fix |
| --- | --- | --- |
| `Another setup` | Another process is starting or stopping this service | Wait for it to finish, then retry with the same state directory |
| `Cannot bind 127.0.0.1` | The service could not open the requested port | Check whether the port is busy or let `kora setup --port 0` choose a free one |
| `executable_symlink` | Symlink loop | Fix the loop or select a working executable |
| `executable_missing` | Missing executable or broken link | Check `PATH` or supply an explicit path to `kora setup` |
| `coding_configuration` | Invalid project registration | Supply a [trusted checkout](./coding.md) with an existing HEAD or a JSON map with full revisions |
| `executable_permission_denied` | The account cannot execute the file | Select an executable your account can run |
| `claude_mcp` | A registered project allows MCP and Kora cannot verify `~/.claude/mcp.json` | Use a regular file you own with no symlinks or additional hard links. Run `chmod 600 ~/.claude/mcp.json` and restart the service. If the project does not need MCP, remove the permission from [its registration](./coding.md). |
| `pi_mcp` | Pi could not verify the type or permissions of `~/.pi/agent/mcp.json` | Check that `~/.pi/agent/mcp.json` is a regular file you own and set mode `0600` |
| `unsupported_platform` | Unsupported local OS | Use [macOS or Linux](./install.md) for personal execution. The optional `install-agent` downloads require Apple silicon. |
| Harness conflict | Multiple primary client flags or a service already running with a different primary | Choose one primary flag. You can set several `KORA_PERSONAL_*` executable paths together. Run `kora down` before switching. |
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

### Check the service and Claude login separately

`doctor --personal` checks the local executable and the Kora session. It can exit 1 after `kora down`. A passing check does not prove a valid agent login or a working subscription. Verify that the selected file is nonempty and actually starts the client. Older builds could accept an empty executable.

For `harness_error`, `request_state=unknown` or empty `turns`, check the attempt in `kora events run_ID`. No turns means Kora has no recorded exchange. Check the same Claude executable, user and `HOME` as the service. Inspect only the login flag locally.

```sh
claude auth status --json | jq -e '.loggedIn == true'
```

If needed, run `claude auth login` as that user and restart Personal with `kora setup --claude` after stopping it. Keep raw output and credentials private. A successful shell check cannot establish which account the service used.

## Compilation and deployment

| Code | Cause | Fix |
| --- | --- | --- |
| `DSL003` | Unassigned `node.agent(...)`, missing input name, invalid path, cycle, or invalid `tools=False` options | Assign the agent to a local variable, name each input such as `inputs=[Input("data", PARAMS)]`, and limit `tools=False` to scratch Codex or Pi (with an unprefixed `model` on Pi) |
| `DSL011` | Unknown node keyword or `retry` set on fixed `feedback_report` | Match the keyword spelling from the hint, remove `retry` from `kora.standalone.feedback_report`, and place retries on the upstream agent |
| `DSL016` | Unknown graph decorator keyword, invalid import, more than 1,024 tokens, 64 KiB or 16 nesting levels, or a positional argument with `default=` in `Field(...)` | Use one [allowed import](./dsl.md#allowed-imports) per module and list each name once. Use `BaseModel` for compact [schemas](./schemas.md) and trim unused fields. |
| `API003` in IR | Invalid document structure, such as an unknown node `kind` | Check `path` and `message` in `error.details.errors[]`. Compare the field with `kora compile graph.py --format json` output. |
| `IR018` on `config.harness` | The requested client is unavailable | Check the named executable on the service’s `PATH` or set `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX` or `KORA_PERSONAL_PI` and restart Personal. Team requires the pinned client. |
| `IR028` | Disallowed personal option (`runtime.limits.budget_usd`, `tool_policy`, `sandbox`, `network_policy`, secrets), unsupported explicit `tools`, or invalid `feedback_report` `topic` | Remove unsupported personal fields and use `tools` only with Personal Codex or Pi and reserve `tools=False` for scratch steps. In Kora 0.1.3, use only `billing` and `delivery` for `topic`. On `master`, require `topic` in each group and declare up to 128 distinct identifiers via `Literal`, `enum` or `const`. Each must match `[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}`. |

In raw IR, `secrets.aliases` maps names to references such as `{"API_TOKEN":"secret://env/API_TOKEN"}`. A node maps an environment name to an alias in `config.secret_env`. There is no `secrets.scope` field. Personal rejects even `"secrets":{}`. Omit it and never put secret values in a graph.

## Inputs and starts

| Code | Cause | Fix |
| --- | --- | --- |
| `API003` | Missing required parameter, unquoted or invalid JSON in `--param`, float precision loss on an integer, or canonical `params` over 65,536 bytes on agent runs (4 MiB general cap) | Inspect the schema with `kora launchable-graphs <graph>`, quote JSON strings inside shell quotes, and retry with corrected inputs |
| `API004` | Same `--idempotency-key` reused with different parameters or a different graph version | For a new run, omit the flag or choose a new key. To [recover the original run](./runs.md#retry-a-start-from-a-script), repeat the original request with its key |
| `API002` (`run_backlog_full`) | Namespace hit `max_pending_runs` | Check `kora runs --status running` and `kora runs --status pending`, wait for space, and retry |

For [the support classifier](./first-graph.md), `kora launchable-graphs classify_support` shows the published input schema. To run the local file, pass `message` as a JSON string.

```sh
kora run graph.py --param 'message="My parcel is missing."'
```

## Output, schema, and branch errors

| Error or symptom | Cause | Fix |
| --- | --- | --- |
| Run succeeded with wrong label or `false` | `succeeded` proves valid JSON against `output_schema`, even when model judgment is wrong or `approved` is `false` | Check `kora inputs run_ID` and `kora trace run_ID --view prompt`, tighten the prompt in `graph.py`, and start a new run |
| `artifact_invalid` | Model output broke `output_schema`, `select(...)` hit a missing field, or `Coalesce` got zero or multiple active inputs | Run `kora trace run_ID` and match `attempt_id` to `standalone.personal_artifact_invalid` in `service.log` (`output_schema_*`, `missing_field`, `coalesce_requires_one_input`) |
| `nonzero_exit` | A step process exited with a nonzero status (either a `command` step or an `agent` server process failure). Command steps do not record output in attempt trace. | Check `kora events run_ID` (or `kora_runs` in events mode) to find the exact failing `att_ID`, then run `kora trace run_ID --attempt att_ID` and confirm the step kind in the header (or `node_kind` with `--json`). For an agent step, inspect the trace and `service.log`. For a confirmed `command` step, review the command profile and code before reproducing manually in isolation using the recorded revision if present; do not assume every command has Git or saved artifacts. |
| `unknown_message_id`, `duplicate_message_id`, `missing_message_id`, `invalid_topic`, `unknown_candidate_id`, `duplicate_candidate_id` | Built-in report check caught invented, omitted, or repeated IDs or a bad topic | Compare `kora inputs run_ID` with `kora artifacts run_ID` and `kora artifact art_ID`, or use **Compare with run inputs** in [Use the web console](./console.md) |
| `cel_bound_exceeded` | Projected branch input exceeded 256 values (including containers) or 4,096 UTF-8 bytes of compact JSON | Check `engine.branch.failed` in `service.log` (`values_limit_256` or `bytes_limit_4096`) and narrow the branch input with `select(...)` |
| `API002` reading result | Run is still `run_in_progress`, or finished as `run_failed` or `run_cancelled` without a result | Run `kora events run_ID`, `kora trace run_ID`, and `kora cost run_ID`, or wait with `kora result run_ID --wait` |
| `API001` or `API011` reading result | `API001` means wrong run ID, wrong namespace, missing payload, or past 30-day retention. `API011` means Kora could not return or verify a payload recorded as present—for example, temporary storage contention, a changed command profile (`argv` or executable path) since the run, or `.kora-data/artifacts` / `artifacts/control.sqlite` changing filesystem or inode identity after restoring files. | For `API001`, verify namespace and status with `kora runs`. For `API011`, retry the read first. If it persists, check `kora events run_ID`, stored artifacts, and whether the original trusted command profile changed (restore the original configuration to verify without rerunning). If files were restored, stop the service, keep backups intact, and follow [SQLite recovery rules](https://github.com/realkarych/kora/blob/master/design/data.md#personal-sqlite-backups-and-upgrades) without editing manifests or recreating `control.sqlite`. |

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
| Step did not retry | The default is one attempt. `provider_limited` stops immediately. A wrong label that fits the schema never triggers `artifact_invalid`. | Import `Retry` from `kora.policy` and set `retry=Retry(max_attempts=2)` on an [eligible step](./retries.md). Inspect `kora events run_ID` and wait before trying again after `provider_limited`. |
| `worker_shutdown` | Personal service stopped mid-step | Restart with `kora up`, check `kora cost run_ID` for recorded usage, and start a new run |
| HTTP 503 `API011` on deploy, start, or read | Graph preparation or read wait slots were temporarily busy | `kora deploy` and `kora run` auto-retry deploy up to 3 times. Retry reads directly. For a start, reuse the original key and inputs if supplied. Otherwise check `kora runs` before retrying. |

```sh
kora events run_ID
kora result run_ID --wait --timeout 600
kora cancel run_ID --preview
```

### After an interrupted attempt

If events show `execution_unknown` or `recovery_required`, record the run and attempt IDs. Inspect `kora events run_ID --json`, `kora cost run_ID --json` and the external system for effects. Preview cancellation before confirming. Even after `cancelled`, `outstanding_attempts` above zero or `unsettled=true` means the attempt is still unresolved. Do not repeat the work until the operator verifies its outcome. If the API cannot restart, preserve the private log before the next start, stop writers and back up the database and artifacts together. Escalate with IDs and sanitized events.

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

On `master` after v0.1.3, a failed Personal Pi or Codex attempt can also log `standalone.personal_harness_failed`. Match both `run_id` and `attempt_id` before reading `stage`.

| Stage | Observation |
| --- | --- |
| `stream_incomplete` | The client stream ended before a complete response arrived. |
| `protocol_item_invalid` | Kora rejected an item in the Codex response. |
| `protocol_response_invalid` | Kora could not read a frame, received an unexpected event or rejected the completion. |
| `turn_failed` | Another failure interrupted the turn, for example during a tool inventory check. |

For a Personal Codex refusal, `service.log` can also record `standalone.personal_codex_refused` with the same `run_id` and `attempt_id` and a bounded `reason` (`chatgpt_login_required`, `chatgpt_config_refused`, `chatgpt_thread_refused`, or `chatgpt_tools_refused`). That includes `tools=False` config, thread, settings and item refusals. This reason stays private in the service log and never includes server, plugin, tool names, paths, or exception text.

The stage alone cannot identify the underlying cause. It appears only in the service log. A failed attempt can still have recorded usage. Check [run cost](./runs.md#cost) before deciding whether to retry.

Manual foreground `kora api` writes these logs to stderr and prints `KORA_TOKEN` and `KORA_MCP_TOKEN` to stdout once on first start. Keep `credentials` and `service.log` private.

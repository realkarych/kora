# A Friday report with the personal CLI and MCP

Try the [weekly graph](../weekly-report/graph.py) on [five messages](messages.json). Three delivery messages come from one customer. Two billing messages come from different customers. In the [expected report](expected.json), billing comes first.

## Reproduce it offline

From a trusted checkout with the [development environment](../../design/verification.md#local-checks) prepared, run the following command at the repository root.

```sh
uv run --offline --no-sync python -I -m pytest -q tests/api/test_friday_report.py
```

The test creates temporary personal SQLite state, starts a local API and gives separate initial credentials to the CLI and the operating MCP server. It runs the graph manually, checks that MCP cannot set the schedule, schedules it through the CLI and advances the clock to Friday. A local peer supplies the Codex replies. The Python ranking command runs for both reports.

The test reopens the database, finds Friday's run through MCP and compares its saved result with the CLI response. A second operating MCP process uses a test credential without `transcripts`. It can see the schedule but cannot read the report. Revoking that credential blocks both reads. Removing only `transcripts` from the original MCP grant leaves the schedule visible. The CLI can still read the result and pause the schedule.

## Use your own installation

These steps use subscription quota on each run and create a recurring schedule. Use a separate [personal installation and MCP setup](../../design/verification.md#create-a-personal-graph-through-mcp) with its service and worker running. Use synthetic inputs only. Command arguments can be visible to other processes.

In the CLI terminal use the same `base` as in the installation instructions, for example `base="$HOME/.local/share/kora"`. Export `KORA_URL`, `KORA_NAMESPACE=default` and the initial `KORA_TOKEN` for the CLI. Configure your MCP host with the absolute path to `$base/app/bin/kora`, the arguments `mcp --server operating`, `KORA_URL` and its own initial `KORA_MCP_TOKEN`. Keep the CLI token out of the MCP environment and both tokens out of prompts.

### Publish and check one run

From the repository root, compile and publish the reviewed graph.

```sh
release=$(mktemp -d) &&
  "$base/app/bin/kora" compile examples/weekly-report/graph.py --format json > "$release/graph.json" &&
  "$base/app/bin/kora" deploy "$release/graph.json" --json
```

Use the following tools in the MCP host with `namespace` set to `default`.

1. Call `kora_launchable_graphs` with `graph` set to `weekly_report`. Check that `number` and `graph_version_id` match the deployment receipt and `params_schema` requires `messages`. Stop on any mismatch.
2. Call `kora_trigger` with that graph, the receipt's ID as `graph_version`, the array from [messages.json](messages.json) as `params.messages` and a fresh `idempotency_key`. Save the accepted `run_id`.
3. Read the run with `kora_runs`, `mode` set to `events` and the accepted `run_id`. A call returns one page. Check again for new events if the run is still in progress. Once you see `run.succeeded`, call `kora_result` with the same `run_id`. Check the version, the final step `rank` and the entire `output` against [expected.json](expected.json). Stop if the counts or message IDs differ.

### Schedule the checked version

Call `kora_schedule` with the following arguments. Stop if a schedule already exists. The initial MCP credential can read it. Setting it requires the CLI credential's [platform permission](../../design/trust.md#schedule-permissions).

```json
{"namespace":"default","graph":"weekly_report","action":"show"}
```

Replace `gv_ID` with the checked version ID. This repeats the **same five messages** every Friday at 09:00 Moscow time.

```sh
"$base/app/bin/kora" schedule set weekly_report --graph-version gv_ID \
  --day fri --time 09:00 --timezone Europe/Moscow \
  --param "messages=$(cat examples/friday-report/messages.json)" --json
```

Confirm the version and next Friday at 06:00 UTC through `kora_schedule` with `action` set to `show`. Leave the service running. After the scheduled time, check `items[0].last`. Require `outcome` to be `accepted`, the checked version and a fresh `run_id`. Follow and verify that run as above. Compare the saved report with `"$base/app/bin/kora" result run_ID --json` using Friday's ID.

Pause the schedule when you finish, including after a failed check. Confirm that `paused` is true and `next_fire_at` is null. Pausing leaves accepted runs in progress.

```sh
"$base/app/bin/kora" schedule pause weekly_report --json
```

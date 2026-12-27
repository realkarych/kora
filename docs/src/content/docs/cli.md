---
title: "CLI reference"
description: "Command map, environment variable precedence, common flags, output formats, and exit codes for the kora CLI."
sidebar: { label: "CLI reference" }
---

Run `kora --version` to verify the binary, and pass `--help` to any command or subgroup (`kora --help`, `kora eval --help`, `kora admin members --help`) for full options.

## Environment variables and precedence

| Variable | Behavior |
| --- | --- |
| `KORA_URL`, `KORA_TOKEN` | API origin and CLI bearer token. Setting either overrides `KORA_STATE_DIR`. The command exits `78` if either value in the pair is missing or empty. |
| `KORA_STATE_DIR` | Managed personal service directory (default `$HOME/.local/share/kora/personal`) when `KORA_URL` and `KORA_TOKEN` are unset. |
| `KORA_NAMESPACE` | Namespace used when `--namespace` is omitted (defaults to `default` in personal mode). |
| `KORA_CA_BUNDLE` | Issuing CA bundle path for private HTTPS certificates (`SSL_CERT_FILE` is ignored). Leave unset in personal mode. |
| `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX`, `KORA_PERSONAL_PI` | Set one variable to the absolute path of the native Claude Code `2.1.302`, Codex `0.179.0` or Pi `1.10.0` executable for `setup`, `up`, `api` and `doctor --personal`. Resolve symlinks first. |
| `KORA_REPOSITORIES` | JSON mapping of [trusted Git projects](./coding.md) to `path`, `rev` and optional `mcp`. Read at service startup. |
| `KORA_MCP_TOKEN` | Dedicated bearer token for `kora mcp`. Leave unset in personal mode. |

See [Settings and state](./settings.md) for the full lookup order, manual `kora api` variables, and state directory permissions.

## Output formats and exit codes

Most API and inspection commands print compact text by default and accept `--json` for raw API JSON or structured errors (`{"error": {"code": ..., "message": ..., "details": ...}}`) on stdout. `kora compile` requires `--format json`. Commands that launch processes or open sessions (`open`, `api`, `serve-team`, `worker`, `mcp`, `conformance`, `db`) have no `--json` flag.

| Exit code | Meaning |
| --- | --- |
| `0` | Command succeeded (`kora eval compare` also exits `0` when cases regress, so check with `jq -e`). |
| `1` | API error, validation finding, failed `doctor --personal` check, wait timeout (`CLT002`), or failed run during `--wait`. |
| `2` | Usage error, invalid ID, missing required option, or repeated single-value flag. |
| `70` | Internal compiler failure. |
| `78` | Configuration error, unsafe state permissions, or refused service or worker startup. |
| `130` | Interrupted with Ctrl-C (`run` and `trigger --wait` with `--json` print the accepted receipt on stdout). |

## Common flags

- `--param 'KEY=JSON'` passes one JSON literal (`run`, `trigger`, `schedule set`). Repeat per key and wrap strings in double quotes inside single shell quotes.
- `--idempotency-key KEY` deduplicates starts on `run`, `trigger`, and `demo --run`. Reuse with identical inputs on retry.
- `--graph-version gv_ID` pins a version on `trigger`, `launchable-graphs`, `set-default`, and `schedule set`.
- `--state-dir PATH` selects a personal state directory on `setup`, `up`, `down`, `demo`, `run`, `deploy`, `runs`, `set-default`, `launchable-graphs`, `trigger`, `events`, `trace`, `result`, `open`, and `doctor --personal`. Other commands read `KORA_STATE_DIR`.
- `--wait` and `--timeout SECONDS` wait `1` to `600` seconds (default `120`) on `trigger` and `result` (`run` and `demo --run` always wait and take `--timeout`).
- `--limit N` and `--cursor TOKEN` paginate list endpoints (`1` to `100`) and `kora trace` (`--limit` accepts `1` to `50` on `--view turns` only). Keep the same filters, `--attempt`, `--view`, and `--limit` with `next_cursor`.

## Command map

### Personal service and session

Guides in [Install](./install.md), [Web console](./console.md), [Team use](./team.md), and [Settings](./settings.md).

| Command | Purpose |
| --- | --- |
| `kora setup` | Verify Claude Code, Codex or Pi and start or reuse the local service on a free port (`--claude`, `--codex`, `--pi`, `--port`, `--state-dir`, `--json`) |
| `kora install-agent codex\|pi` | Download and verify pinned Codex `0.179.0` or Pi `1.10.0` on Apple silicon (`--json`) |
| `kora demo` | Preview four synthetic messages offline. Use `--run` to deploy and run `feedback` on the active service. `--run --claude` requires a running Claude Code service (`--idempotency-key`, `--timeout`, `--state-dir`, `--json`) |
| `kora update` | Check GitHub Releases on demand and print upgrade advice without changing files (`--json`) |
| `kora up` | Start or reuse the local service (`--claude`, `--codex`, `--pi`, `--port`, `--state-dir`, `--json`) |
| `kora down` | Stop the local service and keep its database and credentials (`--state-dir`, `--json`) |
| `kora open [RUN_ID]` | Open the web console or a specific run in the browser (`--namespace`, `--state-dir`) |
| `kora session` | Show signed-in owner and accessible namespaces (`--cursor`, `--json`) |
| `kora api` | Run the local SQLite API in the foreground (`--port`) |

### Authoring and releases

Guides in [First graph](./first-graph.md) and [Releases](./releases.md).

| Command | Purpose |
| --- | --- |
| `kora compile PATH --format json` | Statically compile a local Python graph to JSON IR |
| `kora deploy PATH` | Deploy Python, JSON, or YAML and return its `gv_` ID (`--state-dir`, `--json`) |
| `kora launchable-graphs [GRAPH]` | List active defaults or inspect a version's schema and `--topology` |
| `kora set-default GRAPH` | Switch default version (`--graph-version`, `--expected-graph-version`) |
| `kora candidates GRAPH` | Inspect protection status and staged prompt trials on a team graph |
| `kora stage-candidate PATH` | Register a prompt trial (`--expected-revision`) on a protected team graph |

### Running and inspecting

Guides in [Runs, costs, and traces](./runs.md).

| Command | Purpose |
| --- | --- |
| `kora run PATH` | Compile, deploy, start, and wait for the saved result (`--param`, `--idempotency-key`, `--timeout`, `--state-dir`) |
| `kora trigger GRAPH` | Start a deployed graph (`--graph-version`, `--param`, `--idempotency-key`, `--wait`, `--timeout`) |
| `kora runs` | List namespace runs (`--graph`, `--status`, `--target`, `--since`, `--until`, `--state-dir`) |
| `kora events RUN_ID` | Read a page of saved run, node, and attempt events (`--limit`, `--cursor`, `--state-dir`) |
| `kora result RUN_ID` | Read saved JSON output of a succeeded run (`--wait`, `--timeout`, `--state-dir`) |
| `kora inputs RUN_ID` | Preview saved parameters up to 16 KiB and 32 levels |
| `kora trace RUN_ID` | Inspect an attempt (`--attempt`, `--view outline\|prompt\|validation\|raw_output\|turns`, `--cursor`, `--limit`, `--max-bytes`) |
| `kora cost RUN_ID` | Inspect failure-inclusive token counts and cost by attempt |
| `kora artifacts RUN_ID` | List published artifact metadata for a run |
| `kora artifact ARTIFACT_ID` | Inspect artifact metadata, digests, and bounded JSON preview |
| `kora lineage ARTIFACT_ID` | Follow `--direction upstream` or `downstream` artifact edges |
| `kora actions RUN_ID` | List recorded external draft PR action statuses for a run |
| `kora cancel RUN_ID` | Preview (`--preview`) or confirm (`--revision`, `--reason`) run cancellation |

### Automation and comparisons

Guides in [Schedules](./automation.md), [Webhooks](./webhooks.md), and [Compare](./compare.md).

| Command | Purpose |
| --- | --- |
| `kora schedule set\|show\|pause\|resume GRAPH` | Manage a weekly schedule (`--graph-version`, `--day`, `--time`, `--timezone`, `--param`) |
| `kora webhook set\|show\|pause\|resume GRAPH TRIGGER_NAME` | Manage a local HTTPS webhook binding |
| `kora eval compare GRAPH` | Compare saved runs across two versions from JSON on stdin |
| `kora eval reports\|action GRAPH` | Inspect (`--plan`) or act on recorded team paired staging plans |
| `kora experiment show\|action GRAPH` | Inspect (`--labels`) or act on a recorded support-topic experiment queue |

### Team reviews, admin, and operations

Guides in [Team setup](./team-setup.md), [Integrations](./integrations.md), and [Troubleshooting](./troubleshoot.md).

| Command | Purpose |
| --- | --- |
| `kora inbox [ITEM]` / `kora respond ITEM` | List, inspect, and decide unbound team Inbox reviews (`--revision`, `--decision`, `--comments`) |
| `kora bound-inbox [ITEM]` / `kora bound-respond ITEM` | List (`--status`), inspect, and decide commit-bound reviews |
| `kora admin identities create\|set` | Create or toggle OIDC identities (`--issuer`, `--subject`, `--enabled/--disabled`) |
| `kora admin members list\|set\|remove` | Manage namespace roles (`--viewer`, `--operator`, `--editor`, `--admin`, `--transcripts`, `--approve`) |
| `kora admin account show\|set` / `tokens revoke` | Toggle graph service accounts (`--enabled/--disabled`) or revoke API tokens |
| `kora db upgrade` / `bootstrap-team` / `issue-worker-token` | Migrate databases, bootstrap team owners, and issue worker tokens (`--rotate`) |
| `kora serve-team` / `kora worker` | Serve the HTTPS team API (`--host`, `--port`, `--worker-port`, `--namespace`) or run an HTTPS worker (`--runtime`, `--docker-config`, `--once`) |
| `kora mcp --server authoring\|operating` | Serve Kora stdio MCP tools (`--url`) |
| `kora plugins list` / `kora doctor` / `kora conformance` | Inspect providers (`--schema`), check personal setup (`--personal`, `--state-dir`, `--claude`, `--codex`, `--pi`) or local-runner roots (`--state-root`), and run conformance |

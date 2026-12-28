---
title: "CLI reference"
description: "Command map, environment variable precedence, common flags, output formats, and exit codes for the kora CLI."
sidebar: { label: "CLI reference" }
---

Run `kora --version` to verify the binary, and pass `--help` to any command or subgroup (`kora --help`, `kora eval --help`, `kora admin members --help`) for full options.

## Environment variables and precedence

| Variable | Behavior |
| --- | --- |
| `KORA_URL`, `KORA_TOKEN` | API origin and CLI bearer token for user commands. Setting either overrides `KORA_STATE_DIR`. An incomplete pair exits `78`. Workers and MCP use their own credentials. |
| `KORA_STATE_DIR` | Managed personal service directory (default `$HOME/.local/share/kora/personal`) when `KORA_URL` and `KORA_TOKEN` are unset. |
| `KORA_NAMESPACE` | Namespace used when `--namespace` is omitted (defaults to `default` in personal mode). |
| `KORA_CA_BUNDLE` | Issuing CA bundle path for private HTTPS certificates (`SSL_CERT_FILE` is ignored). Leave unset in personal mode. |
| `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX`, `KORA_PERSONAL_PI` | Set trusted executable paths for one or more Personal clients. Team workers use separately pinned binaries and provider keys. |
| `KORA_WORKTREES_DIR` | Absolute root for Personal worktrees and patches. Defaults to `$KORA_STATE_DIR/worktrees`. |
| `KORA_PERSONAL_JUDGE` | Set to `1` at startup to enable the primary client for [review](./compare.md). Default `0`. |
| `KORA_BROWSER` | Trusted browser name or absolute path for [open](./console.md). |
| `KORA_REPOSITORIES` | Personal accepts [trusted checkout paths](./coding.md) separated by `:` or `,` (directory name and HEAD at startup), or a JSON map with `path`, `rev` and optional `mcp`. |
| `KORA_MCP_TOKEN` | Dedicated bearer token for `kora mcp`. Leave unset in managed personal mode. |
| `KORA_TEAM_REPOSITORIES` | Team project pins and MCP grants on the server. Include the absolute checkout `path` on the local worker. Both fall back to `KORA_REPOSITORIES`. |
| `KORA_TEAM_WEBHOOK_SECRETS` | Absolute, private [signing key directory](./webhooks.md) on the OIDC-enabled Team server. Personal HTTPS uses `KORA_API_WEBHOOK_SECRETS`. |
| `KORA_WORKER_TOKEN`, `KORA_WORKER_ID`, `KORA_WORKER_INCARNATION_ID`, `KORA_WORKER_EXECUTION_DOMAIN_ID` | Worker service token and identity. Match the three IDs to the server's `KORA_TEAM_WORKER_*` binding. |
| `KORA_WORKER_RUNTIME`, `KORA_WORKER_STATE_DIR` | The runtime defaults to `local`. Use an absolute private state directory. The default is `~/.kora-team-worker`. Compose uses `/worker/state`. |
| `KORA_WORKER_HARNESS`, `KORA_WORKER_AGENT_DIR` | Match `codex`, `pi` or `claude` to `KORA_TEAM_WORKER_HARNESS` and supply the private worker directory with pinned executables and provider key. |
| `KORA_WORKER_EXECUTABLE` | Override the local worker's executable by absolute path. For Claude Code, `KORA_PERSONAL_CLAUDE` also selects Claude when no harness is set and supplies the fallback path. Keep the digest and provider key in `KORA_WORKER_AGENT_DIR`. |
| `KORA_TEAM_DOCKER_CONFIG` | Optional absolute path to the server's copy of the Docker worker configuration. |

For [Team access](./team.md), sign in directly with OIDC. In **Your session → Access tokens**, choose **Create CLI token** or **Create MCP token**. Copy the value once. Each token expires after 8 hours. Use the active list to find a token by ID, then choose **Revoke → Confirm revocation**.

See [Settings and state](./settings.md) for the lookup order, manual `kora api` variables and state directory permissions.

## Output formats and exit codes

Most API and inspection commands print compact text by default and accept `--json` for raw API JSON or structured errors (`{"error": {"code": ..., "message": ..., "details": ...}}`) on stdout. `kora compile` requires `--format json`. Commands that launch processes or open sessions (`open`, `api`, `serve-team`, `worker`, `mcp`, `conformance`, `db`) have no `--json` flag.

| Exit code | Meaning |
| --- | --- |
| `0` | Command succeeded (`kora eval compare` also exits `0` when cases regress, so check with `jq -e`). |
| `1` | API error, validation finding, `preflight` with `installation.valid=false`, failed `doctor --personal` (including after `down`), wait timeout (`CLT002`), or failed run during `--wait`. |
| `2` | Usage error, invalid ID, missing required option, or repeated single-value flag. |
| `70` | Internal compiler failure. |
| `78` | Configuration error, unsafe state permissions, or refused service or worker startup. |
| `130` | Interrupted with Ctrl-C (`run` and `trigger --wait` with `--json` print the accepted receipt on stdout). |

With `--json`, argument errors (2) and configuration errors (78) also write an `error` object to stdout. An incompatible `preflight` still prints its report. In both output modes the report gives exit 0 for `installation.valid=true` and 1 for `false`. Inspect `installation.errors` for the cause. In scripts, check both the exit code and the field. In 0.1.2 an incompatible graph could still return 0.

```sh
kora preflight graph.py --json > preflight.json &&
  jq -e '.installation.valid == true' preflight.json
```

## Common flags

- `--param 'KEY=JSON'` passes one JSON literal (`run`, `trigger`, `schedule set`). Repeat per key and wrap strings in double quotes inside single shell quotes.
- `--idempotency-key KEY` is optional. `run` and `trigger` request a new run by default. Use a [key for scripted retries](./runs.md#retry-a-start-from-a-script). `demo --run` reuses a built-in key unless you supply a new one.
- `--graph-version gv_ID` pins a version on `trigger`, `launchable-graphs`, `set-default`, and `schedule set`.
- `--state-dir PATH` selects a personal state directory on `setup`, `up`, `down`, `demo`, `run`, `preflight`, `deploy`, `runs`, `runs resolve`, `runs signal`, `actions`, `poll`, `extensions`, `secrets`, `set-default`, `launchable-graphs`, `trigger`, `events`, `trace`, `result`, `open`, and `doctor --personal`. Other commands read `KORA_STATE_DIR`. `eval review` also discovers the default Personal directory.
- `--wait` and `--timeout SECONDS` wait `1` to `600` seconds (default `120`) on `trigger` and `result` (`run` and `demo --run` always wait and take `--timeout`).
- `--limit N` and `--cursor TOKEN` paginate list endpoints (`1` to `100`) and `kora trace` (`--limit` accepts `1` to `50` on `--view turns` only). Keep the same filters, `--attempt`, `--view`, and `--limit` with `next_cursor`.

## Command map

### Personal service and session

Guides in [Install](./install.md), [Web console](./console.md), [Team use](./team.md), and [Settings](./settings.md).

| Command | Purpose |
| --- | --- |
| `kora setup` | Verify Claude Code, Codex or Pi and start or reuse the local service on a free port (`--claude`, `--codex`, `--pi`, `--port`, `--state-dir`, `--json`) |
| `kora install-agent claude\|codex\|pi` | Download and verify Claude Code `2.1.302`, Codex `0.179.0` or Pi `1.10.0` on Apple silicon (`--json`) |
| `kora demo` | Preview offline. `--run` starts or reuses Personal and sends four messages. Discovery tries Codex, Claude Code, then Pi. Select `--claude`, `--codex PATH` or `--pi` explicitly if needed. An active service must match the selection. Use `--idempotency-key` for a fresh run. |
| `kora update` | Check GitHub Releases on demand and print upgrade advice without changing files (`--json`) |
| `kora up` | Start or reuse the local service (`--claude`, `--codex`, `--pi`, `--port`, `--state-dir`, `--json`) |
| `kora down` | Stop the local service and keep its database and credentials (`--state-dir`, `--json`) |
| `kora open [RUN_ID] [--browser NAME] [--no-open]` | Open the console or a run, or print just the private sign-in URL (`--namespace`, `--state-dir`) |
| `kora session` | Show signed-in owner and accessible namespaces (`--cursor`, `--json`) |
| `kora api` | Run the local SQLite API in the foreground (`--port`) |

### Authoring and releases

Guides in [Tag support messages](./first-graph.md) and [Releases](./releases.md).

| Command | Purpose |
| --- | --- |
| `kora compile PATH --format json` | Statically compile a local Python graph to JSON IR |
| `kora preflight PATH` | Check the graph, start permission and worker status without publishing (`--state-dir`, `--json`) |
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
| `kora actions RUN_ID` | List external actions and dry runs. Use `--lookup DIGEST --receipt` to read a receipt |
| `kora runs resolve RUN_ID` | [Resolve interrupted work](./runs.md) with `--retry` or `--fail` and optional `--revision` and `--attempt` |
| `kora runs signal RUN_ID NODE EVENT` | Resume a wait with JSON on stdin |
| `kora poll GRAPH VERSION SENDER` | Submit one `PollItem` on stdin |
| `kora extensions install VERSION NODE FILE` | Install a [local module](./extensions.md). Use `remove VERSION NODE` to uninstall |
| `kora secrets set VERSION NODE ALIAS` | Read one secret from stdin. Use `remove VERSION NODE ALIAS` to delete it |
| `kora cancel RUN_ID` | Preview (`--preview`) or confirm (`--revision`, `--reason`) run cancellation |

### Automation and comparisons

Guides in [Schedules](./automation.md), [Webhooks](./webhooks.md), and [Compare](./compare.md).

| Command | Purpose |
| --- | --- |
| `kora schedule set\|show\|pause\|resume GRAPH` | Manage a weekly schedule (`--graph-version`, `--day`, `--time`, `--timezone`, `--param`) |
| `kora webhook set\|show\|pause\|resume GRAPH TRIGGER_NAME` | Manage a signed HTTPS webhook binding on Personal or Team |
| `kora eval compare GRAPH` | Compare saved runs across two versions from JSON on stdin |
| `kora eval review RUN_ID` | Read a review or submit a [review command](./compare.md) as JSON on stdin with `--action` |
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
| `kora serve-team` | Serve the Team HTTPS API (`--host`, `--port`, `--worker-port`, `--namespace`) |
| `kora worker --runtime local` | Register over verified HTTPS and execute built-in commands and agent steps. `--claude` selects Claude Code with a dedicated Anthropic key. `--once` polls once. |
| `kora worker --runtime docker --docker-config PATH` | Use the separate Linux Docker runtime with matching server configuration |
| `kora mcp --server authoring\|operating` | Serve Kora stdio MCP tools (`--url`) |
| `kora plugins list` / `kora doctor` / `kora conformance` | Inspect providers (`--schema`), check personal setup (`--personal`, `--state-dir`, `--claude`, `--codex`, `--pi`) or local-runner roots (`--state-root`), and run conformance |

The [bundled Compose worker](./team-setup.md) uses the local runtime inside its container. Give it the HTTPS worker URL, its service token and the issuing CA. It refuses database or S3 credentials. Keep `KORA_DATABASE_URL`, `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` out of its environment.

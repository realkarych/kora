---
title: "HTTP, Python, and MCP integrations"
description: "Read saved runs over raw HTTP, call Kora from the installed async Python KoraClient, and connect local stdio MCP servers."
sidebar: { label: "Integrations" }
---

To read the saved result of a completed `classify_support` run from a script, an application, or an MCP-capable coding agent, call Kora through HTTP (`/api/v1`), the installed async Python client (`KoraClient`), or stdio MCP (`kora mcp`). All three authenticate with bearer tokens and enforce the same server permissions.

## Read one result over HTTP

Default `kora setup` binds a free loopback port, so read the active URL from `kora setup --json` instead of hardcoding port `8000`. Tokens live in `$HOME/.local/share/kora/personal/credentials`.

In a new terminal using the default personal state directory (with `jq` installed and remote variables unset), replace `run_id` with the ID of a previous successful run. `kora setup --json` reuses or starts your Codex service (add `--pi` for a Pi service). The `&&` chain checks each standalone assignment before exporting `KORA_URL` and `KORA_TOKEN` or sending the bearer token to `curl` over stdin, keeping tokens out of process arguments and stopping on failure without exiting your terminal.

```sh
base="$HOME/.local/share/kora"
run_id="run_01J00000000000000000000001"
setup_json="$(kora setup --json)" &&
  KORA_URL="$(printf '%s\n' "$setup_json" | jq -er '.url')" &&
  KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/personal/credentials")" &&
  test -n "$KORA_TOKEN" &&
  export KORA_URL KORA_TOKEN &&
  printf 'Authorization: Bearer %s\n' "$KORA_TOKEN" | \
    curl -fsS -H @- "$KORA_URL/api/v1/namespaces/default/runs/$run_id/result"
```

Expect HTTP `200` with `run_id`, `graph_version_id`, `node_path`, `attempt_id`, `status`, `output`, `usage`, and `usage_coverage`. Active or failed runs return HTTP `409` (`API002`), and missing `transcripts` access returns HTTP `403` (`API005`).

To discover every route and request schema mounted by your running server, fetch its OpenAPI document using the same stdin header pattern.

```sh
printf 'Authorization: Bearer %s\n' "$KORA_TOKEN" | \
  curl -fsS -H @- "$KORA_URL/api/v1/openapi.json" | jq '.paths | keys'
```

Health checks at `/healthz` and signed deliveries at `/api/v1/hooks/...` accept no bearer token. For browser automation without exposing your bearer token to a browser, send `POST /api/v1/auth/login-links` with `{"destination":"session"}` or `{"namespace":"default","run_id":"run_..."}` to get a 60-second single-use `url`.

## Use the async Python client

`kora compile` parses graph declarations statically. The Homebrew and APT CLI bundles use their own Python. Adding the CLI to `PATH` does not install the SDK into your system Python.

For `import kora`, install the official Python SDK in your Python 3.11 or newer project with `uv add kora-ai` or run `pip install kora-ai` in an active virtual environment. Select the same interpreter in your IDE.

If you [installed Kora from source](./install.md), you can check all four public root exports with that installation’s interpreter. A successful import prints nothing.

```sh
"$HOME/.local/share/kora/app/bin/python" -c 'from kora import Client, Graph, KoraClient, compile_graph'
```

`kora.Client` is an alias for the asynchronous `KoraClient`. The example uses `uv run python`. With pip, use `python` in the activated environment instead. Pass `ca_bundle=Path(os.environ["KORA_CA_BUNDLE"])` when connecting to a private HTTPS CA.

From the same shell with `KORA_URL`, `KORA_TOKEN`, and `run_id` set, read both the saved result and its attempt trace outline.

```sh
uv run python - "$run_id" <<'PY'
import asyncio
import os
import sys

from kora import Client
from kora.client import TraceViews


async def main() -> None:
    namespace = os.environ.get("KORA_NAMESPACE", "default")
    async with Client(os.environ["KORA_URL"], os.environ["KORA_TOKEN"]) as client:
        saved = await client.get_run_result(namespace, sys.argv[1])
        trace = await client.attempt_trace(
            namespace, saved.response.run_id, saved.response.attempt_id
        )
        print(saved.response.status, saved.response.output)
        if trace.response.view == TraceViews.OUTLINE:
            print(trace.response.node_path, trace.response.request_state)


asyncio.run(main())
PY
```

Expect `succeeded` with the saved `output` dictionary on line 1, and `classify` with its `request_state` on line 2. Each method returns typed Pydantic fields on `.response` and the verified raw JSON dictionary on `.document`. Check `KoraClient` in [`src/kora/client/transport.py`](https://github.com/realkarych/kora/blob/master/src/kora/client/transport.py) for the matching methods covering runs, deploys, artifacts, schedules, and comparisons.

In VS Code, type `client.` to find operations and hover over a method to see its arguments and limits. Import the choices from `kora.client` and type a dot after the name to see supported values.

| Method | Example argument |
| --- | --- |
| `list_runs` | `status=RunStatuses.RUNNING` |
| `attempt_trace` | `view=TraceViews.OUTLINE` |
| `list_bound_inbox` | `status=BoundApprovalFilters.PENDING` |
| `get_artifact_lineage` | `direction=LineageDirections.UPSTREAM` |

If a write raises `ClientError` with `error.outcome == Outcome.UNKNOWN`, check the server state before retrying. The write may have succeeded. Import `ClientError` from `kora.errors` and `Outcome` from `kora.client`.

When you finish these HTTP and Python calls in this terminal, run `unset KORA_URL KORA_TOKEN` (or open a fresh terminal) before returning to personal CLI commands such as `kora setup`, `kora up`, or `kora demo --run`.

## Connect stdio MCP servers

`scripts/install_personal.sh` installs `kora[mcp]` automatically, and release packages include MCP on Apple silicon macOS and Linux (MCP is unavailable on Intel macOS packages because the locked `cryptography` wheel is not built for that target). Configure your local MCP host to launch Kora's two stdio servers using the absolute executable path from your installation (the source-install path is shown below).

Set `KORA_URL` to the `url` from `kora setup --json`. Read only `KORA_MCP_TOKEN` from the matching profile’s `credentials` file and pass it to each server privately.

```sh
"$HOME/.local/share/kora/app/bin/kora" mcp --server authoring
"$HOME/.local/share/kora/app/bin/kora" mcp --server operating
```

Keep `KORA_TOKEN`, your state directory, and `credentials` outside the agent's workspace and prompt context. The initial `KORA_MCP_TOKEN` can read schedules with `kora_schedule` (`action="show"`) and cannot create or pause them.

- `authoring` compiles, checks and publishes graphs. For a `.py` file, use `kora_compile` and save the returned JSON. Pass its local path to `kora_preflight` for a [check before publication](./releases.md), `kora_deploy` for publication or `kora_stage_candidate` for a trial. All three also accept compiled YAML. Paths stay on the authoring machine. Use `kora_set_default` to switch the default.
- `operating` handles runtime discovery and inspection. Start by calling `kora_session` to list accessible namespaces, then inspect graphs (`kora_launchable_graphs`), start runs (`kora_trigger`), and read results (`kora_result`). Your MCP host lists every available tool and schema on startup.

Both MCP servers reject duplicate JSON keys locally. On personal installations, calling team-only tools such as `kora_inbox` returns `API001`.

On the `operating` server an Operator can send an event to a [waiting node](./extensions.md) with `kora_signal_run`, find a receipt with `kora_actions` and `lookup`, and [resolve interrupted work](./runs.md) with `kora_resolve_run`. The last tool takes `namespace`, `run_id`, `decision` (`retry` or `fail`) and `revision` from `kora_cancel` with `preview=true`. Optionally include `attempt_id`.

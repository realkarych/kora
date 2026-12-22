<p align="center">
  <a name="kora" href="https://github.com/realkarych/kora">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="web/src/brand/kora-dark.svg">
      <img src="web/src/brand/kora.svg" alt="kora" width="304">
    </picture>
  </a>
</p>

<p align="center">
  <b>Self-hosted orchestration for coding agents.</b><br>
  <i>Your team's second product is the graph that runs its recurring work.</i>
</p>

<p align="center">
  <a href="https://github.com/realkarych/kora/actions/workflows/ci.yml"><img alt="CI on master" src="https://github.com/realkarych/kora/actions/workflows/ci.yml/badge.svg?branch=master&amp;event=push"></a>
  <a href="pyproject.toml"><img alt="Python 3.11 or newer" src="https://img.shields.io/badge/Python-3.11%2B-2557d6"></a>
  <a href="LICENSE"><img alt="Apache License 2.0" src="https://img.shields.io/badge/Apache_2.0-2557d6"></a>
</p>

<p align="center">
  <a href="#personal-cli-quickstart"><b>Quickstart</b></a> ·
  <a href="#what-a-graph-looks-like">Graph</a> ·
  <a href="#status">Status</a> ·
  <a href="design/README.md">Design</a>
</p>

<hr>

Even when coding agents write most PRs, someone still has to spot the ticket, open a session, pass in context, steer around a flaky skill, watch the checks and merge. As skills and MCP servers spread across a team, it gets harder to see which ones people use and who can fix them.

With Kora, the team keeps its **workflow graphs in Git** alongside the product it builds. Each graph takes on a recurring job, from fixing flaky CI tests and handling breaking security upgrades to removing stale feature flags and triaging support tickets.

> **Pre-alpha.** Today you can run *text-only Codex workflows on macOS* with versioned releases, checked built-in Python report steps, branching, weekly schedules, signed local webhooks, cost tracking and CLI, HTTP and MCP APIs. You can [compare saved outputs across graph versions](design/interfaces.md#compare-saved-outputs). Full Git PR execution, Docker worker isolation, pinned skills, MCP drift checks and native regression eval execution are [in development](#status).

<h2 align="center"><a name="how-the-operating-model-works"></a>🧭 How the operating model works</h2>

This is the *target* team workflow. See [Status](#status) for what runs today.

1. **Declare the boundary.** Move a repeatable class of work off personal laptops and into a Kora graph triggered by webhooks, schedules, manual runs, or planned event sensors.
2. **Graduate autonomy with evidence.** Start with human approval locked to the verified diff and check hashes. As independent checks and regression evals prove the graph reliable, graduate that task class to zero-touch so engineers step in only on exceptions. If a release or upstream model regresses, switch the default version back immediately or put approval back in front.
3. **Treat every failure as a bug in the graph.** If an urgent ticket needs an answer now, unblock it. Then fix the missed run in normal team triage with a lightweight bug-fix PR (not a 2-hour meeting): add a node, tighten a deterministic check, improve a skill, wire a new MCP server or trigger, save a regression test, and ship a new graph version.

For example, if `v1` of a flaky-test graph "fixes" a timing race by adding `time.sleep(2)` or `@pytest.mark.flaky(reruns=3)` to pass repeated runs, you update the team's testing skill, add a diff check rejecting added sleeps and retry markers, save that failing test and base commit SHA as a regression eval, and release `v2`.

```mermaid
flowchart TD
    T["Webhook, schedule or manual start"] --> R["Pinned graph release"]
    R --> A["Agent without push credentials"]
    A --> V["Independent checks"]
    V --> G{"Ready to publish?"}
    G -->|Approved or automatic| P["Privileged publisher"]
    G -->|Failed or rejected| F["Fix graph and add eval"]
    F --> R
```

### What this solves

- **No human wait in the SDLC.** Runs start the moment a trigger fires instead of waiting in a queue for an engineer to open a local session and iterate back and forth; humans only intervene at approval gates or when the graph fails.
- **Off individual laptops.** Workflows run centrally on shared team infrastructure, independent of any engineer's machine or local environment.
- **Full team transparency.** Agent sessions, pinned graph releases, connected skills and MCP tools, diffs, and failure-inclusive spend live in one shared place instead of private local terminals.
- **Every miss improves the graph.** On a laptop, it is easier to send one extra chat turn to steer around a flaky skill than to fix the skill. With Kora, failures are never quietly glossed over — every miss upgrades the graph and adds a regression eval.
- **Knowledge stays when people leave.** Operational knowledge *is* the versioned graph in Git (with its checks, skills, and evals). New hires inherit working workflows on Day 1, and nothing breaks when a teammate moves on.

Judge the second product honestly by total human time per accepted change (including building, reviewing, and maintaining the graph), not just token spend.

<h2 align="center"><a name="where-local-coding-agents-still-win"></a>💻 Where local coding agents still win</h2>

Kora does not replace local coding agents (Claude Code, Codex, Cursor, or [Pi](design/architecture.md#provider-choices)). New types of tasks, system design, interactive iteration, ambiguous debugging, unique one-offs, and meeting prep are cheaper, faster, and more natural in a local interactive session. Kora is where repeatable queues graduate once you want them out of human hands.

| Type of work | Tool |
| --- | --- |
| Novel tasks, system design, interactive iteration, meeting prep | Local coding agent (Claude Code, Codex, Cursor, Pi) |
| Fully deterministic jobs | Scripts or existing CI/job runners (never add an agent where deterministic code is reliable) |
| Chatbots, RAG, or prompt playgrounds | LangGraph, Braintrust, or LangSmith |
| Recurring engineering work you want team-owned and off laptops | **Kora** |

<h2 align="center"><a name="what-a-graph-looks-like"></a>🔀 What a graph looks like</h2>

**Start with a working single agent** in [feedback/graph.py](examples/feedback/graph.py). Assign the agent call to a variable and pass the whole input object with `inputs={"data": "$params"}` to avoid `DSL003`.

For a checked Python step, follow the [weekly report](examples/weekly-report/graph.py) and its [schema restrictions](design/graph.md#data-flow). In grouping mode, `feedback_report` requires a `groups` array with each `topic` restricted to `billing` or `delivery` by `enum` or `const`. An unrestricted string or another topic triggers `IR028`. For custom labels, use a standalone agent.

*The example below illustrates the planned DSL.* A flaky CI test triggers a coding agent (`claude`, `codex` or `pi`). The graph wires together versioned skills, MCP servers, independent checks and publishing. The fields follow [`ir.schema.json`](knowledge/specs/ir.schema.json) and the [authoring roadmap](design/evals.md).

```python
from kora import approval, graph, node, publish, trigger
from kora.artifacts import VcsRef

@graph(
    namespace="core",
    repo="git@github.com:acme/app.git",
    rev="main",
    triggers=[trigger.webhook("ci_flake_detected")],
)
def fix_flaky_test() -> None:
    patch = node.agent(
        "fix_flake",
        harness="claude",
        model="claude-opus-5-5",
        skills=["./skills/deterministic-tests"],
        mcp_servers={"ci": {"type": "http", "url": "https://ci.internal/mcp"}},
        prompt="Inspect recent CI failure logs and fix the flake root cause without adding sleeps, retries, or skips.",
        inputs={"flake": "$params"},
        output={"change": VcsRef},
    )
    verify = node.command(
        "verify_flake",
        cmd=["./scripts/verify_deflake.sh"],
        workspace=patch.change,
        protected_paths=["scripts/verify_deflake.sh", "pyproject.toml"],
    )
    gate = approval("approve", channel="inbox", timeout="24h", binds=[patch.change, verify])
    publish("open_pr", change=patch.change, after=gate)
```

1. **Governed harness, skills, and read-only CI MCP — zero push tokens.** Each agent node declares its harness, model, pinned local skills, and allowed MCP servers (repo `.claude`/MCP configs are ignored by default). Here the agent pulls historical CI failure logs via the `ci` MCP server while Kora captures the candidate Git commit (`VcsRef`) with zero push or merge credentials.
2. **Independent deterministic checks.** `./scripts/verify_deflake.sh` stress-runs the target test (for example 50× with randomized order), rejects diffs adding `sleep`, skip, or retry workarounds, and runs the test suite. `protected_paths` pins the verifier and `pyproject.toml` to the base commit so the agent cannot weaken checks or enable global reruns.
3. **Approval locked to exact evidence before publication.** A reviewer inspects the verified diff, check output, and attempt cost; any change to the patch or check hash invalidates approval before the separate privileged publisher opens a PR. Once checks and regression evals prove the graph reliable, drop the `approval` node and point `publish` to `after=verify` to graduate the task class to zero-touch.
4. **Saved failures feed the next version.** Failed runs and rejected outputs keep their inputs, traces, artifacts, and cost, ready for an engineer (or an external coding agent via Kora's MCP server) to turn into a graph fix and regression eval.

<h2 align="center"><a name="how-kora-is-built"></a>🧱 How Kora is built</h2>

These are Kora's architectural guarantees across shipped and target layers (see [Status](#status) for what runs today):

- **Agents reason; independent code verifies.** Keep graphs coarse-grained: let the coding agent own its inner loop, and let independent tests, schema checks, or benchmarks decide success. An agent never declares itself done.
- **Static graph validation and isolated publishing.** Graph definitions are validated statically without executing author Python locally or on the control plane. For Git workflows, untrusted candidate execution and privileged publication run in separate containers with verified termination before sealed artifact transfer ([trust model](design/trust.md)).
- **Fail-closed policy and bounded blast radius.** Repo configs are untrusted by default, policy denials win, unsupported restrictions fail closed, and remote MCP read-only boundaries are enforced by Kora rather than trusting a server's self-reported read-only hint. Bounded concurrency, step timeouts, soft spend thresholds, per-graph service accounts (which never stand in for human approval), and instant default-version rollback keep active runs isolated and new runs reversible.
- **Pin what you control; catch drift in what you don't.** Releases pin the graph definition, checks, and harness/model config today, with planned hash-pinned local skills, MCP tool-manifest drift checks, and candidate-only regression evals on the same engine ([evals design](design/evals.md)).
- **Real cost per accepted change and API parity.** Usage is tracked per attempt across failures and discarded branches (with retries planned) so teams compare coding agents, models, and graph versions by what an accepted fix actually costs. Operational CLI, HTTP API, and MCP endpoints share per-namespace permissions, while in-run coding agents have zero access to Kora's management API, MCP server, or operator credentials.

<h2 align="center"><a name="status"></a>🚧 Status</h2>

- **Works today (local macOS service and team console/API surface):** Static Python graph definitions (including Pydantic schemas), versioned Git releases and instant default-version rollback, local text-only (tool-free) Codex runs (pinned `0.179.0`) with checked built-in Python report steps, branching, two-agent comparison and a [CI triage chain](examples/ci-triage/graph.py), [comparison of saved runs across versions](design/evals.md#compare-saved-runs), [signed local webhooks](design/interfaces.md#receive-a-local-webhook), weekly schedules, failure-inclusive cost accounting, namespace run discovery (`kora runs`) backed by migration `0040`, revision-bound run cancellation preview/apply, artifact and bidirectional lineage reads, per-run draft PR action status and reconciliation, and operational CLI/HTTP/MCP APIs with SQLite and PostgreSQL parity. The web console supports published graph launches, runs and target history, a [read-only map of each run’s pinned graph](design/console.md#following-a-run-on-the-graph) with recorded step and branch outcomes, run/attempt artifact and lineage inspection, cost breakdowns, run cancellation, draft action status, unbound Inbox (v1), optional commit-bound Inbox (v2) session views, and configured HTTPS origins for team OIDC sessions.
- **Verified in installed, scale, and offline/fixture profiles:** Personal macOS installation (`scripts/install_personal.sh`) with live Codex graph creation, report runs, MCP authoring/operating, and restart persistence; 1,000-run bounded-concurrency scale exercise with isolated failure (`tests/measurements/test_independent_runs.py`); PostgreSQL and versioned S3 team storage isolation (`bash deploy/team/check.sh`) and CA-verified HTTPS health in `deploy/team-server`; `runtime.docker` opt-in HTTPS worker registration (`kora worker --runtime docker --docker-config`); installed team Codex wheel checks (`tests/team_authorization/installed_codex.py`); local Claude Code, Codex, and Pi harness conformance checks; ordinary subgraph retries, lineage, cancellation, and recovery; and the local SQLite orders row-equivalence, bound-approval invalidation, and draft-PR reconciliation fixture (`tests/e2e/test_flagship_sql_orders.py`).
- The installed [team console](design/verification.md#team-release-in-chromium) passed Chromium checks on Linux arm64 with SQLite and PostgreSQL. These include launch after rollback, artifact access and [both review queues](design/verification.md#team-inbox-in-chromium). The fixtures use local OIDC replies and a recorded worker. The original commit review check used a dedicated fixture. Stock `kora serve-team` now supports [opt-in reviews](design/architecture.md#opting-in-to-commit-reviews) of existing trusted waits against local bare Git repositories.
- **Remaining before production team rollout:** Independent clean-MacBook and deployed-team teammate walkthroughs, agent-generated Git candidates and sealed Docker candidate-to-publisher transfer on stock `kora serve-team`, native Linux `x86_64` / `seccomp` and live external GitHub/OIDC provider qualification, and [hash-pinned skills, MCP drift checks, and native regression eval execution](design/evals.md).

<h2 align="center"><a name="try-kora"></a>🚀 Try Kora</h2>

### Personal CLI quickstart

On an Apple silicon Mac, start in a trusted checkout with `uv`, [Node 24](web/.node-version), [pnpm](web/package.json) and `realpath` on your `PATH`. Sign in to Codex 0.179.0 with ChatGPT. A run uses your subscription. Use `realpath` to resolve a Homebrew symlink to the native Codex executable. If your `codex` command is a wrapper, use the absolute path of the native binary instead.

The personal `kora api` process must lead its process group (PID = PGID) on each start. For this walkthrough, run the entire parenthesized block in the foreground in an interactive terminal with job control enabled. Keep the service running there.

Its working directory holds `.kora-data`. This walkthrough uses `$base/personal` throughout. The separate verification script uses `$base/feedback` for its own runs. Protect stdout from the first start because it contains the only copy of the CLI and MCP tokens.

```sh
base="$HOME/.local/share/kora"
codex="$(realpath "$(command -v codex)")"
scripts/install_personal.sh "$base/app"
(
  set -euC
  umask 077
  mkdir -m 700 "$base/personal"
  cd "$base/personal"
  KORA_PERSONAL_CODEX="$codex" exec "$base/app/bin/kora" api --port 8000 >credentials
)
```

When the service logs `api.serving_bound`, open a second terminal in the checkout. Keep the private credentials file for restarts. Open the local Console with `kora open` and start your own `graph.py` from the [feedback example](examples/feedback/graph.py).

```sh
base="$HOME/.local/share/kora"
export PATH="$base/app/bin:$PATH" KORA_URL=http://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/personal/credentials")"
kora open
mkdir "$HOME/my-kora-graph" &&
  cp examples/feedback/graph.py "$HOME/my-kora-graph/graph.py" &&
  cd "$HOME/my-kora-graph"
```

In `graph.py`, rename the function from `feedback` to `support_topics`. Edit the prompt to classify missing parcels as delivery issues. Keep the four message IDs and the two allowed topics in the output schema.

**Publishing a new version with `kora deploy` immediately makes it the default for new, unpinned starts.** Save the version IDs so you can [roll back with `kora set-default`](design/interfaces.md#switch-the-default-version). Active runs keep their pinned versions.

```sh
kora compile graph.py --format json >graph.json
kora deploy graph.json
kora launchable-graphs support_topics
kora trigger support_topics --idempotency-key support-topics-001 \
  --param 'M1="My parcel is missing."' --param 'M2="I was charged twice."' \
  --param 'M3="Where is my invoice?"' --param 'M4="My shipment is late."'
kora runs --graph support_topics
```

If you lose the response, check `kora runs` and repeat the same trigger command with `--idempotency-key support-topics-001` and unchanged parameters to recover the original receipt. Use a fresh key for each new run.

Replace `run_ID` with the receipt’s run ID. This example uses `jq` to poll the latest events up to 60 times. It reads the saved output only after success.

```sh
(
  set -eu
  run=run_ID
  for attempt in $(seq 1 60); do
    page=$(kora events "$run" --json)
    state=$(printf '%s\n' "$page" | jq -r '
      first(.items[].kind | select(. == "run.succeeded" or
        . == "run.failed" or . == "run.cancelled")) // "waiting"')
    case "$state" in
      run.succeeded)
        result=$(kora result "$run" --json)
        printf '%s\n' "$result" | jq '.output'
        printf '%s\n' "$result" | jq -e '.output == {
          "M1":"delivery", "M2":"billing", "M3":"billing", "M4":"delivery"}'
        exit 0 ;;
      run.failed|run.cancelled) echo "$run $state" >&2; exit 1 ;;
    esac
    sleep 2
  done
  echo "Stopped waiting for $run. Check kora events $run." >&2
  exit 1
)
```

`run.succeeded` means execution completed. The final `jq -e` check compares the answer with four expected labels outside Kora. A mismatch prints `false` and exits with a nonzero status, even for a successful run.

Even if a run fails or is cancelled, check `kora events run_ID` for the cause and `kora cost run_ID` for recorded usage. Keep a local copy of inputs over 16 KiB if you need to compare individual records later. The [input preview](design/interfaces.md#inspect-run-inputs) omits oversized inputs.

### Open the console from automation

For browser automation, send `POST /api/v1/auth/login-links` to `$KORA_URL` with `Authorization: Bearer $KORA_TOKEN`, `Content-Type: application/json` and the exact body `{"destination":"session"}`. For a specific run, use `{"namespace":"default","run_id":"run_01J00000000000000000000000"}` with your run ID instead. Open the single-use `url` from the 201 response on the same origin. Keep the link and token out of logs.

### Receive a signed webhook locally

After publishing `support_topics`, stop the HTTP service. Use a trusted certificate for `127.0.0.1` and its matching private key. Restart in the same working directory with all HTTPS settings and a separate private directory for webhook keys. Replace the certificate paths below. Each restart writes stdout to a new private file and preserves the original `credentials` file.

```sh
(
  set -eu
  umask 077
  mkdir -p -m 700 "$base/webhook-keys"
  cd "$base/personal"
  output="$(mktemp ./startup.XXXXXX)"
  KORA_PERSONAL_CODEX="$codex" KORA_API_CONSOLE=1 \
    KORA_API_HTTPS_ORIGIN=https://127.0.0.1:8000 \
    KORA_API_TLS_CERT_FILE=/path/to/cert.pem KORA_API_TLS_KEY_FILE=/path/to/key.pem \
    KORA_API_WEBHOOK_SECRETS="$base/webhook-keys" \
    exec "$base/app/bin/kora" api --port 8000 >"$output"
)
```

In the second terminal keep `KORA_TOKEN` and `KORA_NAMESPACE`. For a private CA, first export `KORA_CA_BUNDLE` with the path to the issuing CA file. The browser verifies the certificate independently.

Create a binding and provision its [signing key](design/trust.md#webhook-permissions) once. This example uses Python 3.9 or newer and refuses to overwrite an existing key.

```sh
export KORA_URL=https://127.0.0.1:8000
binding=$(kora webhook set support_topics orders --json | jq -er '.items[0].binding_id') &&
  key="$base/webhook-keys/WEBHOOK_$binding" &&
  (umask 077; python3 - "$key" <<'PY'
import base64, secrets, sys

with open(sys.argv[1], "xb") as file:
    file.write(b"whsec_" + base64.b64encode(secrets.token_bytes(32)))
PY
)
```

Send a [signed delivery](design/interfaces.md#receive-a-local-webhook) from the same terminal. The sender signs the exact bytes it posts and uses no bearer token.

```sh
python3 - "$key" <<'PY'
import base64, hmac, http.client, os, ssl, sys, time
from pathlib import Path

key = base64.b64decode(Path(sys.argv[1]).read_bytes().removeprefix(b"whsec_"))
body = b'{"M1":"Missing parcel","M2":"Double charge","M3":"Invoice?","M4":"Late shipment"}'
delivery = "orders-001"
stamp = str(int(time.time()))
signed = f"{delivery}.{stamp}.".encode() + body
signature = base64.b64encode(hmac.digest(key, signed, "sha256")).decode()
tls = ssl.create_default_context(cafile=os.getenv("KORA_CA_BUNDLE"))
client = http.client.HTTPSConnection("127.0.0.1", 8000, context=tls, timeout=10)
client.request("POST", "/api/v1/hooks/default/support_topics/orders", body, {
    "Content-Type": "application/json", "webhook-id": delivery,
    "webhook-timestamp": stamp, "webhook-signature": "v1," + signature,
})
response = client.getresponse()
print(response.status, response.read().decode())
client.close()
PY
```

A new run returns 201. Repeat the sender block with the same delivery ID and body to replay it. The 200 receipt can still say `pending` after completion. Check `kora events run_ID` for the current state and `kora result run_ID` after success. Change the delivery ID for new work. Use `kora webhook pause support_topics orders` to block deliveries and retries, then `kora webhook resume support_topics orders` to accept them again.

### More examples

- [Run a local Codex workflow on macOS](design/verification.md#run-the-feedback-graph-on-a-mac) (or explore [`examples/weekly-report/graph.py`](examples/weekly-report/graph.py) and [`examples/match-request/graph.py`](examples/match-request/graph.py)) and inspect saved outputs and usage with `kora result run_ID --json` after restart.
- [Compare two agents’ ticket matches](examples/compare-matches/graph.py) by cause and symptom.
- [Publish a reviewed Git commit](design/interfaces.md#publish-a-graph-from-git) as a versioned graph release, and [switch the default version](design/interfaces.md#switch-the-default-version) to roll back future starts while active runs keep their pinned release.
- [Check isolated team storage on Linux](design/verification.md#isolated-team-storage-on-linux) with `bash deploy/team/check.sh` against PostgreSQL and a versioned S3 bucket.

<hr>

<p align="center">
  <a href="design/README.md">Engineering design</a> ·
  <a href="design/evals.md">Capabilities, evals and authoring</a> ·
  <a href="LICENSE">Apache License 2.0</a>
</p>

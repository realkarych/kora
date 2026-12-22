# kora

**Your team's second product is the workflow graph that runs your recurring engineering work.**

On teams where coding agents already write most PRs, thousands of skills and MCP servers sprawl across the organization with little visibility into who uses what. Delivery still waits on people: someone has to notice a ticket, open Claude Code or Codex, pass context, steer around a flaky skill for extra turns, babysit checks, and merge. Skills improve slowly through a small group of volunteers.

Kora is a self-hosted orchestrator for recurring agent work. Alongside its main product, a team owns a **second product** — versioned workflow **graphs** in Git that take over repeatable classes of work: fixing flaky CI tests, breaking CVE upgrades, stale feature-flag cleanup, and support toil tickets.

> **Pre-alpha.** Today Kora runs local text-only Codex workflows on macOS with versioned releases, checked built-in Python report steps, branching, weekly schedules, signed local webhooks, cost tracking, and operational CLI/HTTP/MCP APIs. Full Git PR execution, Docker worker isolation, pinned skills, MCP drift checks, and regression evals are in active development. See [Status](#status).

## How the operating model works

This is Kora's target team operating model (see [Status](#status) for what runs today):

1. **Declare the boundary.** Move a repeatable class of work off personal laptops and into a Kora graph triggered by webhooks, schedules, manual runs, or planned event sensors.
2. **Graduate autonomy with evidence.** Start with human approval locked to the verified diff and check hashes. As independent checks and regression evals prove the graph reliable, graduate that task class to zero-touch so engineers step in only on exceptions. If a release or upstream model regresses, switch the default version back immediately or put approval back in front.
3. **Treat every failure as a bug in the graph.** If an urgent ticket needs an answer now, unblock it. Then fix the missed run in normal team triage with a lightweight bug-fix PR (not a 2-hour meeting): add a node, tighten a deterministic check, improve a skill, wire a new MCP server or trigger, save a regression test, and ship a new graph version.

For example, if `v1` of a flaky-test graph "fixes" a timing race by adding `time.sleep(2)` or `@pytest.mark.flaky(reruns=3)` to pass repeated runs, you update the team's testing skill, add a diff check rejecting added sleeps and retry markers, save that failing test and base commit SHA as a regression eval, and release `v2`.

```mermaid
flowchart LR
    T["Trigger: webhook, schedule, manual"] --> R["Pinned graph release"]
    subgraph Candidate["Untrusted candidate (no push/merge creds)"]
        A["Coding agent"] --> V["Independent deterministic checks"]
    end
    R --> A
    V --> G{"Approval or zero-touch gate"}
    subgraph Publisher["Privileged publisher"]
        P["Publish (PR or merge)"]
    end
    G --> P
    A -. "Failure / timeout" .-> F["Bug-fix PR: graph, check, skill, MCP + eval"]
    V -. "Failed check" .-> F
    G -. "Rejected / expired" .-> F
    F --> E["Eval suite & release gate in Git"]
    E --> R
```

### What this solves

- **No human wait in the SDLC.** Runs start the moment a trigger fires instead of waiting in a queue for an engineer to open a local session and iterate back and forth; humans only intervene at approval gates or when the graph fails.
- **Off individual laptops.** Workflows run centrally on shared team infrastructure, independent of any engineer's machine or local environment.
- **Full team transparency.** Agent sessions, pinned graph releases, connected skills and MCP tools, diffs, and failure-inclusive spend live in one shared place instead of private local terminals.
- **Every miss improves the graph.** On a laptop, it is easier to send one extra chat turn to steer around a flaky skill than to fix the skill. With Kora, failures are never quietly glossed over — every miss upgrades the graph and adds a regression eval.
- **Knowledge stays when people leave.** Operational knowledge *is* the versioned graph in Git (with its checks, skills, and evals). New hires inherit working workflows on Day 1, and nothing breaks when a teammate moves on.

Judge the second product honestly by total human time per accepted change (including building, reviewing, and maintaining the graph), not just token spend.

## Where local coding agents still win

Kora does not replace local coding agents (Claude Code, Codex, Cursor, or [Pi](design/architecture.md#provider-choices)). New types of tasks, system design, interactive iteration, ambiguous debugging, unique one-offs, and meeting prep are cheaper, faster, and more natural in a local interactive session. Kora is where repeatable queues graduate once you want them out of human hands.

| Type of work | Tool |
| --- | --- |
| Novel tasks, system design, interactive iteration, meeting prep | Local coding agent (Claude Code, Codex, Cursor, Pi) |
| Fully deterministic jobs | Scripts or existing CI/job runners (never add an agent where deterministic code is reliable) |
| Chatbots, RAG, or prompt playgrounds | LangGraph, Braintrust, or LangSmith |
| Recurring engineering work you want team-owned and off laptops | **Kora** |

## What a graph looks like

Illustrative target DSL for repairing a flaky CI test, showing how a graph wires a coding-agent harness (`claude`, `codex`, or `pi`), versioned skills, MCP servers, independent checks, and publishing (fields follow [`ir.schema.json`](knowledge/specs/ir.schema.json) and the [authoring roadmap](design/evals.md)). For workflows you can run locally today, see [`examples/weekly-report/graph.py`](examples/weekly-report/graph.py) and [`examples/match-request/graph.py`](examples/match-request/graph.py).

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

## How Kora is built

These are Kora's architectural guarantees across shipped and target layers (see [Status](#status) for what runs today):

- **Agents reason; independent code verifies.** Keep graphs coarse-grained: let the coding agent own its inner loop, and let independent tests, schema checks, or benchmarks decide success. An agent never declares itself done.
- **Static graph validation and isolated publishing.** Graph definitions are validated statically without executing author Python locally or on the control plane. For Git workflows, untrusted candidate execution and privileged publication run in separate containers with verified termination before sealed artifact transfer ([trust model](design/trust.md)).
- **Fail-closed policy and bounded blast radius.** Repo configs are untrusted by default, policy denials win, unsupported restrictions fail closed, and remote MCP read-only boundaries are enforced by Kora rather than trusting a server's self-reported read-only hint. Bounded concurrency, step timeouts, soft spend thresholds, per-graph service accounts (which never stand in for human approval), and instant default-version rollback keep active runs isolated and new runs reversible.
- **Pin what you control; catch drift in what you don't.** Releases pin the graph definition, checks, and harness/model config today, with planned hash-pinned local skills, MCP tool-manifest drift checks, and candidate-only regression evals on the same engine ([evals design](design/evals.md)).
- **Real cost per accepted change and API parity.** Usage is tracked per attempt across failures and discarded branches (with retries planned) so teams compare coding agents, models, and graph versions by what an accepted fix actually costs. Operational CLI, HTTP API, and MCP endpoints share per-namespace permissions, while in-run coding agents have zero access to Kora's management API, MCP server, or operator credentials.

## Status

- **Works today (local macOS service and team console/API surface):** Static Python graph definitions (including Pydantic schemas), versioned Git releases and instant default-version rollback, local text-only (tool-free) Codex runs (pinned `0.179.0`) with checked built-in Python report steps, branching and two-agent comparison, [signed local webhooks](design/interfaces.md#receive-a-local-webhook), weekly schedules, failure-inclusive cost accounting, namespace run discovery (`kora runs`) backed by migration `0040`, revision-bound run cancellation preview/apply, artifact and bidirectional lineage reads, per-run draft PR action status and reconciliation, and operational CLI/HTTP/MCP APIs with SQLite and PostgreSQL parity. The web console supports published graph launches, runs and target history, run/attempt artifact and lineage inspection, cost breakdowns, run cancellation, draft action status, unbound Inbox (v1), optional commit-bound Inbox (v2) session views, and configured HTTPS origins for team OIDC sessions.
- **Verified in installed, scale, and offline/fixture profiles:** Personal macOS installation (`scripts/install_personal.sh`) with live Codex graph creation, report runs, MCP authoring/operating, and restart persistence; 1,000-run bounded-concurrency scale exercise with isolated failure (`tests/measurements/test_independent_runs.py`); PostgreSQL and versioned S3 team storage isolation (`bash deploy/team/check.sh`) and CA-verified HTTPS health in `deploy/team-server`; `runtime.docker` opt-in HTTPS worker registration (`kora worker --runtime docker --docker-config`); installed team Codex wheel checks (`tests/team_authorization/installed_codex.py`); local Claude Code, Codex, and Pi harness conformance checks; ordinary subgraph retries, lineage, cancellation, and recovery; and the local SQLite orders row-equivalence, bound-approval invalidation, and draft-PR reconciliation fixture (`tests/e2e/test_flagship_sql_orders.py`).
- The installed [team console](design/verification.md#team-release-in-chromium) passed Chromium checks on Linux arm64 with SQLite and PostgreSQL. These include launch after rollback, artifact access and [both review queues](design/verification.md#team-inbox-in-chromium). The fixtures use local OIDC replies and a recorded worker. Only the dedicated fixture mounts the commit-bound queue.
- **Remaining before production team rollout:** Independent clean-MacBook and deployed-team teammate walkthroughs, mounting commit-bound Inbox and sealed Docker candidate-to-publisher transfer on stock `kora serve-team`, native Linux `x86_64` / `seccomp` and live external GitHub/OIDC provider qualification, and [hash-pinned skills, MCP drift checks, and native regression evals](design/evals.md).

## Try Kora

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

Replace `run_ID` with the ID from the trigger receipt. Check `kora events run_ID` until the run finishes. After `run.succeeded`, use `kora result run_ID --json` to check that M1 and M4 are `delivery` and M2 and M3 are `billing`.

Even if a run fails or is cancelled, check `kora events run_ID` for the cause and `kora cost run_ID` for recorded usage. Keep a local copy of inputs over 16 KiB if you need to compare individual records later. The [input preview](design/interfaces.md#inspect-run-inputs) omits oversized inputs.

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

In the second terminal keep `KORA_TOKEN` and `KORA_NAMESPACE`. Set `KORA_URL=https://127.0.0.1:8000` and export it. For a private CA, also export `KORA_CA_BUNDLE` with the path to the issuing CA file. The browser verifies the certificate independently.

1. Run `kora webhook set support_topics orders`. Use the returned binding ID to create `$base/webhook-keys/WEBHOOK_<binding_id>` with mode `0600`. Provision the [same private key](design/trust.md#webhook-permissions) to the sender.
2. Send the four message parameters as one [signed JSON delivery](design/interfaces.md#receive-a-local-webhook) to `https://127.0.0.1:8000/api/v1/hooks/default/support_topics/orders`. Check the receipt and inspect the run with `kora events run_ID`.
3. After the first delivery succeeds, try `kora webhook pause support_topics orders`. Pausing blocks new deliveries and retries. Use `kora webhook resume support_topics orders` to accept them again.

### More examples

- [Run a local Codex workflow on macOS](design/verification.md#run-the-feedback-graph-on-a-mac) (or explore [`examples/weekly-report/graph.py`](examples/weekly-report/graph.py) and [`examples/match-request/graph.py`](examples/match-request/graph.py)) and inspect saved outputs and usage with `kora result run_ID --json` after restart.
- [Compare two agents’ ticket matches](examples/compare-matches/graph.py) by cause and symptom.
- [Publish a reviewed Git commit](design/interfaces.md#publish-a-graph-from-git) as a versioned graph release, and [switch the default version](design/interfaces.md#switch-the-default-version) to roll back future starts while active runs keep their pinned release.
- [Check isolated team storage on Linux](design/verification.md#isolated-team-storage-on-linux) with `bash deploy/team/check.sh` against PostgreSQL and a versioned S3 bucket.

[Engineering design](design/README.md) · [Capabilities, evals and authoring](design/evals.md) · [Apache License 2.0](LICENSE)

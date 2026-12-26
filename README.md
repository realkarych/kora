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
  <a href="https://realkarych.github.io/kora/"><b>Documentation</b></a> ·
  <a href="https://realkarych.github.io/kora/ru/" lang="ru">По-русски</a> ·
  <a href="#install-kora"><b>Install</b></a> ·
  <a href="#personal-cli-quickstart">Quickstart</a> ·
  <a href="#what-a-graph-looks-like">Graph</a> ·
  <a href="#status">Status</a> ·
  <a href="design/README.md">Design</a>
</p>

<hr>

Even when coding agents write most PRs, someone still has to spot the ticket, open a session, pass in context, steer around a flaky skill, watch the checks and merge. As skills and MCP servers spread across a team, it gets harder to see which ones people use and who can fix them.

With Kora, the team keeps its **workflow graphs in Git** alongside the product it builds. Each graph takes on a recurring job, from fixing flaky CI tests and handling breaking security upgrades to removing stale feature flags and triaging support tickets.

> **Pre-alpha.** Today you can run *text-only Codex and Pi workflows on macOS* with versioned releases, checked built-in Python report steps, branching, weekly schedules, signed local webhooks, cost tracking and CLI, HTTP and MCP APIs. You can [compare saved outputs across graph versions](design/interfaces.md#compare-saved-outputs). Full Git PR execution, Docker worker isolation, pinned skills, MCP drift checks and native regression eval execution are [in development](#status).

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
- **Fail-closed policy and bounded blast radius.** Repo configs are untrusted by default, policy denials win, unsupported restrictions fail closed, and remote MCP read-only boundaries are enforced by Kora rather than trusting a server's self-reported read-only hint. Bounded concurrency, step timeouts, per-graph service accounts (which never stand in for human approval), and instant default-version rollback keep active runs isolated and new runs reversible. Soft spend thresholds are planned. Personal deployments reject USD budgets.
- **Pin what you control; catch drift in what you don't.** Releases pin the graph definition, checks, and harness/model config today, with planned hash-pinned local skills, MCP tool-manifest drift checks, and candidate-only regression evals on the same engine ([evals design](design/evals.md)).
- **Real cost per accepted change and API parity.** Usage is tracked per attempt across failures, [personal step retries](#retries-and-cost) and discarded branches so teams can compare coding agents, models and graph versions. Operational CLI, HTTP API, and MCP endpoints share per-namespace permissions, while in-run coding agents have zero access to Kora's management API, MCP server, or operator credentials.

<h2 align="center"><a name="status"></a>🚧 Status</h2>

- **Works today (local macOS service and team console/API surface):** Static Python graph definitions (including Pydantic schemas), versioned Git releases and instant default-version rollback, local text-only (tool-free) runs with Codex `0.179.0` or Pi `1.10.0` with checked built-in Python report steps, branching, two-agent comparison and a [CI triage chain](examples/ci-triage/graph.py), [comparison of saved runs across versions](design/evals.md#compare-saved-runs), [signed local webhooks](design/interfaces.md#receive-a-local-webhook), weekly schedules, failure-inclusive cost accounting, namespace run discovery (`kora runs`) backed by migration `0040`, revision-bound run cancellation preview/apply, artifact and bidirectional lineage reads, per-run draft PR action status and reconciliation, and operational CLI/HTTP/MCP APIs with SQLite and PostgreSQL parity. The web console supports published graph launches, runs and target history, a [read-only map of each run’s pinned graph](design/console.md#following-a-run-on-the-graph) with recorded step and branch outcomes, run/attempt artifact and lineage inspection, cost breakdowns, run cancellation, draft action status, unbound Inbox (v1), optional commit-bound Inbox (v2) session views, and configured HTTPS origins for team OIDC sessions.
- **Verified in installed, scale, and offline/fixture profiles:** Personal macOS installation (`scripts/install_personal.sh`) with live Codex and Pi graph creation, report runs, MCP authoring/operating, and restart persistence; 1,000-run bounded-concurrency scale exercise with isolated failure (`tests/measurements/test_independent_runs.py`); PostgreSQL and versioned S3 team storage isolation (`bash deploy/team/check.sh`) and CA-verified HTTPS health in `deploy/team-server`; `runtime.docker` opt-in HTTPS worker registration (`kora worker --runtime docker --docker-config`) and [offline Docker sessions on Linux](design/verification.md#docker-team-execution-on-linux); [installed Codex and Pi team checks](design/verification.md#installed-team-agents-with-local-responses); local Claude Code, Codex, and Pi harness conformance checks; ordinary subgraph retries, lineage, cancellation, and recovery; and the local SQLite orders row-equivalence, bound-approval invalidation, and draft-PR reconciliation fixture (`tests/e2e/test_flagship_sql_orders.py`).
- The installed [team console](design/verification.md#team-release-in-chromium) passed Chromium checks on Linux arm64 with SQLite and PostgreSQL. These include launch after rollback, artifact access and [both review queues](design/verification.md#team-inbox-in-chromium). The fixtures use local OIDC replies and a recorded worker. The original commit review check used a dedicated fixture. Stock `kora serve-team` now supports [opt-in reviews](design/architecture.md#opting-in-to-commit-reviews) of existing trusted waits against local bare Git repositories.
- On a local team stand, the installation owner can [protect one published graph](design/interfaces.md#stage-a-team-release-candidate) while Editors register immutable prompt candidates. Registration leaves the working release in place. The [offline support-topic stand](examples/support-topic/evals/README.md) runs fresh pairs and lets a teammate investigate regressions, reject a candidate, release it or restore the previous default. A passing topic-only pair can also open [one synthetic A/B queue](design/experiments.md) with blind labeling. This exercise uses only recorded staging data.
- **Remaining before production team rollout:** Independent clean-MacBook and deployed-team teammate walkthroughs, agent-generated Git candidates and sealed Docker candidate-to-publisher transfer on stock `kora serve-team`, native Linux `x86_64` / `seccomp` and live external GitHub/OIDC provider qualification, and [hash-pinned skills, MCP drift checks, and general regression eval execution](design/evals.md).

<h2 align="center"><a name="try-kora"></a>🚀 Try Kora</h2>

### Install Kora

Check [GitHub Releases](https://github.com/realkarych/kora/releases) for the first published build. Until then, [install from a trusted checkout](#install-from-a-trusted-checkout). Packages include the CLI, Python, native SQLite and the web console. Choose macOS or Linux on arm64 or x86_64. Running personal agents requires an Apple silicon Mac.

For Homebrew on macOS or Linux, run

```sh
brew tap realkarych/tap
brew install realkarych/tap/kora
kora --version
```

On Debian or Ubuntu, [add the signed Kora APT source](design/releases.md#apt) once and run `sudo apt install kora`. You can also [verify and unpack a standalone archive](design/releases.md#standalone-archives). Run `kora update` to check the latest public version and see upgrade instructions.

On Apple silicon, start with a preview. It needs no sign-in and sends no prompts.

```sh
kora demo
kora setup
kora doctor --personal
```

`setup` finds a native Codex 0.179.0 executable and starts or reuses a private service. Use `kora setup --pi` for Pi 1.10.0. If the selected binary is missing, run `kora install-agent codex` or `kora install-agent pi`, follow the printed sign-in command and repeat setup. Kora leaves your existing agent installations alone.

After signing in, `kora demo --run` deploys the bundled feedback graph and sends the four preview messages through your ChatGPT subscription. Check the returned labels and use `kora open` to inspect runs. Repeating the demo with the same key recovers the same run. Use `kora down` to stop the service and retain its data.

Maintainers can [bump the Kora version and qualify a release](design/releases.md#release-cycle) independently of graph versions.

### Personal CLI quickstart

[Install Kora](https://realkarych.github.io/kora/install/) and [write your first graph](https://realkarych.github.io/kora/first-graph/). The [Python DSL reference](https://realkarych.github.io/kora/dsl/) covers schemas, steps, branches and retries.

With Kora installed and the [feedback example](examples/feedback/graph.py) saved as `graph.py`, run these two commands on an Apple silicon Mac. Sign in to Codex 0.179.0 with ChatGPT first. Each new run uses your subscription. `kora run graph.py` compiles and deploys the graph automatically. You can skip a separate `kora deploy` step.

```sh
kora up
kora run graph.py --idempotency-key feedback-001 \
  --param 'M1="My parcel is missing."' --param 'M2="I was charged twice."' \
  --param 'M3="Where is my invoice?"' --param 'M4="My shipment is late."'
```

Check the saved answer against the four messages. Expect `delivery` for M1 and M4 and `billing` for M2 and M3. A successful run means execution finished and the answer passed the output schema. You still need to check whether the labels are correct. Add `--json` to include the run ID, pinned version and usage alongside `output`.

**Find the saved answer again.** Plain output shows only the labels. With the service running, list the runs and replace `run_ID` with the ID of your run. These reads start no new work. If you chose a different state directory, use that path below.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora runs --graph feedback
kora result run_ID --json
```

To use **Pi with ChatGPT**, [install the pinned native Pi 1.10.0 executable](design/verification.md#pi-with-a-chatgpt-subscription). Sign in once with `pi auth login openai-codex`. Set `harness="pi"` on every agent in your copy of the graph. Start with `kora up --pi` and use the same `kora run` command with a fresh idempotency key. Use `kora down` before changing harnesses or give each service a separate `--state-dir` and port.

If startup fails, inspect the private `service.log` in the selected state directory before retrying. The next start replaces it. For an outdated database, stop writers and follow the [backup and upgrade instructions](design/data.md#personal-sqlite-backups-and-upgrades).

`kora up` starts or reuses a private loopback service. It checks the versioned personal installation before `PATH`. If your command is a wrapper, pass the absolute native path with `--codex` or set `KORA_PERSONAL_CODEX`. Use `--port 0` to let the OS choose a free port. **Stop the service with `kora down`.** It keeps the database and the original CLI and MCP credentials in `$HOME/.local/share/kora/personal` by default. Keep this directory private and review [backup limits](design/data.md#personal-sqlite-backups-and-upgrades) before moving or restoring files.

`kora run` statically compiles Python without executing it, or reads JSON or YAML. It deploys the graph and starts that exact version. **Publishing a new version with `run` or `deploy` makes it the default for future unpinned starts.** Reusing an existing version preserves the current default. You can [switch the default back](design/interfaces.md#switch-the-default-version).

- If a required input is missing, correct it and reuse the same idempotency key. An `API003` refusal leaves the key available. If you lose the response after acceptance, retry with the same key, graph and inputs. Choose a new key for new work.
- `run`, `trigger --wait` and `result --wait` wait up to 120 seconds by default. Set `--timeout` to 1–600 seconds. A timeout or Ctrl-C stops waiting and leaves the run active. Follow the printed `kora events` or `kora result --wait` command with its namespace and state directory. After acceptance, interrupting `run` or `trigger --wait` with `--json` prints the original receipt on stdout and exits with status 130. Use its run ID and the namespace from stderr. Select the same service with `KORA_STATE_DIR` or `--state-dir`.
- Explicit `KORA_URL` and `KORA_TOKEN` take precedence together. For personal use, leave both unset. The default directory works automatically with `setup`, `up`, `down`, `demo`, `run`, `deploy`, `runs`, `result`, `open` and `doctor --personal`. Set `KORA_STATE_DIR` to select a different directory or use other operations such as `events`, `trace` and `cost`.

#### Install from a trusted checkout

Use `uv`, [Node 24](web/.node-version) and [pnpm](web/package.json). Install into a new prefix, then run the two commands above from the example directory.

```sh
base="$HOME/.local/share/kora"
scripts/install_personal.sh "$base/app"
export PATH="$base/app/bin:$PATH"
cd examples/feedback
```

`kora doctor` checks prerequisites for a configured database and local runner, including `runner.json` under `--state-root`. Use `kora doctor --personal` for the installed personal runtime, native harness and service. Neither command checks your sign-in.

#### Inspect a personal run

With `KORA_STATE_DIR` set as above, use `kora open` to browse runs in the console.

The Runs view and `kora runs --target` filter on target keys recorded by team workflows. Personal runs have no target key. Use the graph or status filter instead. Even after failure or cancellation, check `kora events run_ID` for the cause and `kora cost run_ID` for recorded usage. Keep a local copy of inputs over 16 KiB for later comparison. The [input preview](design/interfaces.md#inspect-run-inputs) omits oversized inputs.

Use `kora trace run_ID` to see which step failed, which evidence is available and any validation diagnosis. To check the rendered prompt for a particular attempt, copy its `att_` ID from `kora events run_ID` and run `kora trace run_ID --attempt att_ID --view prompt`. Treat prompts and resolved inputs as private. See [attempt traces](design/interfaces.md#inspect-an-attempt-trace) for permissions and pagination.

For a writing workflow, give the writer and reviewer the same explicit acceptance criteria. Suppose the brief requires “CSV is the only export format. You have 7 days to download your export.” Check the final text in `kora result run_ID --json` against **both** requirements. “Download your CSV within 7 days” leaves the format restriction implicit. If your graph returns `approved: false`, hold publication even when the run succeeded.

#### Retries and cost

Personal steps default to one attempt. To allow one automatic retry, add `retry={"max_attempts": 2}` to the `triage` agent in the feedback graph. The [step policy](design/graph.md#retry-a-step-or-repeat-a-check) allows 1–3 total attempts on eligible agents and built-in `op=` steps. Keep the fixed `cmd=` feedback report on one attempt.

By default, extra attempts cover `attempt_failed`, `artifact_invalid`, `timeout` and `harness_error`. A `provider_limited` failure stops the step. To retry only invalid answers, use `retry={"max_attempts": 2, "retry_on": ["artifact_invalid"]}`. An answer that passes the schema but gets a label wrong will not trigger this retry.

An eligible failure repeats just that step with the same inputs once Kora verifies shutdown. A retry can consume more subscription usage. Replaying the original request with its key returns the same run even after retries run out. Look for `attempt.failed` followed by `node.queued` with a new attempt ID for that step in `kora events run_ID --json`.

Use `kora cost run_ID --json` for [recorded usage](design/data.md#cost-of-one-useful-result) across attempts, including failed and cancelled work. Result usage covers successful attempts. Missing usage stays unknown and subscription usage has no USD estimate. Personal deployment rejects `runtime.limits.budget_usd` (`API003` / `IR028`). An attempt limit bounds the number of tries and provides no dollar cap.

#### Manual service and deployment

To manage a foreground service yourself, use a separate private directory. Run the parenthesized block in an interactive terminal with job control so `kora api` leads its process group (PID = PGID). Protect first-start stdout, which contains the only copy of the CLI and MCP credentials. Keep the file for restarts.

```sh
base="$HOME/.local/share/kora"
codex="$(realpath "$(command -v codex)")"
(
  set -euC
  umask 077
  mkdir -m 700 "$base/manual"
  cd "$base/manual"
  KORA_PERSONAL_CODEX="$codex" exec "$base/app/bin/kora" api --port 8000 >credentials
)
```

When the service logs `api.serving_bound`, open a second terminal in the checkout. The following commands copy the feedback graph and rename its function to `support_topics` while keeping its input and output schemas. Use `kora deploy graph.py` directly or inspect the compiled JSON before deployment as shown here.

```sh
base="$HOME/.local/share/kora"
export PATH="$base/app/bin:$PATH" KORA_URL=http://127.0.0.1:8000 KORA_NAMESPACE=default
export KORA_TOKEN="$(sed -n 's/^KORA_TOKEN=//p' "$base/manual/credentials")"
mkdir "$HOME/my-kora-graph" &&
  sed 's/^def feedback(/def support_topics(/' examples/feedback/graph.py >"$HOME/my-kora-graph/graph.py" &&
  cd "$HOME/my-kora-graph"
kora compile graph.py --format json >graph.json
kora deploy graph.json
kora launchable-graphs support_topics
kora trigger support_topics --wait --idempotency-key support-topics-001 \
  --param 'M1="My parcel is missing."' --param 'M2="I was charged twice."' \
  --param 'M3="Where is my invoice?"' --param 'M4="My shipment is late."'
```

Omit `--wait` to get the start receipt immediately. Stop a foreground `kora api` with Ctrl-C.

### Python SDK quickstart

With the [manual service](#manual-service-and-deployment) running, use the second terminal where you exported `KORA_URL`, `KORA_TOKEN` and `KORA_NAMESPACE`. Run `kora runs` and `kora events run_ID` to find a run and a physical attempt. Replace `run_ID` and `att_ID` below with those full IDs. The installed Python environment includes the async client.

```sh
"$base/app/bin/python" - run_ID att_ID <<'PYTHON'
import asyncio
import os
import sys

from kora.client import KoraClient


async def main() -> None:
    namespace = os.environ["KORA_NAMESPACE"]
    async with KoraClient(os.environ["KORA_URL"], os.environ["KORA_TOKEN"]) as client:
        trace = await client.attempt_trace(namespace, sys.argv[1], sys.argv[2])
        print(trace.response.node_path, trace.response.status)
        if trace.response.view == "outline":
            for name, section in trace.response.sections.items():
                print(name, section.availability)


asyncio.run(main())
PYTHON
```

The client closes its connections on exit. Use `.response` for typed fields or `.document` for the returned JSON object. Reading even the outline requires transcript access. The [interface guide](design/interfaces.md#inspect-an-attempt-trace) describes each view.

### Gate a release on saved runs

Save the [comparison request](design/evals.md#compare-saved-runs) for two versions of `weekly_report` as `comparison.json`. A completed comparison exits successfully even when cases regress. Use `jq -e` in CI to fail on any regression or incomplete case.

```sh
kora eval compare weekly_report --namespace default --json <comparison.json >report.json &&
  jq -e '.counts.regressed == 0 and .counts.incomplete == 0' report.json
```

### Open the console from automation

For browser automation, send `POST /api/v1/auth/login-links` to `$KORA_URL` with `Authorization: Bearer $KORA_TOKEN`, `Content-Type: application/json` and the exact body `{"destination":"session"}`. For a specific run, use `{"namespace":"default","run_id":"run_01J00000000000000000000000"}` with your run ID instead. Open the single-use `url` from the 201 response on the same origin. Keep the link and token out of logs.

### Receive a signed webhook locally

After publishing `support_topics`, stop the HTTP service. Use a trusted certificate for `127.0.0.1` and its matching private key. Restart in the same working directory with all HTTPS settings and a separate private directory for webhook keys. Replace the certificate paths below. Each restart writes stdout to a new private file and preserves the original `credentials` file.

```sh
(
  set -eu
  umask 077
  mkdir -p -m 700 "$base/webhook-keys"
  cd "$base/manual"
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

A signing key authorizes submission only. For a graph schema rejection, a webhook `API003` omits field details because the sender lacks namespace read access. Inspect the schema with an authorized `kora launchable-graphs support_topics` session.

A new run returns 201. Repeat the sender block with the same delivery ID and body to replay it. The 200 receipt can still say `pending` after completion. Check `kora events run_ID` for the current state and `kora result run_ID` after success. Change the delivery ID for new work. Use `kora webhook pause support_topics orders` to block deliveries and retries, then `kora webhook resume support_topics orders` to accept them again.

### More examples

- [Run a local Codex or Pi workflow on macOS](design/verification.md#run-the-feedback-graph-on-a-mac) (or explore [`examples/weekly-report/graph.py`](examples/weekly-report/graph.py) and [`examples/match-request/graph.py`](examples/match-request/graph.py)) and inspect saved outputs and usage with `kora result run_ID --json` after restart.
- [Compare two agents’ ticket matches](examples/compare-matches/graph.py) by cause and symptom, or [intersect three lists and check record keys](examples/compare-matches/README.md) with built-in operations. The stock personal worker runs one step at a time.
- [Publish a reviewed Git commit](design/interfaces.md#publish-a-graph-from-git) as a versioned graph release, and [switch the default version](design/interfaces.md#switch-the-default-version) to roll back future starts while active runs keep their pinned release.
- [Check isolated team storage on Linux](design/verification.md#isolated-team-storage-on-linux) with `bash deploy/team/check.sh` against PostgreSQL and a versioned S3 bucket.

<hr>

<p align="center">
  <a href="design/README.md">Engineering design</a> ·
  <a href="design/evals.md">Capabilities, evals and authoring</a> ·
  <a href="LICENSE">Apache License 2.0</a>
</p>

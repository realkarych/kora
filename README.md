# kora

**Run recurring coding-agent workflows as versioned, verified team software.**

Kora is a self-hosted orchestrator for teams that already use CLI coding agents (such as Claude Code and Codex) daily. Define a workflow in Python combining coding-agent steps, deterministic checks, and human approvals. Run it on your infrastructure, track the real cost of accepted changes, and evolve workflows through Git and regression evals.

> **Pre-alpha.** Today Kora compiles Python graphs into static IR, runs local tool-free Codex workflows with checked report steps, tracks attempt costs, and exposes CLI/HTTP/MCP APIs. End-to-end Git/`VcsRef` execution, bound approval deployment, isolated Docker workers, team deployment wiring, and native regression evals are in active development — see [Status](#status).

## Why not just run `claude -p` in CI?

Local coding agents are great for one-off work. When a team repeats the same job — API migrations, dependency/CVE fixes, flaky-test repairs, or routine codebase maintenance — prompting on laptops does not scale. Wrapping a CLI agent in CI works for the first week, then hits three walls:

1. **Brittle trust boundaries:** Separating untrusted agent and test execution from push tokens and secrets takes custom plumbing in every pipeline — and rarely binds human approval to exact patch and check digests.
2. **Blind spend:** CI tells you pass/fail, not what an *accepted* change actually cost across retries, failed runs, and discarded attempts.
3. **Silent drift:** Models, agent instructions, and MCP tools change underneath. When quality drops from 85% to 40%, CI has no built-in way to turn failed runs into checks or benchmark a new workflow version against the current default before rolling out.

Kora packages recurring agent work as a versioned graph owned by the team in Git — combining deterministic checks, separated execution and publishing boundaries, failure-inclusive cost accounting, and an eval loop built on the same engine.

## What a graph looks like

Compiles with `kora compile` today; end-to-end Git execution and bound CLI approval deployment are in active development.

```python
from kora import approval, graph, node
from kora.artifacts import VcsRef

@graph(namespace="platform", repo="git@github.com:acme/payments.git", rev="main", runtime="local", vcs="git")
def migrate_v2_client() -> None:
    patch = node.agent(
        "migrate",
        harness="claude",
        prompt="Replace deprecated v1 client calls with v2.",
        output={"change": VcsRef},
        trust_repo_config=False,
    )
    verify = node.command("verify", cmd=["pytest", "-q"], workspace=patch.change)(
        change=patch.change
    )
    patch >> verify
    approval(
        "approve",
        channel="cli",
        timeout="1h",
        on_expiry="fail",
        binds={"vcs_ref": "inputs.change", "gate_digests": ["inputs.gate"]},
    )(change=patch.change, gate=verify)
```

1. **Agent edits without remote push access** — Kora captures the candidate commit (`VcsRef`) from the checkout; the agent never holds publishing credentials.
2. **Code verifies** — `pytest` (or your build, linter, or benchmark) automatically rejects broken patches before a human sees them.
3. **Approval binds to exact evidence** — a reviewer inspects the verified diff, check output, and attempt cost; any change to the patch or check digest invalidates approval before publication.
4. **Runs become durable history** — failed runs and rejected outputs keep their inputs, traces, artifacts, and cost, giving teams concrete cases to turn into stricter checks or regression evals.

The graph model also supports branching, retries (planned beyond the first slice), and parallel competing agents when a task benefits from trying multiple approaches.

## Core design

- **Agents reason; code verifies.** Keep graphs coarse-grained: let the coding agent own the inner loop, and let deterministic commands decide success. An agent can never declare itself done.
- **Control plane separated from execution.** Python graphs compile into a static definition before upload, so the control plane never executes graph-author Python. Untrusted agent sessions and check commands run in workers, separated from publishing credentials.
- **Pin what you control; detect drift in what you don't.** Releases pin the compiled graph, checks, agent configuration, and local instructions/skills. Planned regression evals run on that same engine to catch silent quality drops or cost spikes from upstream models and MCP servers.
- **Cost per accepted change.** Every attempt — including retries, failures, and discarded branches — is recorded against the run, so teams can compare models, agents, and workflow versions on real cost per accepted change.
- **Automatable by design.** Every public management operation works identically via CLI, HTTP API, and MCP under the same permission model (graph compilation stays local to the authoring machine).

## Status

- **Works today (installed local Mac service):** Python graph compiler (`kora compile`), versioned graph deployment, local tool-free Codex runs with checked Python report steps, [signed local webhooks](design/interfaces.md#receive-a-local-webhook), failure-inclusive cost accounting, web run inspector, and CLI/HTTP/MCP APIs on SQLite and local storage.
- **Verified in test/offline profiles:** team Inbox review for single-step Codex summaries, PostgreSQL and versioned S3 storage checks, and local Claude Code and Pi launcher checks.
- **In active development (team production):** end-to-end Git/`VcsRef` execution and bound approval deployment, isolated Docker workers (isolating untrusted agent and test execution from host and secrets), full Git publishing across all supported coding agents, production team wiring (PostgreSQL, S3-compatible storage, OIDC, per-graph service accounts), retries, and [native regression evals and capability pinning](design/evals.md).

## When not to use Kora

- **One-off exploration or novel design** — use a local coding agent directly.
- **Fully deterministic jobs** — use scripts or your existing CI/job runner. Never add an agent where deterministic code is reliable.
- **Chatbots, RAG, or prompt playgrounds** — use LangGraph, Braintrust, or LangSmith.

If a lighter tool already covers your case — GitHub Actions / `gh-aw` for single-repo automation, Archon or Dagu for lightweight YAML agent DAGs, or Temporal if you are building custom durable services — start there. Kora is built for teams that outgrow CI wrappers and want strict execution/publication boundaries, failure-inclusive cost accounting, and eval-gated workflow releases.

## Try the compiler

From the repository root on macOS or Linux with `uv` installed, compile the [example graph](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Expect JSON with three nodes named `agent`, `gate`, and `approve`. Compilation does not run an agent.

- [Publish a reviewed Git commit](design/interfaces.md#publish-a-graph-from-git) to try the author-to-operator handoff, and [switch the default version](design/interfaces.md#switch-the-default-version) to roll back future starts while active runs keep their pinned release.
- [Run a local Codex workflow on macOS](design/verification.md#run-the-feedback-graph-on-a-mac) and inspect the saved outputs and usage with `kora result run_ID --json` after restart.
- [Check isolated team storage on Linux](design/verification.md#isolated-team-storage-on-linux) with `bash deploy/team/check.sh` against PostgreSQL and a versioned S3 bucket.

[Engineering design](design/README.md) · [Capabilities, evals and authoring](design/evals.md) · [Apache License 2.0](LICENSE)

## What the MVP must prove

### Personal use

On a clean MacBook, install Kora and ask an agent to create a graph for a real task. Run it with a real agent, open the saved result and check it against the task's success criteria.

### Team use

Publish a version of the graph from Git. A teammate finds that release in the console, runs it with a new input and inspects the result without help from the author.

### Scale

Submit 1,000 independent runs of one graph version, one per target. Verify that concurrent work stays within the configured limits and available worker capacity. A failure in one run leaves the others and their results intact. A test harness can supply the agent responses for this exercise.

## Does Kora save the team time?

After technical acceptance, run a pilot with 20 to 30 comparable tasks from the team's backlog. Split them between Kora and the current process. Apply the same quality checks and performance targets to both groups.

Measure human time per accepted result, including time spent building and maintaining the graph, reviewing outputs and fixing mistakes. Compare acceptance rates, regressions and agent spend. The pilot succeeds if human effort falls, quality and acceptance hold up, and spend stays within the team's budget.

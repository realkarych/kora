# kora

**Your team defines the workflow. Agents handle the parts that need judgment.**

Kora is an open-source orchestrator for recurring work your team delegates to agents. Write the workflow as a Python graph, review it in Git and release it for the team. Each agent decides how to carry out its task using the tools you allow. The graph connects the steps and defines what counts as a useful result.

## From customer feedback to a weekly report

Every Friday your team reads hundreds of support messages to find out which problems affect the most customers. An agent groups related complaints and links them to the original messages. A script checks those links and ranks the problems by message count.

A reviewer spots 30 messages from a single customer about one late delivery. The team changes the script to count distinct customers per problem, adds the case to the tests and releases the new graph. **One review becomes a check the whole team can reuse.**

Each Friday the graph now turns a file of messages into a report. Git holds the workflow definition. The agent needs only the input file and a place to write its results.

## Which work belongs in a graph?

Look for toil where the procedure repeats, the solution varies and the result can be checked. A graph might classify incoming requests, reconcile invoices or tune SQL queries. Keep using a local agent for exploration. If a script can do the whole job reliably, use the script.

## Try the compiler

**Pre-alpha.** The repository includes a Python graph compiler, graph version registration, manual run submission and an early web timeline. The report and SQL workflows illustrate the intended MVP. Both still need an end-to-end demonstration.

From the repository root on macOS or Linux with `uv` installed, compile the [example graph](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Expect JSON with three nodes named `agent`, `gate` and `approve`. No agent runs. The [current compiler](design/graph.md#author-compile-release) accepts only this narrow graph shape.

[Engineering design](design/README.md) · [Apache License 2.0](LICENSE)

## From an issue to a pull request

**The issue.** Cut the bytes scanned by the nightly orders query by at least 20% while returning exactly the same rows, including duplicates.

An engineer gives the team's SQL tuning graph an issue and a Git revision. This example shows the proposed workflow with illustrative numbers.

```mermaid
flowchart LR
    A[Baseline] --> B[Claude Code]
    A --> C[Codex]
    B --> D[Check results]
    C --> D
    D --> E[Approval]
    E --> F[Draft PR]
```

### Establish a baseline

A command runs the original query against a fixed snapshot and saves the rows and bytes scanned. Both candidates use the same snapshot and benchmark.

### Try two approaches in parallel

Claude Code rewrites a join. Codex tries applying a filter earlier in the query. Each works in its own Git checkout. Both return a patch and an explanation.

### Let the checks choose

A command tests each patch. The graph rejects changed results and savings below 20%. Among qualifying patches, it picks the one that scans the fewest bytes.

| Query | Bytes scanned | Result | Decision |
| --- | ---: | --- | --- |
| Original | 100 GB | Baseline | Keep for comparison |
| New join | 54 GB | 13 rows missing | Reject |
| Earlier filter | 72 GB | Exact match | Send for review |

The new join drops 13 orders with missing customer IDs. The filter saves 28% and preserves every row in the snapshot.

### Review the exact patch

A maintainer reviews the diff, benchmark and cost of both attempts, then approves opening a draft pull request for the second patch. Changing the patch or evidence requires fresh approval. The repository's usual merge process still applies.

## Where Kora fits

**Why adopt another orchestrator?** When a teammate questions a result two weeks later, can you trace it to the exact graph version, inputs, checks and cost of every attempt from a single run record?

Several tools already solve parts of this problem. Start with the one closest to your work.

| What you need | Consider |
| --- | --- |
| An issue-to-PR workflow | [Archon](https://github.com/coleam00/Archon) can take an issue through to a pull request using a choice of coding agents. |
| A team workflow where an agent interprets the routing rules | [Warp Factories](https://docs.warp.dev/factories/blueprints/routes/) lets you describe the conditions for moving between stages in plain language. |
| Workflows shared through your code host | [GitHub Agentic Workflows](https://github.github.com/gh-aw/guides/sharing-workflows/) lets teams share workflows across repositories. [GitLab Duo](https://docs.gitlab.com/user/duo_agent_platform/ai_catalog/) lets projects pin shared flows to a version. |
| Agent steps in a pipeline you already operate | [Airflow](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/index.html) offers experimental integrations with agent frameworks. [Dagu](https://docs.dagu.sh/step-types/harness/) can run coding agents as workflow steps. |
| Data pipelines | [Dagster](https://dagster.io/docs/guides/build/assets) tracks dependencies between data assets. |
| App integrations and approvals | [n8n](https://docs.n8n.io/advanced-ai/human-in-the-loop-tools/) can request human approval before an agent calls a tool. |
| Recovery in a custom service | [Temporal](https://docs.temporal.io/develop/python/integrations/claude-agent-sdk) provides durable execution and an integration with the Claude Agent SDK. |

### The case for Kora

Agents can group complaints or rewrite a join. Counting distinct customers and comparing query results take no model calls. The team can change the agent without changing those rules.

Use Kora when those rules need to hold across hundreds of runs. Release the graph and its checks together in Git. Run the whole system on your own infrastructure and inspect the evidence behind each decision. If your existing pipeline already does that well, keep it.

## How a team runs a graph

### 1. Use the agents you already have

Run Claude Code and Codex sessions alongside Python functions, shell commands and human decisions. Pass typed outputs between steps. Branch on a check, run alternatives in parallel or reuse a subgraph.

### 2. See the cost of a useful result

Count failed attempts and discarded branches. Separate fresh input, cached input and output tokens. Show price estimates only when rates are known. Keep subscription usage separate and mark unavailable figures as unknown.

### 3. Inspect any attempt

Find a run in the web console and trace its inputs, agent sessions, logs, checks and artifacts. See why a branch stopped. The evidence remains available after temporary workspaces are removed.

### 4. Release workflows like code

Write the graph in Python, review it in Git and publish a versioned YAML or JSON definition. Pin each run to one release. Rolling back changes the default for future runs while work in progress keeps its version.

### 5. Keep people in control

Control who can publish graph versions, start runs and approve results in each namespace. Graph authors can further restrict the tools available to an agent. Reject a run if its restrictions cannot be enforced. Add a human decision wherever the workflow needs one. Each approval covers the specific result and evidence shown.

### 6. Choose where work runs

Start on macOS or Linux with SQLite and local files. A small team can use Docker Compose, PostgreSQL, S3-compatible storage and Docker workers. An organization can submit work to its existing execution service over an API. Keep credentials in the execution environment or a secrets provider.

## What the MVP must prove

**Measure human time per accepted result.** Include the work of building the graph, keeping it current and fixing bad results.

### One person can finish a real task

A graph can finish with a result its caller can use directly. In the feedback example, open the saved report and trace a count back to its source messages. This task needs no target repository, code change or manual approval.

The Git integration has a separate demonstration. From a fresh laptop, run the SQL graph with a real agent, inspect the saved patch, review the checks and publish one approved draft PR.

### A second engineer can operate it

Publish the graph from Git. Have a teammate find the release in the console, run it with a new input and inspect the result without help from the author. Support local sign-in and team sign-in through OpenID Connect. Offer the same operations through the HTTP API, CLI and MCP so an agent can help operate Kora within its permissions.

### One graph can handle 1,000 inputs

Submit 1,000 independent runs of one version, one per target. Accept runs on demand, on a schedule or by webhook. Limit concurrency to available workers. A failure in one run leaves the others and their results intact.

A test harness can exercise scheduling at this scale without paying for 1,000 live sessions.

### A real team saves time

For a pilot, split 20 to 30 comparable SQL tuning tasks between Kora and the team's current process. Use the same correctness checks and performance targets.

Compare hours per accepted SQL change, acceptance rate, regressions and agent spend. The pilot succeeds if human effort falls, acceptance and quality hold up, and spend stays within the team's budget.

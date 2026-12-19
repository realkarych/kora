# kora

**Your team defines the workflow. Agents handle the parts that need judgment.**

Kora is an open-source orchestrator for recurring team workflows. Design a graph in Python by combining agents, commands and human decisions. You choose how the steps connect and what counts as a successful result. Each agent decides how to carry out its task using the tools you allow. Review the graph in Git and release it for your team.

## From customer feedback to a weekly report

Every Friday your team reads hundreds of support messages to find out which problems affect the most customers. An agent groups related complaints and links them to the original messages. A script checks those links and ranks the problems by message count.

A reviewer spots 30 messages from a single customer about one late delivery. The team changes the script to count distinct customers per problem, adds the case to the tests and releases the new graph. **One review becomes a check the whole team can reuse.**

The weekly report now ranks problems by how many customers they affect. Each count links back to the original messages.

## Which work belongs in a graph?

Look for toil where the procedure repeats, the solution varies and the result can be checked. A graph might classify incoming requests, reconcile invoices or tune SQL queries. Keep using a local agent for exploration. If a script can do the whole job reliably, use the script.

## Try the compiler

**Pre-alpha.** The repository includes a Python graph compiler, graph version registration, manual run submission, [weekly schedules](design/interfaces.md#schedule-a-weekly-report) and an early web timeline. On an Apple silicon Mac you can run the [weekly report](examples/weekly-report/graph.py) or the single-step feedback example with a ChatGPT subscription. The SQL workflow illustrates the intended MVP.

From the repository root on macOS or Linux with `uv` installed, compile the [example graph](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py).

```sh
uv sync --locked --no-dev --no-install-project --inexact
PYTHONPATH=src uv run --no-sync python -m kora compile \
  examples/walking-skeleton/graph.py --format json
```

Expect JSON with three nodes named `agent`, `gate` and `approve`. To compile the [single Codex step](examples/feedback/graph.py), use `examples/feedback/graph.py` in the same command. Its `triage` node takes customer messages at run time and declares the expected JSON response. Compilation does not run an agent.

[Publish a reviewed Git commit](design/interfaces.md#publish-a-graph-from-git) to try the handoff from author to operator. The example checks which version a teammate can start and which input it requires. [Switch the default](design/interfaces.md#switch-the-default-version) to roll back future starts while accepted runs keep their release.

[Run the report on a Mac](design/verification.md#run-the-feedback-graph-on-a-mac) to see how two customers with one billing complaint each outrank 30 delivery complaints from one customer. The installed worker uses your Codex sign-in, then runs a checked Python module. Read the report, message IDs and token counts with `kora result run_ID --json` after restarting Kora.

[Check team storage on Linux](design/verification.md#isolated-team-storage-on-linux) with `bash deploy/team/check.sh`. The check runs the installed API and scheduler with a recorded worker turn, PostgreSQL and a versioned S3 bucket. It verifies a teammate's access after restart and removes the test installation on exit.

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

Ask an agent to build the weekly report graph, test it on last week's messages and schedule it for Fridays. In the MVP, authorized agents can [operate Kora](design/interfaces.md#operating-kora-through-an-agent) through the HTTP API, CLI or MCP. All three cover every public operation, including administration.

The MVP requires support for Claude Code, Codex and Pi. Choose a harness for each agent step. Run Python functions and scripts on a worker through a [command step](design/graph.md#choosing-a-step). Pass typed outputs between steps. Branch on a check, run alternatives in parallel or reuse a subgraph.

### 2. See the cost of a useful result

Count failed attempts and discarded branches. Separate fresh input, cached input and output tokens. Show price estimates only when rates are known. Keep subscription usage separate and mark unavailable figures as unknown.

Run `kora cost run_ID` or choose **Show cost by attempt** on the run page. Both use the [saved usage records](design/data.md#cost-of-one-useful-result) even when the run has no successful output. Use `--json` for the same breakdown as the operating MCP tool `kora_cost`.

### 3. Start runs and inspect attempts

Start runs on demand, on a schedule or by [signed local webhook](design/interfaces.md#receive-a-local-webhook). Find a run in the web console and trace its inputs, agent sessions, logs, checks and artifacts. See why a branch stopped. Saved results follow the [retention policy](design/data.md#artifact-handling) after workspace cleanup.

### 4. Release workflows like code

Write the graph in Python, review it in Git and publish a versioned YAML or JSON definition. Pin each run to one release. Rolling back changes the default for future runs while work in progress keeps its version.

### 5. Keep people in control

Assign [roles](design/trust.md#namespace-roles) to control who can start each graph. Every graph runs under its own [service account](design/trust.md#graph-service-accounts). The weekly report has the same access to support data whether a teammate starts it or a schedule does.

Administrators set limits on tools and resources. Graph authors can narrow those limits and give each step the secrets it needs. Kora refuses work when it cannot enforce the restrictions.

Use the [Inbox](design/console.md#inbox) to answer questions, choose an option, supply missing information or approve an action across your workflows. Each approval covers the result and evidence shown.

### 6. Choose where work runs

Start on macOS or Linux with SQLite and local files. On a personal Mac, Kora signs the owner in automatically. Teams can use Docker Compose, PostgreSQL, S3-compatible storage and Docker workers. Team members sign in through OpenID Connect. An organization can submit work to its existing execution service over an API. Keep credentials in the execution environment or a secrets provider.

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

---
title: "Kora documentation"
description: "Static Python graphs for coding agents with schema checks, saved runs, and a web console."
sidebar: { label: "Overview" }
tableOfContents: false
next: false
hero:
  tagline: "Self-hosted orchestration for coding agents. The graph is the team's second product, kept in Git beside the app."
  actions:
    - text: Install Kora
      link: ./install/
    - text: Your first graph
      link: ./first-graph/
---

## What this solves

A new support message could match two open tickets. A local agent picks one. You explain in chat that ambiguous cases need a human review. Tomorrow a teammate has to explain the same rule in a new chat.

With Kora, your team writes that flow as a Python graph in Git beside the app. In `route_ticket` below, the agent proposes matching ticket IDs and a branch recommends `link` for a single match or `review` when zero or multiple tickets match. Kora checks the agent's answer against a schema and saves the run.

When an agent gets it wrong, fix the prompt, schema or rule in Git for the whole team. Keep the ticket as a test case and [compare the saved results](./compare.md) of both versions on the same input.

The goal is a shared server that starts these graphs from a webhook or schedule without anyone opening a local session. The team can see which version ran, which attempts failed and how many tokens each one used. People step in when a decision or a fix is needed.

**How much team time goes into one accepted result?** Count all of it, from writing the graph and reviewing outputs to maintaining it and handling failed runs.

![The route_ticket graph on synthetic ticket data. After search, choose selects link, skips review, and reaches audit.](../../../public/screens/nodes-light.png)

In this [ticket routing example](./graphs.md), `search` found one matching ticket. The graph chose `link`, skipped `review`, and returned `{"action":"link"}`. The example uses test data and leaves real tickets untouched.

[Install Kora](./install.md) and run `kora demo` to preview the bundled `feedback` graph offline. No sign-in is required. On an Apple silicon Mac, follow [Your first graph](./first-graph.md) to write and run a graph of your own. On Intel macOS and Linux, you can use the remote CLI or the [offline compiler](./install.md#offline-compiler-on-macos-or-linux).

[Give Codex or Pi a trusted project](./coding.md) on an Apple silicon Mac. Run a coding step with a screenshot and a skill, then inspect its local patch.

## Explore Kora

- [See how a run works](./concepts.md) and what each ID means.
- [Open a run in the console](./console.md) to see why a branch was skipped.
- [Choose an example](./examples.md) or look up the [Python DSL](./dsl.md).
- [Join a team](./team.md) or [set up a team server](./team-setup.md) for reviews.

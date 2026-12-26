---
title: "Kora documentation"
description: "Static Python graphs for coding agents with schema checks, saved run history, and a local web console."
sidebar: { label: "Overview" }
tableOfContents: false
next: false
hero:
  tagline: "Kora runs coding agents in graphs you write in Python. It checks each answer against a schema, picks the next step, and saves the run."
  actions:
    - text: Install Kora
      link: ./install/
    - text: Your first graph
      link: ./first-graph/
---

![The route_ticket graph on synthetic ticket data. After search, choose selects link, skips review, and reaches audit.](../../../public/screens/nodes-light.png)

In this [ticket routing example](./graphs.md), `search` found one matching ticket. The graph chose `link`, skipped `review`, and returned `{"action":"link"}`. The example uses test data and leaves real tickets untouched.

This **pre-alpha** runs personal text-only Codex `0.179.0` and Pi `1.10.0` graphs on Apple silicon Macs. On Intel macOS and Linux, you can use the CLI against a remote service or [compile graphs offline](./install.md#offline-compiler-on-macos-or-linux) without a model account.

## Explore Kora

- [See how a run works](./concepts.md) and what each ID means.
- [Open a run in the console](./console.md) to see why a branch was skipped.
- [Choose an example](./examples.md) or look up the [Python DSL](./dsl.md).
- [Join a team](./team.md) or [set up a team server](./team-setup.md) for reviews.

---
title: "Investigate your first CI failure"
description: "Download one Python file and check a Kora graph that chooses what to inspect next when a checkout test fails."
sidebar: { label: "Diagnose a CI failure", attrs: { data-lesson: "1" } }
hero:
  tagline: "Your first graph, ci_decision, recommends where to look when checkout fails. Can you find the evidence in the sample log?"
---

```sh frame="none"
kora compile graph.py --format json
```

## <span id="what-this-solves"></span>Check the result

Look for the graph `ci_decision` and its one agent step, `triage`. Here’s a small part of the JSON.

```json
{
  "graph": {
    "id": "ci_decision",
    "nodes": { "triage": { "kind": "agent" } }
  }
}
```

Kora read the file and checked its structure without running the Python code. The agent hasn’t seen the log yet. Keep `graph.py` for the next lesson.

<details>
<summary>Can’t find the file?</summary>

Check that the terminal is in the folder where you saved `graph.py`. Some browsers add a `.txt` extension. If your shell can’t find `kora`, [check your installation](./install.md).

</details>

## <span id="explore-kora"></span>What can the agent decide?

The graph is a Python file your team can review in Git. Its `Decision` schema limits the next action to inspecting the test, checking the runner or requesting an earlier log. It also requires a quote. You’ll check the evidence yourself in lesson 3.

[Get a decision for this log](./ci-run.md) · [Connect to a team server](./team.md) · [Return to the overview](./index.md)

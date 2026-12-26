---
title: "Build a multi-step graph"
description: "Compose, compile, run, and inspect the five-step route_ticket graph on a personal Kora service."
sidebar:
  label: "Multi-step graphs"
---

When a customer sends a new support message, someone has to compare it against open tickets and decide whether to link it to an existing case or send it for review. In this five-step `route_ticket` graph, one coding agent reads the tickets and proposes matching IDs, then Kora checks the count, skips the unused path, and merges the active path into one final decision.

This graph only records a routing recommendation (`link` or `review`) in Kora and leaves external tickets untouched.

## Write the graph

Create a directory for the project and save `graph.py`.

```sh
mkdir -p route-ticket && cd route-ticket
```

```python title="graph.py"
from kora import branch, graph, node, optional, select
from kora.artifacts import StructuredOutput
from pydantic import BaseModel


class Matches(BaseModel):
    ids: list[str]


class Decision(BaseModel):
    action: str


@graph(namespace="default", runtime="local")
def route_ticket():
    search = node.agent(
        "search",
        harness="codex",
        prompt="Find all matching ticket IDs.",
        inputs={"tickets": select("$params", "tickets")},
        output={"matches": StructuredOutput},
        output_schema=Matches,
    )
    link = node.transform(
        "link",
        op="project",
        inputs={"matches": search.matches},
        spec={"action": {"literal": "link"}},
        output_schema=Decision,
    )
    review = node.transform(
        "review",
        op="project",
        inputs={"matches": search.matches},
        spec={"action": {"literal": "review"}},
        output_schema=Decision,
    )
    branch(
        "choose",
        inputs={"candidate": search.matches},
        when="size(inputs.candidate.ids) == 1",
        then=link,
        otherwise=review,
    )
    audit = node.transform(
        "audit",
        op="project",
        trigger_rule="none_failed_min_one_success",
        inputs={"a": optional(link.output), "b": optional(review.output)},
        spec={"action": {"coalesce": ["a.action", "b.action"]}},
        output_schema=Decision,
    )
```

If your personal service runs Pi (`kora setup --pi`), change `harness="codex"` to `harness="pi"`. Every agent in the graph must match the harness configured on the service.

### How the five steps fit together

- `search` is the only agent step. It reads `select("$params", "tickets")` and writes `Matches` (`{"ids": [...]}`) to its custom `matches` port.
- `choose` is a CEL `branch` that checks `size(inputs.candidate.ids) == 1` against `search.matches` with no model call.
- `link` and `review` are built-in `project` transforms. Kora runs the selected one and marks the unselected one `skipped` with zero attempts and zero usage.
- `audit` joins both paths using `trigger_rule="none_failed_min_one_success"` and `optional(...)` inputs. Its `coalesce` expression picks `action` from the single path that ran and fails if zero or both paths are present.

For full reference on transforms and branching rules, see [Nodes](./nodes.md) and [Data flow](./data-flow.md).

## Compile locally

Compile `graph.py` before running it. Kora reads Python statically without executing it or calling a model.

```sh
kora compile graph.py --format json >graph.json
```

Exit status `0` confirms valid imports, schemas, ports, CEL syntax, branch targets, and join reachability. Inspect `graph.nodes` in `graph.json` to see `search`, `choose`, `link`, `review`, and `audit`.

## Run with synthetic tickets

Each new `kora run` calls Codex or Pi and uses your subscription quota. Run `kora setup` (or `kora setup --pi` for Pi) first. If the service is already running on the same harness, `kora setup` reuses it without restarting. To switch between Codex and Pi, stop it with `kora down` first or use a separate `--state-dir` and port.

```sh
kora run graph.py --json \
  --idempotency-key route-single-001 \
  --param 'tickets={
    "incoming": "My parcel never arrived",
    "open": [
      {"id": "T-101", "summary": "Missing parcel delivery"},
      {"id": "T-102", "summary": "Duplicate invoice charge"}
    ]
  }'
```

When `search` returns `{"ids": ["T-101"]}`, `choose` selects `link`, skips `review`, and `audit` emits the final run output.

```json
{"action": "link"}
```

![route_ticket run where choose took link, skipped review, and finished at audit.](../../../public/screens/nodes-light.png)

Now send an ambiguous ticket that matches two open tickets, using a new idempotency key.

```sh
kora run graph.py --json \
  --idempotency-key route-multi-001 \
  --param 'tickets={
    "incoming": "Charged twice on my invoice",
    "open": [
      {"id": "T-201", "summary": "Duplicate card charge"},
      {"id": "T-202", "summary": "Invoice billed twice"}
    ]
  }'
```

When `search` returns two IDs (`["T-201", "T-202"]`) or an empty list (`[]`), `choose` picks `review`, skips `link`, and `audit` returns `{"action": "review"}`.

A succeeded status confirms that each executed step matched its schema and routing rules. The model can still miss a real duplicate or add a wrong ID, and `choose` will route on whatever list `search` returned. Check the saved `search` output whenever a ticket takes the wrong path.

## Inspect the run

Copy `run_id` from `kora run --json` and inspect the recorded events, result, and usage. Reading saved runs spends no subscription quota.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora events run_ID
kora result run_ID --json
kora cost run_ID
kora open run_ID
```

Look for `branch.selected` on `choose` in `kora events run_ID` to verify which branch ran and confirm zero attempts on the skipped step. Because `audit` is a built-in transform with no model turn, pass the `search` attempt ID (`att_...` from `kora events run_ID`) to `kora trace run_ID --attempt att_ID --view prompt` when you want to read the prompt sent to the model.

See [Runs, costs, and traces](./runs.md) and [Use the web console](./console.md) for more inspection commands, [Troubleshooting](./troubleshoot.md) for `artifact_invalid` or `cel_bound_exceeded` errors, and [Python DSL](./dsl.md) for the complete language reference.

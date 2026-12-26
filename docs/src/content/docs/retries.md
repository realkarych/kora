---
title: "Retries and bounded subgraphs"
description: "Configure step retry policies and bounded @subgraph loops in personal Kora graphs, including limits and observable history."
sidebar:
  label: "Retries and subgraphs"
---

Personal Kora graphs support two bounded repetition mechanisms. Step-level `retry` repeats one failed node with its original inputs. A `@subgraph` body repeats a multi-step draft-and-check sequence up to three iterations while keeping invariant preparation steps on iteration one.

## Step retries

Every personal `node.agent`, `node.transform`, and `node.command(..., op=...)` defaults to a single attempt. Add a literal `retry` dict to allow up to three total attempts.

```python
triage = node.agent(
    "triage",
    harness="codex",
    prompt="Classify the support messages.",
    inputs={"data": "$params"},
    output_schema=Report,
    retry={"max_attempts": 2, "retry_on": ["artifact_invalid"]},
)
```

| Field | Required | Allowed values | Default |
| --- | --- | --- | --- |
| `max_attempts` | Yes | Integer `1`, `2`, or `3` (includes the first attempt) | `1` when `retry` is omitted |
| `retry_on` | No | List of distinct values from `attempt_failed`, `artifact_invalid`, `timeout`, `harness_error`, `command_failed` | `["attempt_failed", "artifact_invalid", "timeout", "harness_error"]` |

Key rules for step retries.

- Only those five error classes are selectable. Non-retryable classes such as `provider_limited`, `cancelled`, and `config_error` fail compilation (`DSL003`) if listed and stop the step immediately at runtime.
- Extra keys such as `predicate` or `strategy` fail compilation (`DSL003`).
- An eligible failure reruns only that step with its original inputs after Kora confirms the previous process exited. Downstream nodes wait for the succeeded attempt.
- Schema validation triggers `artifact_invalid` only when output violates `output_schema`. A valid JSON answer with the wrong label succeeds and does not retry.
- Replaying a request with the same `--idempotency-key` returns the same run even after attempts are exhausted.
- `branch` nodes reject `retry`. The fixed `cmd=["python", "-m", "kora.standalone.feedback_report"]` command also rejects any `retry` setting, even `max_attempts=1` (`DSL011` on compile, `IR028` on raw IR deployment), and `compare_matches` producers must stay on one attempt.

## Bounded subgraphs

Use `@subgraph` with `node.subgraph(...)` when one step needs to generate a draft and a later step decides whether to accept it or rerun the sequence. The example below runs `seed` once on iteration 1 and repeats `draft` and `check` up to two iterations until `check.ok` is `true`.

```python title="graph.py"
from kora import branch, graph, node, subgraph
from pydantic import BaseModel


class Note(BaseModel):
    text: str


class Decision(BaseModel):
    ok: bool


@subgraph
def refine_body():
    seed = node.agent(
        "seed",
        harness="codex",
        prompt="Extract the key facts from the input.",
        inputs={"data": "$params"},
        output_schema=Note,
        attempt_invariant=True,
    )
    draft = node.agent(
        "draft",
        harness="codex",
        prompt="Write a concise summary from the extracted facts.",
        inputs={"facts": seed.summary},
        output_schema=Note,
    )
    check = node.agent(
        "check",
        harness="codex",
        prompt="Return ok=true only when the draft covers every extracted fact.",
        inputs={"draft": draft.summary},
        output_schema=Decision,
    )
    branch(
        "gate",
        inputs={"check": check.summary},
        when="inputs.check.ok",
        then=accept,
        otherwise="$fail_attempt",
    )
    accept = node.transform(
        "accept",
        op="project",
        inputs={"note": draft.summary},
        spec={"text": "note.text"},
        output_schema=Note,
    )
    return {"result": accept.output}


@graph(namespace="default", runtime="local")
def refine_workflow():
    refined = node.subgraph("refine", body=refine_body, max_attempts=2)
    publish = node.agent(
        "publish",
        harness="codex",
        prompt="Format the approved summary for publication.",
        inputs={"note": refined.result},
        output_schema=Note,
    )
```

### Subgraph syntax and rules

- Import `subgraph` from `kora`. Declare `@subgraph` on a parameterless function with no return annotation above `@graph(...)`.
- Call each declared `@subgraph` body exactly once via `var = node.subgraph("node_id", body=body_fn, max_attempts=N)` with integer `max_attempts` from `1` through `3`. Nested subgraphs, recursion, and cycles are rejected.
- The outer graph must contain no `branch(...)` calls when using `@subgraph`.
- Inside the body, declare exactly one binary `branch(...)` taking one complete `StructuredOutput` input (no `select(...)`). Route one side to `"$fail_attempt"` and the other to a local step leading to the terminal output.
- End the body with `return {"<port>": producer.port}` exporting one complete structured output from the terminal step of the successful branch (no `select(...)`, no `optional(...)`). Outside the body, bind `refined.<port>`.
- Set `attempt_invariant=True` only on agents or transforms inside a `@subgraph`. An invariant step may depend only on `"$params"` and other invariant steps, and must finish before the branch. Kora executes it once on iteration 1 and reuses its artifact on later iterations.
- Later iterations start fresh. Iteration 2 of `draft` receives no implicit copy of iteration 1's rejected draft or check result. You can also combine step-level `retry` on a body node with `max_attempts` on the enclosing wrapper.

## Deployment limits and cost

- **Personal profile only.** Step `retry` policies and `@subgraph` loops are admitted on personal Codex and Pi services and refused on team installations (`IR028`).
- **Expanded node cap.** Total nodes across the outer graph plus every subgraph body's node count multiplied by its `max_attempts` must stay at or below `32`. In `refine_workflow` above, `2` outer nodes plus `5 * 2` body slots equal `12` nodes.
- **Usage and budgets.** Every failed, retried, or discarded attempt consumes subscription usage and appears in `kora cost run_ID --json`. `kora result run_ID --json` reports usage for successful attempts. Personal services reject `runtime.limits.budget_usd` (`API003` and `IR028`), so `max_attempts` bounds repetition count and provides no dollar cap.

## Observable events, node paths, and lineage

Inspect retries and loop iterations with [run history commands](./runs.md).

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora events run_ID --json
kora cost run_ID --json
kora artifacts run_ID
```

- **Step retries** appear in `kora events run_ID --json` as `node.queued`, `attempt.failed` (with the failure reason such as `artifact_invalid`), and another `node.queued` carrying a new `att_...` ID. In `kora cost run_ID --json`, each attempt is listed with its attempt number and status. Downstream joins record lineage to the succeeded attempt's artifact.
- **Subgraph node paths** appear as `<wrapper>@<iteration>.<step>`, for example `refine@1.seed`, `refine@1.draft`, `refine@1.check`, `refine@2.draft`, and `refine@2.accept`. An `attempt_invariant=True` step runs only under `@1.<step>`.
- **Failed iterations** record `branch.selected` with `"$fail_attempt"`, mark the unexecuted accept step in that iteration `cancelled`, and start the next iteration. If every iteration fails, Kora emits `subgraph.exhausted` on `refine`, fails the run with `attempt_failed`, and marks `publish` as `upstream_failed`.
- **Lineage and traces.** Running `kora lineage art_ID --direction upstream` on `refine@2.draft`'s output shows relation `reused_invariant` pointing to `refine@1.seed`'s artifact. Running `kora trace run_ID --attempt att_ID --view prompt` includes `subgraph_attempt` alongside the resolved inputs for that iteration.

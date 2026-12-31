---
title: "Find a run, check the result or stop it"
description: "Find failed runs, inspect events, attempt traces, inputs, artifacts, usage, wait timeouts, and cancel active runs safely."
sidebar: { label: "Runs and diagnostics" }
---

<div data-pagefind-weight="10">

[Find a run](#lost) · [No response after timeout](#resume-after-a-wait-timeout-or-cancel-a-run) · [Retry a run without paying twice?](#can-i-retry-without-paying-twice) · [Wrong answer](#wrong) · [Cost](#cost) · [Stop a run](#stop)

</div>

[Find my patch](./coding.md#patch) · [Agent client error](./troubleshoot.md#client) · [403 API005](./troubleshoot.md#access)

Start in the [same profile](./settings.md) and namespace as the original run. Keep your custom `KORA_STATE_DIR` if you set one. Skip the export for Team. Run this command for the default Personal service.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
```

## <span id="lost"></span>Find a run after the terminal closed

Check the [profile and namespace](./settings.md), then run `kora runs`. Match the graph, time and status. Substitute the saved ID for `run_ID` in `kora result run_ID --wait --json`. On success check the same `run_id`, `graph_version_id` and `output`. For a failed run, inspect [events](#find-the-run-and-trace-a-failed-answer).

### Can I retry without paying twice?

Reading the saved result starts no work. If you supplied a key on the first request, [replaying that request](#retry-a-start-from-a-script) with the same version and inputs recovers an accepted run. If it was never accepted, replay can start paid work. With a fresh key or no key, a new start can repeat charges and side effects.

## <span id="wrong"></span>Run succeeded with the wrong answer

Use the [original profile](./settings.md). Open `kora result run_ID --json`. Match the saved version to the reviewed graph and compare `output` with `kora inputs run_ID`. For a CI diagnosis, check that the quote is in the log and supports the action. A valid schema alone cannot prove that.

Use `kora events run_ID` to select the **successful** step’s `att_ID`. Check `kora trace run_ID --attempt att_ID` before adding `--view prompt` for the prepared instructions. Check the outline for recorded messages in `turns` and the original answer in `raw_output`. If the evidence disagrees, save the case for [comparison](./improve.md) before changing the prompt.

## Find the run and trace a failed answer

List recent runs filtered by graph and status (`pending`, `running`, `succeeded`, `failed`, `cancelled`). You can also bound creation time with ISO 8601 UTC timestamps (`--since` and `--until`, ending in `Z` or `+00:00`).

```sh
kora runs --graph classify_support --status failed --limit 10
```

Set `run_id` to the failing `run_` ID from that list, then inspect its events, trace outline, rendered prompt, and saved inputs.

```sh
run_id="run_01J00000000000000000000001"
kora events "$run_id"
kora trace "$run_id"
```

Read two things from that output.

- `kora events` prints newest-first events with `node_path`, `attempt_id` (`att_...`), and public `reason` codes (`artifact_invalid`, `cel_bound_exceeded`, `worker_shutdown`). Pass any `Next cursor` back with `--cursor` for older pages.
- `kora trace` picks the latest failed attempt automatically (or the latest attempt on a succeeded run) and prints the `outline` view. Check `request_state` (`prepared` before dispatch, `dispatched` once sent, or `unknown` and `unavailable` without dispatch evidence), view availability, and any `Validation` block (`stage`, `rule`, `instance_path`, `expected`, `actual`).

Copy an `att_` ID from `kora events` into `att_id` and pass `--attempt` to pin a retry or subgraph round. `--view prompt` shows what Kora prepared (the harness may add instructions) and `kora inputs` shows the run parameters. Only `dispatched` confirms the request was sent.

On `node.waiting`, the optional `reason` tells you what Kora recorded **when the wait started**. The cause may have changed since then. The same codes appear in `kora events`, the Console and operating MCP (`kora_runs` with `mode="events"`).

- `concurrency_limit` means a concurrency limit had been reached. All runs on one Personal service share one execution slot.
- `execution_recovery` means an earlier attempt in this run required recovery.
- If `reason` is missing or null, the cause is unknown from this event. Look for `approval.requested` or `wait.opened` on the same step.

Read newer events for the same run. A waiting step can return to `node.ready`. Look for `attempt.claimed` to see when the worker took the attempt. Starting a new run can repeat effects.

Upgrade the Kora service, CLI, Python client and Console together when moving to a release that emits these wait reasons. Older strict clients reject `node.waiting` events containing `concurrency_limit` or `execution_recovery` until upgraded.

For `missing_message_id`, open the failed step. For `Merge`, find the input named by `coverage`. Compare its IDs with the combined IDs from the other inputs. Check the run parameters and any preceding outputs you can access. A dependent step marked `upstream_failed` may have no attempt of its own.

CEL can fail while evaluating a branch, before an attempt exists. A `node.failed` event with `cel_bound_exceeded` can therefore have no `attempt_id`. Check the run status and the node’s `reason` even when the last attempt succeeded. With `--json`, `trace` describes the selected attempt. Use `events` to inspect the run.

```sh
att_id="att_01J00000000000000000000001"
kora trace "$run_id" --attempt "$att_id" --view prompt
kora inputs "$run_id"
```

When an answer fails validation, check `outline` first for which views are available (`present`, `truncated`, or `masked`). Direct reads return `404` for `unavailable` or `missing` sections (`trace_unavailable`) and for `expired` sections (`trace_expired`). Run the available views with the same `"$run_id"` and `"$att_id"`.

```sh
kora trace "$run_id" --attempt "$att_id" --view validation
kora trace "$run_id" --attempt "$att_id" --view raw_output
kora trace "$run_id" --attempt "$att_id" --view turns --limit 5
```

- `--view validation` shows why the answer failed parsing or schema checks.
- `--view raw_output` returns the captured candidate text before validation. Join chunks that share the same candidate index across pages, and expect a new candidate to start at byte offset `0`.
- `--view turns --limit 5` lists captured messages, tool calls, tool results, and candidates in sequence order (`--limit` accepts `1` to `50` and applies only to `turns`). A long turn continues on the next page under the same sequence number.

When a view spans multiple pages, the CLI prints a ready-made `Continue with` command (`next_cursor` in `--json`). A page split alone does not mean the capture was truncated. Pass `--cursor` only when shown, keep `--attempt` and `--view` fixed, and add `--max-bytes` (`1024` to `262144`) for long chunks. After a server restart, start again without `--cursor`.

Captured turns are intentionally incomplete, with a usual budget of 256 KiB per attempt that keeps candidates ahead of other turns. When an attempt records several candidates, do not guess which one validation checked.

Personal records traces automatically for Git agents, including steps that use `workspace=step.change`. Check each attempt separately. A rejected answer can still appear in `raw_output` and `turns`. Older attempts, workers without capture and attempts that stop before the first message can show a prepared prompt alone. Blind experiment traces are hidden with `404` on every view.

Masking redacts known credential patterns (`masked`), though it can miss secrets. Treat returned text as sensitive untrusted data and do not publish prompts, traces, or inputs. Every page rechecks namespace access, the `transcripts` permission and retention limits. A cursor grants no access on its own.

`kora inputs` prints saved parameters up to 16 KiB and 32 nesting levels. Larger inputs show a truncation notice, so keep a local copy if you need to compare records later.

## Inspect artifacts and lineage

Looking for code changes? [Find the Git patch](./coding.md#find-the-patch) beside the worktree using the coding step's successful attempt ID. The patch stays on the worker.

On multi-step graphs such as `weekly_report` or `ci_triage`, check what each step published and which upstream output fed the next step.

```sh
kora artifacts "$run_id"
art_id="art_01J00000000000000000000001"
kora artifact "$art_id"
kora lineage "$art_id" --direction upstream
```

`kora artifacts` lists each artifact ID, output name, type (`StructuredOutput`, `AgentSession`, `CommandResult`), byte size, and payload state (`present` or `expired`, 30 days by default). `kora artifact` shows SHA-256 digests and the bounded JSON preview for `StructuredOutput` (`AgentSession` stores no preview). Use `--direction downstream` to follow steps that consumed this artifact.

## <span id="check-usage-across-all-attempts"></span><span id="cost"></span>How much did I spend?

In the [same profile](./settings.md), set `run_id` to the ID from `kora runs`. Personal needs `KORA_STATE_DIR` for this command.

`kora result "$run_id" --json` returns output only for succeeded runs. On active, failed, or cancelled runs it returns `409 API002`. To inspect token counts across every attempt, including failed retries and cancelled steps, run `kora cost`.

```sh
kora cost "$run_id"
```

Check `Run total`, per-step and per-attempt rows, and `Observed (oldest)`. On personal ChatGPT subscriptions, Kora prints `partial (subscription — tokens recorded, no USD estimate)`. Unsettled attempts stay marked until the worker reports closure.

With Pi, complete token coverage can coexist with an unknown USD estimate. Check input and output tokens separately. Missing pricing does not imply zero cost.

## Resume after a wait timeout or cancel a run

`kora run`, `kora trigger --wait`, and `kora result --wait` wait 120 seconds by default (`--timeout` accepts `1` to `600`). A timeout (`CLT002`) or Ctrl-C stops the CLI from waiting while the run keeps running on the service. Resume waiting without starting new work.

Without `--wait`, `trigger` returns after acceptance and `result` reads once. Waiting polls the saved result. It does not pause a node or resume a workflow. An Inbox question requires a separate response on Team.

```sh
kora result "$run_id" --wait --timeout 600
```

### <span id="stop"></span>How do I stop a run?

Check the [profile](./settings.md) and set `run_id` from `kora runs`. Preview the affected nodes and attempts. This changes nothing.

```sh
kora cancel "$run_id" --preview
```

To stop that work permanently, copy the 64-character `Revision` hash into `rev` and set the reason before confirming.

```sh
rev="revision-from-preview"
kora cancel "$run_id" --revision "$rev" --reason "Superseded by updated input"
```

Cancellation permanently stops unfinished nodes and open waits. Completed steps, published artifacts, and recorded usage stay intact. If the run changed before confirmation, Kora rejects the stale revision with `409 API006` so you run `--preview` again. Repeat `kora cancel "$run_id" --preview` after cancelling to confirm when `Outstanding attempts` drops to `0`.

## <span id="idempotency-versus-step-retries"></span>Retry a start from a script

By default, `kora run` and `kora trigger` request a new run each time, even with the same inputs. If you lost the response, check `kora runs --graph classify_support` before trying again. If you know the run ID, use `kora result run_ID --wait`.

If a script retries after a connection drops, it can start the same work twice. To prevent this, pass `--idempotency-key` **on the first request**. Use a unique event ID from the source system. Here the [support classifier](./first-graph.md) processes support message 8472.

```sh
kora run graph.py \
  --param 'message="My parcel is missing."' \
  --idempotency-key support-message-8472 \
  --json
```

- If the response is lost, repeat the same command with the same graph version and inputs. Kora reuses the original run if it already accepted the request, even if that run failed.
- For a new message, use its own ID. Reusing a key for a different input or version of the same graph in the same namespace returns `API004`.
- If validation fails (`API003`) or the queue is full (`API002` with `run_backlog_full`), the key is still available. Fix the input or wait for space, then retry.
- Concurrent starts can return `API011` while the service is busy. With `--json`, check for a `run_id` on each request. Retry a refused start with the same idempotency key, pinned version and inputs. Without a key, check `kora runs` first.

## Retry a step within a run

To retry an eligible step once in the same personal run, import `Retry` from `kora.policy` and set `retry=Retry(max_attempts=2)` on the step. Each attempt gets a new `att_` ID. See [Retries](./retries.md) for the list of errors.

## Access limits in team installations

In team mode, **Viewer** allows `kora runs`, `kora events`, `kora cost`, `kora artifacts`, `kora lineage`, and redacted `kora artifact` metadata. Reading `kora result`, `kora inputs`, `kora trace`, and unredacted `kora artifact` previews also requires `transcripts` (`403 API005` without it). Cancelling a run requires both **Viewer** and **Operator**.

## Resolve an interrupted Personal attempt

If an attempt remains in `execution_unknown` with `recovery_required` after restart, an Operator can close it explicitly. First check for effects in external systems. The preview displays the revision without cancelling the run. Substitute the revision and attempt ID and choose **one** of the last two commands.

```sh
kora cancel "$run_id" --namespace default --preview --json
kora runs resolve "$run_id" --fail --attempt att_ID --revision SHA --namespace default --json
kora runs resolve "$run_id" --retry --attempt att_ID --revision SHA --namespace default --json
```

Both decisions require evidence that the dispatcher and processes have stopped. Ambiguous evidence keeps the slot occupied. Use `--fail` to fail the attempt and free its slot. Use `--retry` to queue a new attempt with the same inputs, up to three attempts in total. Even a one-shot operation may repeat external effects. Without `--revision` the CLI fetches the current revision. After a lost response repeat the same decision with the original revision. For a normal wait use [event delivery](./extensions.md).

# Review a saved run

Open **Task waits and process review** on the current run in Console. An engineer can see what is waiting, who can act and which observations support the diagnosis. A graph author can open another run from the version sample, evaluate a retained result, export a draft, compare recordings and review a suspected cause. Publication approvals stay in Inbox. See the [CI walkthrough](../examples/ci-decision/README.md#review-a-recorded-answer) and [view definitions](console-workflow-views.md).

## One run, two operations

| HTTP under `/api/v1/namespaces/{ns}/runs/{run}/review` | CLI with `--namespace NS --json` | Operating MCP tool |
| --- | --- | --- |
| GET returns `RunReview` | `kora eval review RUN` | `kora_run_review(namespace, run_id)` |
| POST accepts `ReviewCommand` and returns `ReviewReceipt` | `kora eval review RUN --action` reads JSON on stdin | `kora_run_review(namespace, run_id, command)` |

The server publishes the [wire types](../src/kora/models/run_review.py) in OpenAPI when saved results are available. The same-origin Console route uses the session and requires CSRF protection on POST. Reads take at most five seconds. Commands allow up to 64 KiB of JSON and a 512 KiB response. With a configurable judge installed, POST requests have a 15-second deadline. Reads neither call a provider nor write data.

Read permission exposes [timings](run-analytics.md) and cost coverage for the selected run and up to seven recent production peers of the same version. Each journal covers at most 400 events. An open wait has no known end. The sum of work across branches can exceed elapsed time. Transcript access also exposes up to 16 recent retained entries for the selected run and groups derived from the sample. The API rechecks authority before delivery.

Every command requires Operator and transcript access. Use a stable, non-sensitive `key` and an `operation` object. A saved key binds the actor and full command to the selected run. Retry an uncertain request unchanged. Changing the payload under a saved key conflicts. A different key requests new work. Drafts and previews leave no saved entry.

Only finished production recordings with a known, live retention snapshot qualify. The API checks the persisted trigger, version and evaluation or experiment links. It excludes reruns, trial versions and unrecognized origins. Every source must belong to the authorized namespace. Derived records expire with the earliest applicable transcript or artifact deadline across all sources. See [storage](data.md#ordering-and-migration).

## Evaluate and curate

- `assess` takes a stable task reference, an expected behavior and optional `judge`. For `ci_decision`, check the action and a nonempty literal quote in the saved log. For the exact synthetic [checkout fixture](../examples/flaky-test/README.md), use `change` and check the saved edit on ordinary, missing and stale updates. A fixed sleep fails even if every ordinary run passes. No submitted code executes. A run's completion, its mandatory check and its advisory judgment remain separate.
- `draft` takes `case_id`, `task_id`, `revision` and `source`. It returns identifiers and digests with `reproducible=false`. Inspect the fixture, verify the revision and remove sensitive content before adding a [reviewed example](../src/kora/protocols/eval_cases.py) to Git. Record the partition, reviewer, label revision, expected behavior and sanitization outcome. The curator attests to reproducibility. The API checks live recordings against the supplied pins. It cannot certify Git review or fetch an arbitrary repository.

## Configurable judge

Use the same review POST, `kora eval review RUN --namespace NS --action --json` on stdin or `kora_run_review` with a command. Check `configurable_judge` in the read response. An administrator must [install a peer and authorize the namespace](evaluators-and-judge.md#configuring-the-installation). The [definition](../src/kora/models/judge.py) accepts the ordinary [AgentConfig](../src/kora/ir/config.py) alongside its provider, limits, resource pins and rubric. Supply the whole definition on every command. For example, start with a preflight on a retained CI decision.

```json
{
  "key": "quote-1",
  "operation": {
    "action": "judge_preflight",
    "definition": {
      "agent": {
        "harness": "claude",
        "model": "claude-sonnet-5-5",
        "workspace": {"repo": "local"},
        "prompt": "Evaluate only the cited evidence."
      },
      "provider": "anthropic",
      "limits": {"tokens": 4096, "steps": 1, "seconds": 10, "parallelism": 1},
      "rubric": {
        "owner": "ci",
        "version": "cause.v1",
        "criterion": {
          "id": "cause",
          "question": "Does the quote explain the cause of the failure?",
          "required_sources": ["log"],
          "impact": "human_review"
        }
      }
    }
  }
}
```

1. `judge_preflight` checks the policy and current worker inventory without sending run evidence, spending model tokens or writing a review. Inspect `judge.status`, `reason` and `settings_digest`. No option, model or resource is silently substituted. A missing or unauthorized recording returns `unavailable`.
2. For a skill, put its name in `agent.skills` and its matching `{name, sha256}` pin in the ordered `definition.skills` array. Use only logical bindings in `agent.mcp_servers`, for example `{"ci_logs":{"type":"http","digest":"sha256:…"}}`. Supply `name`, `transport`, bare `digest`, `tools_list_sha256` and an explicit `tools` list in each `definition.mcp_servers` pin. A named `agent.subagents` entry needs a description, prompt and explicit subset of `agent.tool_policy.allow`. Reserve a step per helper plus one for the judge.
3. Change the action to `judge` and add `expected` beside `definition`, for example `"expected":"get_upstream_log"`. Only a passing check can reach a worker. The API selects requested facts from the filtered CI log, successful attempt event, passing check and checked synthetic checkout edit. Missing required facts yield `insufficient_evidence`. No raw transcript is sent. The result in `entry.judgment` includes citations by event ID, a provisional label, an explicit `uncalibrated` flag and separate `usage.origin="judge"`. Unknown pricing blocks calibrated use. Retrying the same key, rubric version and settings on the same run reuses the reservation. A changed rubric version or settings digest can spend again even with the same key.
4. For blind calibration include `blind_label` on each sample's first `judge` request. Choose `supports`, `does_not_support` or `insufficient_evidence` before seeing the model verdict. Then use `judge_calibrate` with the same definition and a `samples` array of up to 16 distinct `{run_id, key}` pairs. Use the first sample as the route run. The report requires all three labels, exact agreement and zero false passes or fails. It reports disagreements without running the model. To apply it to another saved judgment, use that held-out run as the route run and set `target_key` to its judge key. A negative verdict on a human-review criterion yields `needs_human_review`. The report expires with its earliest source.

## Optional CI quote judge

The server defaults to disabled. Personal can opt in at startup with `KORA_PERSONAL_JUDGE=1`. The [local adapter](../src/kora/standalone/personal_judge.py) runs the primary subscription client once in a scratch directory with the filtered CI evidence below. Kora supplies no registered checkout and requests no MCP access. The prompt asks the client to avoid tools. Claude Code runs in read-only mode with only structured output enabled. Codex and Pi retain their [personal tool permissions](trust.md#trusted-personal-coding). Kora requires a literal citation and reported token usage, records the returned model and allows ten seconds for a turn. The same single-call limit, explicit assessment request and replay rules apply. Personal refuses simultaneous local and HTTPS configuration.

To enable the narrow HTTPS adapter set all three server variables `KORA_REVIEW_JUDGE_URL`, `KORA_REVIEW_JUDGE_MODEL` and `KORA_REVIEW_JUDGE_TOKEN`. Use a trusted public HTTPS endpoint without user information, query or fragment. The token must contain 8 to 4,096 visible ASCII characters. The API registers it for diagnostic masking while serving. Each call resolves the configured host and refuses the entire answer if it includes a non-public address. The connection uses a checked IP while preserving the original authority for the Host header and TLS verification. Redirects and environment proxies are disabled. Each assessment still requires explicit selection. One call can run at a time per API instance. The server reserves the key before calling so an interrupted assessment stays unavailable on replay.

The [adapter](../src/kora/api/review_judge.py) sends a bearer-authenticated JSON request containing `model`, `request_digest`, `request` and `max_output_tokens=512`. The [request](../src/kora/engine/judge.py) contains the versioned question, run and event references, a checked action, an allowlisted literal quote and confirmed phrases from the synthetic log. Arbitrary log text, prompts, transcripts, tools, credentials from the run and case labels are excluded. An unavailable provider takes precedence over a failed check. Failed checks never call the judge.

The endpoint returns uncompressed `application/json` containing `JudgeReply` with the same digest, a typed verdict with rationale and citations, token counts and optional cost in microdollars. The API limits the response to 16 KiB, three seconds and 4,096 total reported tokens. It checks citations against the submitted facts and discards free text. The stored label, event reference, profile and usage support human review. This rubric is uncalibrated. It cannot turn a failure into a pass or approve a release.

## Compare and follow up

1. Submit `preview` with a `cases` array of reviewed `example` and `candidate_run_id` pairs. The first example anchors the route. Use distinct tasks in one partition and two pinned graph versions. Each pair needs matching inputs. Supply optional `human_minutes` in code, baseline and candidate order. Add up to two further rounds per case using `additional` with fresh recording IDs for both versions and optional effort. Every case needs the same number of rounds.
2. Check the plan digest, counts and recorded costs. An optional `soft_usd` is a canonical decimal string. Missing prices leave `usd_estimate` null and retain a known subtotal. A `benchmark` request must repeat the cases and threshold with the preview digest. Unknown or excessive cost requires explicit `accept_unknown_or_over=true`.
3. The [recorded comparison](eval-analysis.md) checks a plain rule and two saved outputs sequentially. Limits are eight cases, 36 slots, four attempts and 400 events per recording. It starts no graph, model, publication, trigger or external write. Each completed triple checkpoints progress. Send `stop` with the benchmark key to freeze an unfinished report. A late checkpoint cannot undo cancellation. Inspect each regression, first-round passes, passes on every round and missing observations. Model identity is unverified. This exercise supplies no live qualification.
4. Inspect the latest assessment per attempt. A single example is a hypothesis. Use `confirm` or `reject` with the observed `cause_id` and a non-sensitive reason code. Changed evidence requires a new decision. A `handoff` takes a confirmed cause, benchmark key, identical cases and threshold. The server rechecks the target, at least one independent control, complete costs and effort, the fix and candidate passes. The receipt identifies the proposed change and sources for separate graph review. A person must prepare the change, review a separate PR and decide on release.
5. After explicitly pinning another active version, reopen the earlier cause. Follow-up considers up to eight recent runs created since the pin and eligible assessments of new production tasks. Missing observations cannot establish improvement. A rollout or a short sample cannot establish pilot benefit.

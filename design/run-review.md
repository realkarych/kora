# Review a saved run

Open **Task waits and process review** on the current run in Console. An engineer can see what is waiting, who can act and which observations support the diagnosis. A graph author can open another run from the version sample, evaluate a retained result, export a draft, compare recordings and review a suspected cause. Publication approvals stay in Inbox. See the [CI walkthrough](../examples/ci-decision/README.md#review-a-recorded-answer) and [view definitions](console-workflow-views.md).

## One run, two operations

| HTTP under `/api/v1/namespaces/{ns}/runs/{run}/review` | CLI with `--namespace NS --json` | Operating MCP tool |
| --- | --- | --- |
| GET returns `RunReview` | `kora eval review RUN` | `kora_run_review(namespace, run_id)` |
| POST accepts `ReviewCommand` and returns `ReviewReceipt` | `kora eval review RUN --action` reads JSON on stdin | `kora_run_review(namespace, run_id, command)` |

The server publishes the [wire types](../src/kora/models/run_review.py) in OpenAPI when saved results are available. The same-origin Console route uses the session and requires CSRF protection on POST. Requests take at most five seconds with up to 64 KiB of JSON and a 512 KiB response. Reads neither call a provider nor write data.

Read permission exposes [timings](run-analytics.md) and cost coverage for the selected run and up to seven recent production peers of the same version. Each journal covers at most 400 events. An open wait has no known end. The sum of work across branches can exceed elapsed time. Transcript access also exposes up to 16 recent retained entries for the selected run and groups derived from the sample. The API rechecks authority before delivery.

Every command requires Operator and transcript access. Use a stable, non-sensitive `key` and an `operation` object. A saved key binds the actor and full command to the selected run. Retry an uncertain request unchanged. Changing the payload under a saved key conflicts. A different key requests new work. Drafts and previews leave no saved entry.

Only finished production recordings with a known, live retention snapshot qualify. The API checks the persisted trigger, version and evaluation or experiment links. It excludes reruns, trial versions and unrecognized origins. Every source must belong to the authorized namespace. Derived records expire with the earliest applicable transcript or artifact deadline across all sources. See [storage](data.md#ordering-and-migration).

## Evaluate and curate

- `assess` takes a stable task reference, an expected behavior and optional `judge`. For `ci_decision`, check the action and a nonempty literal quote in the saved log. For the exact synthetic [checkout fixture](../examples/flaky-test/README.md), use `change` and check the saved edit on ordinary, missing and stale updates. A fixed sleep fails even if every ordinary run passes. No submitted code executes. A run's completion, its mandatory check and its advisory judgment remain separate.
- `draft` takes `case_id`, `task_id`, `revision` and `source`. It returns identifiers and digests with `reproducible=false`. Inspect the fixture, verify the revision and remove sensitive content before adding a [reviewed example](../src/kora/protocols/eval_cases.py) to Git. Record the partition, reviewer, label revision, expected behavior and sanitization outcome. The curator attests to reproducibility. The API checks live recordings against the supplied pins. It cannot certify Git review or fetch an arbitrary repository.

## Optional CI quote judge

The server defaults to disabled. To enable the narrow HTTPS adapter set all three server variables `KORA_REVIEW_JUDGE_URL`, `KORA_REVIEW_JUDGE_MODEL` and `KORA_REVIEW_JUDGE_TOKEN`. Use a trusted public HTTPS endpoint without user information, query or fragment. The token must contain 8 to 4,096 visible ASCII characters. The API registers it for diagnostic masking while serving. Each call resolves the configured host and refuses the entire answer if it includes a non-public address. The connection uses a checked IP while preserving the original authority for the Host header and TLS verification. Redirects and environment proxies are disabled. Each assessment still requires explicit selection. One call can run at a time per API instance. The server reserves the key before calling so an interrupted assessment stays unavailable on replay.

The [adapter](../src/kora/api/review_judge.py) sends a bearer-authenticated JSON request containing `model`, `request_digest`, `request` and `max_output_tokens=512`. The [request](../src/kora/engine/judge.py) contains the versioned question, run and event references, a checked action, an allowlisted literal quote and confirmed phrases from the synthetic log. Arbitrary log text, prompts, transcripts, tools, credentials from the run and case labels are excluded. An unavailable provider takes precedence over a failed check. Failed checks never call the judge.

The endpoint returns uncompressed `application/json` containing `JudgeReply` with the same digest, a typed verdict with rationale and citations, token counts and optional cost in microdollars. The API limits the response to 16 KiB, three seconds and 4,096 total reported tokens. It checks citations against the submitted facts and discards free text. The stored label, event reference, profile and usage support human review. This rubric is uncalibrated. It cannot turn a failure into a pass or approve a release.

## Compare and follow up

1. Submit `preview` with a `cases` array of reviewed `example` and `candidate_run_id` pairs. The first example anchors the route. Use distinct tasks in one partition and two pinned graph versions. Each pair needs matching inputs. Supply optional `human_minutes` in code, baseline and candidate order. Add up to two further rounds per case using `additional` with fresh recording IDs for both versions and optional effort. Every case needs the same number of rounds.
2. Check the plan digest, counts and recorded costs. An optional `soft_usd` is a canonical decimal string. Missing prices leave `usd_estimate` null and retain a known subtotal. A `benchmark` request must repeat the cases and threshold with the preview digest. Unknown or excessive cost requires explicit `accept_unknown_or_over=true`.
3. The [recorded comparison](eval-analysis.md) checks a plain rule and two saved outputs sequentially. Limits are eight cases, 36 slots, four attempts and 400 events per recording. It starts no graph, model, publication, trigger or external write. Each completed triple checkpoints progress. Send `stop` with the benchmark key to freeze an unfinished report. A late checkpoint cannot undo cancellation. Inspect each regression, first-round passes, passes on every round and missing observations. Model identity is unverified. This exercise supplies no live qualification.
4. Inspect the latest assessment per attempt. A single example is a hypothesis. Use `confirm` or `reject` with the observed `cause_id` and a non-sensitive reason code. Changed evidence requires a new decision. A `handoff` takes a confirmed cause, benchmark key, identical cases and threshold. The server rechecks the target, at least one independent control, complete costs and effort, the fix and candidate passes. The receipt identifies the proposed change and sources for separate graph review. A person must prepare the change, review a separate PR and decide on release.
5. After explicitly pinning another active version, reopen the earlier cause. Follow-up considers up to eight recent runs created since the pin and eligible assessments of new production tasks. Missing observations cannot establish improvement. A rollout or a short sample cannot establish pilot benefit.

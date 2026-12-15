# Execution and recovery

## Follow one attempt

| Point | What becomes durable | What may happen next |
| --- | --- | --- |
| Submit | The request identity, selected graph version and run | A retry of this request can find the original run |
| Admit | Readiness and capacity decisions for the run and its nodes | Eligible work can enter a worker queue |
| Claim | Attempt identity, owner, grant and deadline | The worker can obtain the exact authorized inputs |
| Execute | Runtime identity, checkpoints and observations | The supervisor can recover the original operation |
| Complete | Verified outputs, usage and the terminal outcome | The engine can release dependents whose requirements are met |
| Publish | Intended external action and its observed result | A lost response can be reconciled before another action |

A queue entry proves readiness for pickup. It does not prove that a worker launched, returned an artifact or published a change. A useful restart demonstration reads the **same saved result under the same run and attempt IDs** after the original process has exited. A second successful submission would test a different property.

## Scheduling

The [scheduler](../src/kora/scheduler/) repeatedly finds bounded sets of eligible work. The [engine](../src/kora/engine/) commits changes under the owning transaction. Concurrent schedulers must agree on one winning owner. A request waiting for capacity stays distinguishable from a failed launch.

ADR-0020 separates accepted backlog, logical run state and physical work. Count physical attempts until their execution actually ends. A pure approval, timer, admission or retry wait consumes no worker slot. Track any outstanding acceptance and target hold separately. Count a run only once against its graph's running-run limit even when several branches execute concurrently. Apply the graph limit across versions. Refuse excess backlog. Keep capacity charged during uncertain cancellation and cleanup. Do not hold a database transaction while waiting on an agent or a code host.

ADR-0021 splits an external observation into three steps. Capture the subject, inputs, current owner and observation token in a short transaction. Call the provider outside it. Apply the result in another short transaction only if the original subject and token are still current. Discard late results that no longer match.

## Attempt ownership

An attempt represents one runtime submission and is the unit of usage accounting (ADR-0007). Distinguish the identity of a run, the instance of a node within that run, the attempt and its current grant. A repeated delivery of the same claim must not start a second workload. Distinguish worker liveness from progress inside the agent. A live worker can supervise a stalled model session. Apply the configured stall deadline independently. Loss of a heartbeat means the owner needs investigation. It does not establish that its process has stopped.

ADR-0017 binds work to a persistent execution domain and records ownership before handing out authority. Identify the original attempt, its runtime and the resources it controls. After a crash, recover from the journal and inspect that execution. Require proof that an old execution has ended or has been prevented from acting before allowing replacement. If proof is unavailable, keep the outcome unresolved and visible. A different process with the same worker name does not inherit authority.

ADR-0022 uses the earliest applicable attempt, run and enclosing deadline when execution starts. Save the effective deadline. Heartbeats, retries of the same request and restarts cannot extend it. The nominal interruption point is the deadline and the nominal forced-stop point is 30 seconds later. Neither timestamp proves physical termination. On timeout or cancellation stop the workload, verify cleanup, settle usage and retain the cause. Never advance dependent nodes with unverified output.

## Choosing a retry

| Situation | Action |
| --- | --- |
| Client lost a response | Reuse the original request identity and recover the accepted result |
| Same physical attempt may still be active | Inspect its original grant and execution. Do not dispatch another copy |
| Terminal attempt needs another solution | Create a new attempt with an explicit strategy and remaining budget |
| Candidate changed during approval | Invalidate the request and regenerate the candidate evidence |
| Provider reports a temporary limit | Record the limit and follow its reset policy. Do not ask the agent to improve its answer |
| Provider has no usable credentials or funding | Surface a configuration problem requiring intervention |

`fresh` starts from the declared revision. `resume` needs an explicit provider capability and the original session handle. `fresh_with_feedback` starts a new workspace from the previous attempt's saved revision and carries attributed review feedback. Keep earlier attempts and their costs. Revisit downstream results that relied on changed inputs. Never transfer an approval to new evidence.

ADR-0024 distinguishes rate and quota limits from bad model output. A confirmed infrastructure interruption or a provider limit does not spend an agent retry. A wait for a reset must have a deadline. Keep actual usage even when the retry counter stays unchanged. Preserve the provider's reset time when it supplies one, scope, model and harness binding. Apply limits across the relevant group. Keep vendor-specific signals in the adapter.

## Lost publication response

Suppose GitHub accepted a draft PR and the worker stopped before it saved the response. Check the original repository, base and head identities, pinned revisions, prior dispatch and provider observations. Include closed and merged matches during reconciliation. A shared bot name or a matching branch alone cannot prove who created a PR.

Preserve an ambiguous result if attribution, completeness or finality remains uncertain. A person should see what is known and which action is withheld. Never issue a blind second create. Reuse a verified result exactly. A later upload failure cannot erase a completed external effect.

## Implementation anchors

- [Run promotion](../src/kora/engine/run_promotion.py), [attempt claims](../src/kora/engine/attempt_claims.py), [lease recovery](../src/kora/engine/lease_recovery.py), [completion](../src/kora/engine/completion.py) and [retry policies](../src/kora/engine/graph_retry_policies.py).
- [Local supervisor](../src/kora/plugins/runtime/local/supervisor.py), [registry](../src/kora/runner/registry.py) and [GitHub integration](../src/kora/plugins/vcs/git/github.py).
- [Claim replay test](../tests/engine/test_first_grant_and_replay_are_complete_and_replay_is_read_only.py) and [publication refusal tests](../tests/plugins/vcs/test_github_change_request_refusals.py).

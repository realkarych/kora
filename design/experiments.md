# One synthetic support queue

Use this exercise to rehearse a decision on the [recorded team stand](../examples/support-topic/evals/README.md). Use the published name of the protected single-step Codex classifier, for example `kora experiment show return_routing`. The queue shares the paired plan’s graph ID, namespace and checker `support_topic.exact.v1`. The instructions and critical stop use the fixed topics `billing`, `delivery` and `other`. Pi candidates, graphs with human input and other checkers are outside this queue. The recorded worker uses synthetic prompts and fixed replies. Keep customer messages, provider credentials and live traffic out of the stand.

## Start from a passing pair

1. Confirm and run a [paired plan](evals.md#paired-staging-evaluations). Check the exact inputs, evidence, cost coverage and eligibility for release. The working default remains A.
2. A named decision maker with current Editor, Viewer and transcript access chooses **Plan experiment** on the passing report. The candidate author, original suite submitter and plan submitter cannot authorize the series. Designate a separate Inbox reviewer who also meets these independence checks.
3. Freeze an ordered list of 2–48 synthetic first messages. Include every eligible ticket in order, even when the text repeats. Match the full rendered prompts for **both** versions against the pinned worker profile before opening intake. A profile holds at most 128 distinct replies. Reuse of a rendered prompt does not create a new response in the map.
4. Choose a hypothesis, intake duration of 1–10,080 minutes and release role. **Required** keeps A unless B earns a recommendation. **Descriptive** allows a separate human decision with explicit uncertainty when mandatory safety and evidence checks pass. A critical error blocks either path. Authorization alone never changes the default.

One series can be open per graph. Its binding includes the plan and paired evidence digests, both immutable versions, selection and graph account revisions, recorded profile, maker and reviewer grants, ordered source digests, budgets, windows and rules. The underlying plan pins the installation policy and worker checks. A graph and trial prompt can have only one series, even if another plan creates a new trial version. Another plan cannot replace A during intake or while a valid report awaits sealing, including after cutoff.

An unsealed series becomes obsolete when the evidence expires, the selection or graph account advances to a newer revision, or a pinned maker or reviewer loses the required grants or their recorded qualification changes. Before a different candidate can proceed, the server checks the original binding and receipts, matches every ticket to its run and verifies that all runs and attempts have settled. A temporary worker failure, missing evidence, a stop flag alone or a missed cutoff cannot free the queue. A fresh passing pair and current rights are still required.

Disabling the graph account makes finished paired reports stale. They remain readable until expiry, but cannot authorize a new series or a release. Outstanding tickets must still settle.

Retiring an obsolete series preserves its assignments, receipts and critical stops. It leaves the default unchanged and creates no result. The original trial prompt stays blocked even under a new plan. Only a separate release decision can change the default. Once the selection changes, the experiment view for the new selection is empty until another series starts. Old evidence is never returned through that view.

## Deliver and review

An Operator chooses **Experiments** and explicitly delivers the next first message. Use a persistent opaque 32-character lowercase hexadecimal ticket code and a separate idempotency key. Only the first message enters graph parameters. Two distinct tickets may have identical text. The queue relies on the upstream issuer to keep a stable code per independent ticket. It cannot deduplicate ordinary launches or detect a new code issued for the same incident.

The server locks admission, verifies the actor, paired evidence and both variants, checks the next input and reserves capacity before drawing a fair random bit. It commits one assignment, input, pinned run and receipt together. Exact replay by the same actor with current rights and binding returns the receipt, including after a lost response, restart, stop or run failure. Reusing a ticket with a different key or changing the body under a key fails. Never redraw a failure. Ordinary launches, open forms, weekly schedules and webhooks retain their existing selection rules.

There is one run at a time. Intake waits for a free namespace and yields to paired work. Each run allows one attempt, 32 events and a 30-second turn. The scheduler requests cancellation after ten minutes without completion. A retry cannot add another observation. If the recorded worker shuts down during an eligibility check, the pending assignment stays in place for revalidation after restart. The same recorded-only claim and dispatch checks apply to A and B after restart. Unsettled work retains its capacity charge.

An Operator who sees the assigned arm and run ID cannot selectively cancel that ticket. Ordinary cancellation preview and cancellation return 404 for either arm, even with a current revision. The scheduler can still cancel a ticket for timeout, lost eligibility, a resource limit or a critical error. Ordinary runs and paired evaluations retain their cancellation controls. Cancelling a paired evaluation run blocks that evaluation from passing.

The responsible maker or an Operator may pause, resume while eligible, or stop permanently. Stopping intake preserves existing assignments. Sixty total pause and resume actions leave room within 256 receipts for authorization, 48 deliveries, three label revisions per ticket, stop and finalization. Default, account, grant, policy, worker or evidence drift invalidates approval. Resume checks the latest run even if the scheduler has yet to observe its completion. A discovered stop persists and the server refuses resume without issuing a receipt. Any accepted billing label paired with an answer of other is critical. That stop remains the reason for cancelling an outstanding run even if a grant lapses or a limit is reached. A correction cannot erase that stop, even when a label arrives before the response.

Only the designated reviewer with current Viewer, transcripts and approve grants can open **Blind labels**. The server sends the first message, instructions, opaque item ID, deadline and revision. The reviewer chooses a topic without seeing the assignment, recommendation, answer, price or other labels. Up to two corrections append to the initial label within one day of assignment. Each save checks the previous revision. The last label in the window counts. A distinct queue keeps ordinary Inbox approvals independent. Experiment runs stay out of ordinary run discovery and evidence views.

The server retains assignment and label receipts with identity, time and source digest. The assignment links the version and run to its verified response fingerprint. Audit events carry codes and digests. Source text stays in the original run input. The final report and correction history require transcript access, and only the responsible maker receives the history. The original evidence expiry applies to the entire exercise. Choose a cutoff strictly before that expiry. The API refuses stale evidence and never renews retention.

## Read the result once

The cutoff is one day after intake ends, including when intake fills or stops early. The responsible maker seals the report once after the cutoff and worker settlement. The server revalidates the original evidence on reads and release. There is no interim score or automatic promotion.

For each arm divide correct responses finished within ten minutes by **all assigned tickets**. Failures, cancellations and late responses remain in the denominator. Report unassigned tickets separately, along with label coverage, missing labels on timely answers, incorrect answers, mean response time and all-attempt cost coverage. Cost per confirmed correct answer needs a positive count and complete priced evidence. The recorded worker can report partial usage without a dollar estimate. A plan requiring full prices blocks release when prices are unavailable.

With `y` correct, `u` timely but unlabeled and `n` assigned, the rate lies in `[y/n, (y+u)/n]`. Bound B minus A using the lower endpoint of B minus the upper endpoint of A, and vice versa. For 14 correct and two unknown out of 20 on A, and 16 correct and one unknown out of 20 on B, the rates span 70–80% and 80–85%. The difference spans 0–15 percentage points. These are bounds on missing information. An empty arm has no rate. Unverified technical evidence prevents a definitive comparison and blocks both release paths.

For fully observed nonempty arms, report the raw difference separately from the 95% Agresti–Caffo interval. Add one success and one failure per arm. With adjusted proportions `p` for A and `q` for B, use `q - p ± Φ⁻¹(0.975) × sqrt(p(1-p)/(nA+2) + q(1-q)/(nB+2))`. Leave the endpoints unclipped. For 14/20 against 16/20, the raw difference is +10 points and the interval is about −17.09 to +35.27 points. This is inconclusive.

For the two-sided exact 50/50 allocation check, double the binomial lower tail through the smaller arm count, capped at one. A p-value below 0.05 blocks a recommendation. Require the planned intake, complete labels, reliable evidence, no safety or resource stop and a strictly positive interval lower endpoint to recommend B. The calculation assumes independent tickets without shared incidents or interference. The small synthetic exercise verifies implementation behavior. It cannot support a 294-per-arm study or an inference about real users.

## Reproduce offline

With the [development environment](verification.md#local-checks), an available test PostgreSQL service and the pinned Chromium shell, run these commands from the repository root. Use `sqlite` alone for a single-engine rehearsal.

```sh
export KORA_BUILD_OFFLINE=1
export KORA_TEST_DATABASES=sqlite,postgresql
uv run --no-sync pytest -q tests/team_authorization/test_experiment*.py
pnpm --dir web build
uv run --no-sync pytest -q tests/team_authorization/browser_experiments.py
```

The [shared test stand](../tests/team_authorization/experiment_stand.py) supplies deterministic draws at the server boundary. Equal recorded responses provide the A/A control in the [recovery tests](../tests/team_authorization/test_experiment_recovery.py) and [cancellation tests](../tests/team_authorization/test_experiment_cancellation.py). Different responses exercise A/B in the [API and client journeys](../tests/team_authorization/test_experiments.py). Both use the real scheduler, persistence, dispatch and evidence readers. Production composition uses server entropy.

Run the [decision tests](../tests/team_authorization/test_experiment_decisions.py) to check the statistics and the separate human release step. The [stop tests](../tests/team_authorization/test_experiment_stops.py) cover action limits and critical corrections. The [revocation tests](../tests/team_authorization/test_experiment_revocation.py) check that a critical error still stops a running ticket after access changes. The [intake tests](../tests/team_authorization/test_experiment_intake.py) cover timeouts and revoked access. Check [account changes](../tests/team_authorization/test_experiment_accounts.py) and [disabled accounts](../tests/team_authorization/test_experiment_disablement.py) for the conditions that keep old results readable and block release. Separate tests verify [worker shutdown](../tests/team_authorization/test_experiment_lifetime.py) and [database upgrades](../tests/team_authorization/test_experiment_migration.py).

The [Chromium exercise](../web/tests/browser/team-experiments.ts) uses the built Console and three disposable authenticated sessions. A same-origin Node relay verifies the loopback server certificate against the fixture CA. It derives missing fetch-site metadata from the browser frame and request origins. This exercise covers actions after sign-in. The [installed browser tests](verification.md#team-release-in-chromium) cover OIDC login. The [layout checks](../web/tests/browser/experiments.ts) exercise keyboard delivery, missing data and corrections with light and dark themes.

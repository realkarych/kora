# Reading run history

The [run review API](run-review.md) supplies a bounded version sample to this calculation. The [engine calculation](../src/kora/engine/run_analytics.py) operates on a caller-selected period and a single pinned graph version. It has no storage or transport. The caller supplies the currently allowed run IDs, [events](../src/kora/models/run_events.py) and optional [cost snapshots](../src/kora/models/run_cost.py). Only allowed runs contribute to counts, costs and example links. Recheck access when opening a link. The calculation needs no [attempt trace](attempt-trace.md), including its outline. It retains no actor, prompt, log, model response or validation diagnosis.

Supply one journal per run, combining its retained pages. Mark known gaps with `partial`. The current page key orders events within the run. Timestamps only measure intervals. Identical event replay and repeated equivalent run observations count once. Incompatible identities, competing terminal outcomes and inverted intervals fail the calculation. Missing endpoints leave intervals unknown. Step totals sum observed intervals and report the number of incomplete steps. Open approval and worker waits are separate from measured durations.

## What time means

- Logical elapsed time runs from creation to the terminal run event. Physical work can finish after cancellation. Each attempt has its own queue and claim. A retry preserves the failed attempt.
- Worker queue time runs from `node.queued` to `attempt.claimed`, or to cancellation for an unclaimed attempt in a complete journal. Claim to physical completion measures occupied execution time. Subtract explicit waits on that step. The journal does not measure CPU time.
- Approval requests and responses, expiry, invalidation or cancellation delimit review waits. Each response needs recorded review minutes on the same step for the run's human effort to be known. An explicit zero counts. Supply observed CI, dependency and next-action waits, manual effort and rework separately. Use authorized observations on the same clock. Leave unexplained gaps unclassified.
- Sum work across attempts. Take the union of intervals for elapsed active time and for each wait category. Different branches can wait for different reasons while another branch executes. Use `waiting_without_work` for the union of waits outside all active intervals.
- Branch choices resolve local names within the same iteration. The reserved action `$fail_attempt` keeps its name in every iteration. Selection share uses only observed choices at that source. Supply other traversed edges from confirmed dependency evidence. Adjacent events alone establish no edge.

## Outcomes and cost

Use explicit task links for distinct task counts. A successful run with recorded rework keeps both facts. Only completed production runs pass the origin filter for automatic feedback. That filter grants no right to read evidence or start another run.

Use the [saved accounting rules](data.md#cost-of-one-useful-result). Keep coverage separate from pricing, retain the known USD subtotal and leave the total absent when prices are missing. Count the run snapshot once. Step and attempt amounts are breakdowns. A missing attempt row makes coverage unavailable and preserves the observed subtotal. Group charges by origin before comparing production with evaluation, checking, judging, improvement and experiment work.

The [pilot calculation](../src/kora/engine/pilot_effort.py) takes one explicit acceptance observation per assigned task. Include all active person-minutes across contributors, retries, failed work and corrections. Add shared setup and maintenance once. Missing effort or uncertain acceptance suppresses the ratio. With zero accepted results, retain the effort and count without division. The [offline examples](../tests/engine/test_run_analytics.py) cover these rules.

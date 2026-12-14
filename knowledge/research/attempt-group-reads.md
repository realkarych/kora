# One-pass reads of stored attempts for a verified node group

The [group reader](../../src/kora/db/attempt_group_reads.py) implements one internal observation for [#2388](https://github.com/realkarych/kora/issues/2388) under the [attempt access plan](../specs/attempt-inspection.md#4-cursor-finite-work-and-access-plan). No route, CLI command, MCP tool or worker uses it. No schema or admission change is required for this input.

## Ownership and completeness

The caller supplies one single-use scope over a timed database snapshot. It already holds authority, checks all node identities against one namespace and run in that snapshot, and lends the connection, the immutable group and the original remaining allowance. It must propagate failures and settle the snapshot on exit. The caller owns the [five-second and 100,000-row limits](../specs/bounded-read-projections.md), including acquisition and prior charges. The operation has no authority to discover nodes.

[The queries](../../src/kora/db/attempt_group_queries.py) use the existing unfiltered `ix_attempt_run_recovery(node_instance_id,recovery_required,id)`. Each candidate belongs to exactly one node and saved flag. A fresh range has no artificial minimum. A bounded range keeps `after < id <= ceiling`. A full branch advances strictly past its greatest validated ID. A shorter branch proves exhaustion. Admission partitions at most 100 remaining rows into positive quotas before dispatch. Even a final empty probe requires available quota.

- SQLite probes each node's first flag, first flag above zero and first above one independently of ID bounds. Numeric ordering exposes invalid low values and fractions between zero and one. Larger values, nonnumeric text and blobs sort above one. The native expression checks the storage class and bounds the result. Probes and ranges use the covering index without opening the attempt table.
- PostgreSQL uses a non-null boolean. Each lateral seek fixes the node by equality and constrains both ends of the ordered flag range to the same value. A present ID bound participates in the corresponding (flag, ID) comparison. Keeping these keys together matters. Simple equality on both leading columns let a generic plan scan the primary key and discard other flags. Comparing the entire three-column tuple at both ends let another plan scan by attempt number and sort before admission. Both cases are retained as regression workloads.
- Both engines check the canonical ID natively before transfer. Corruption produces a charged invalid witness. No prefilter silently removes it. Returned rows, including guard witnesses, rejected matches and lookahead, spend the original allowance before reduction. Native index visits and buffer activity are separate from that charge.

For N nodes and A eligible attempts, there are at most 3N SQLite guard seeks and A + 2N candidate seeks. Every full seek consumes at least one new ID. One group, one active position per node, one batch of at most 100 and a selection of at most 100 triples plus one extra ID suffice. The maximum advances before the optional saved-flag predicate. The smallest matches survive independently of arrival order. Only the final detached observation escapes after positive completion, successful return of the original connection and a final cancellation and deadline check. Failure discards the selection and preserves spent work.

The future run owner must apply the remaining source predicates to the private candidate batches before final selection, charge all source rows and hold one selection and maximum across groups in one snapshot. Group maxima and truncated group answers cannot stand in for that operation. Scoped node enumeration, physical admission for wider sources, hydration, public continuation and activation remain [dependencies of run-wide inspection](../specs/attempt-inspection.md#6-dependencies-and-acceptance).

## Local evidence on 2026-12-14

The focused run used the implementation and tests in this change on base `d4b816cc`, macOS 27.2.1 arm64, CPython 3.11.17, SQLAlchemy 2.1.5, kora SQLite 3.54.1 and PostgreSQL 16.15. Run `uv run --no-sync pytest -q tests/db/test_attempt_group_{reads,native,lifetime}.py` in Bash with both fixture databases. All 49 cases passed. The [membership tests](../../tests/db/test_attempt_group_reads.py) include isolated HTTP and Scheduler admission, historical attempts, concurrent changes and stored corruption. [Lifetime tests](../../tests/db/test_attempt_group_lifetime.py) hold a later batch and the original checkout return separately and cover native interruption, failed restoration, repeated cancellation, expiry and shutdown.

The [native tests](../../tests/db/test_attempt_group_native.py) compare the actual statement bindings and replayed rows in unchanged storage against independently read membership. Replay and plan capture take place outside the measured operation. The 5,000-attempt case has a true flag at zero-based positions 1, 48, 95 and so on. The 101st such match is at 4,701. Both observations traverse the same complete source. A third observation uses a late interval containing twelve candidates. The 100-node cases use 450 candidates, a wide saved value and 3,000 unrelated nodes across two namespaces. The tests also cover widths 1 and 50 and all three supported SQLite text encodings.

| Observation | SQLite rows / statements / VM steps | PostgreSQL rows / statements / index loops / buffers |
| --- | --- | --- |
| 5,000, both flags | 5,002 / 54 / 262,996 | 5,000 / 51 / 51 / 460 |
| 5,000, only true matches | 5,002 / 54 / 262,996 | 5,000 / 51 / 51 / 460 |
| Late interval of 12 | 14 / 5 / 921 | 12 / 2 / 2 / 6 |
| 100 nodes, full | 650 / 11 / 53,973 | 450 / 8 / 650 / 1,750 |
| 100 nodes, late interval of 14 | 214 / 7 / 20,298 | 14 / 4 / 214 / 442 |

Counts exclude the already charged parent checks. PostgreSQL custom and generic plans had the same loop and buffer counts here, with both bounds inside the index search and no residual filtering or sorting. SQLite VM inspection showed only the covering index opened for this source. With actual earlier reads spending all but the guards and a full batch, the reader stopped at row 100,000 and refused before another dispatch. The measured plans, steps, buffer counts and timings are local diagnostics. The blocking properties are bounded access and workspace, exact membership and charging, refusal on incomplete work and actual release. No process memory or cross-platform speed guarantee follows.

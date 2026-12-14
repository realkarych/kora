# Observing admission and execution together

On 2026-12-13 the [combined graph read](../specs/graph-list.md#6-delivery-and-evidence) was exercised on macOS arm64, CPython 3.11.17, SQLite 3.54.1 and PostgreSQL 16.15, on ordinary metadata schema `run_event_metadata_0034`. The [approved scope](https://github.com/realkarych/kora/issues/2336#issuecomment-7671275513) covers one selected batch. Run the tests with `uv run --no-sync pytest -q tests/db/test_graph_run_observation*.py tests/db/test_graph_physical*.py`.

## Saved state

`test_graph_run_observation_preserves_pin_through_admission` registers a worker, deploys and triggers twice over HTTP and lets the Scheduler fill one slot. The second run has three top-level nodes. The same saved run and version survive another deployment with a distinct description. All unlisted node states have count zero.

| Observation of the second run | Pending | Waiting | Queued | Open admission | Physical work |
| --- | ---: | ---: | ---: | ---: | --- |
| Promotion | 3 | 0 | 0 | 0 | No |
| Occupied slot, before and after the new deployment | 2 | 1 | 0 | 1 | No |
| Same snapshot after Claim refusal and Scheduler restart | 2 | 1 | 0 | 1 | No |
| Fresh snapshot | 2 | 0 | 1 | 0 | Yes |

The satisfied wait and its earlier `node.waiting` event remain stored. A new read sees neither as open work. Separate stored cases cover shared and retired versions, all ten top-level states, attempts in body instances, closed waits during settlement, mixed open kinds, mismatched owners and malformed scalars. A positive physical or admission count rules out a human-only frontier. Two negative results leave the frontier unproved.

## Cost and lifetime

Each input spends three owner probes, even for a repeated graph or version. The pin is matched by run ID and reads the saved native positive integer. The existing [node and attempt seeks](graph-physical-work.md) retain their native order. Every admitted node, open wait and attempt consumes one further row from the same allowance. Open wait probes reserve room for two rows per node to detect ambiguity, with at most 50 such nodes and 100 rows per statement. At one remaining row, a match cannot establish uniqueness. The read refuses if the allowance runs out before it proves exhaustion. SQLite seeks `ix_wait_open_owner` by node. PostgreSQL uses `ix_wait_node_status` on both node and open status in the grown fixture under forced custom and generic plans.

`test_graph_run_observation_bounds_native_work` starts with one waiting node, one open wait and one attempt per selected run. The selected growth adds 120 waiting nodes and 120 open waits to the first run. History adds 3,000 satisfied waits on one selected node. The wide case stores 256 KiB of text in each of the selected IR, execution contract, consumed versions, wait reason and observation. The final phase also adds 1,500 unrelated runs with nodes, attempts and open waits in each of the same and a foreign namespace and 1,500 graphs with versions. Added rows are fixtures for access paths. They do not model Scheduler eligibility.

| Phase | Runs | Charged rows | SQL calls (waits) | Largest variable result bytes | SQLite VM steps | PostgreSQL shared blocks custom / generic |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Initial | 1 | 6 | 4 (1) | 63 | 535 | 14 / 14 |
| Initial | 50 | 300 | 4 (1) | 3,150 | 31,436 | 700 / 700 |
| Initial | 100 | 600 | 7 (2) | 6,300 | 71,282 | 1,570 / 1,570 |
| Selected growth | 1 | 246 | 9 (3) | 6,905 | 30,983 | 750 / 750 |
| Selected growth | 50 | 540 | 13 (5) | 6,912 | 63,551 | 1,640 / 1,640 |
| Selected growth | 100 | 840 | 16 (6) | 6,912 | 101,756 | 2,944 / 2,944 |
| History and wide values | 1 | 246 | 9 (3) | 6,905 | 30,983 | 508 / 508 |
| Final | 1 | 246 | 9 (3) | 6,905 | 30,984 | 647 / 647 |
| Final | 50 | 540 | 13 (5) | 6,912 | 63,552 | 1,730 / 1,730 |
| Final | 100 | 840 | 16 (6) | 6,912 | 101,759 | 2,934 / 2,934 |

SQL calls exclude SQLite's encoding check. The largest statements without bindings were 105,555 bytes on SQLite and 759 on PostgreSQL. Variable bytes sum UTF-8 strings and binary values in one replayed result, excluding integers, framing and driver overhead. VM steps use a per-instruction progress handler on replay. PostgreSQL counts shared hits plus reads at each prepared plan root. The test replays captured statements outside the measured catalogue call.

For the nine one-run queries on the final SQLite fixture, a separate diagnostic used two closed copies. One copy replaced the five wide values with empty objects or nulls. Python SQLite 3.53.1 queried `dbstat` on the immutable copies and found 128 version, 64 node and 128 wait overflow pages in the wide copy and none in the other. The SQLite 3.54.0 CLI opened each copy afresh in immutable mode and replayed the same expanded bindings. Both yielded 57 cache misses, 636 hits and 29,987 VM steps. The [earlier page cost for wide parameters and handles](graph-physical-work.md) still applies. These diagnostic numbers cover the stated layout and workload only. Revisit selected row width if a combined page cannot meet its read budget.

The checked constraints are index access, selected values, bounded transfer, shared budget and actual release. During a blocked wait read, a SQLite native barrier or PostgreSQL table lock exercises deadline, cancellation and shutdown. Tests observe result closure, rollback and checkout return or owner shutdown. The caller retains the snapshot until exit. The public route, authentication and complete catalogue capacity remain outside this evidence.

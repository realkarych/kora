# Physical work in the graph catalogue

The [approved read under #2331](https://github.com/realkarych/kora/issues/2331#issuecomment-7670946341) supplies one exclusion from the [human-only category](../specs/graph-list.md#2-response-and-run-categories). A saved running run with no physical work can still have other actionable work. The caller must prove a nonempty frontier of current, unexpired human decisions before assigning that category.

## Scope and method

Measured on 2026-12-13 on macOS arm64 with Python 3.11.17, the repository SQLite 3.54.1 driver and the pinned PostgreSQL 16.15 container. Both ordinary databases used the existing `run_event_metadata_0034` schema. The three `tests/db/test_graph_physical_*.py` modules exercise real reads. Run them with `uv run --no-sync pytest -q tests/db/test_graph_physical_*.py`. The native test saves observed rows, statements and work in its temporary `work.json`.

Each selection reserves three point reads for the namespace-owned graph, running run and version. The reader partitions the smaller of 100 and the remaining allowance among active owners. Each branch seeks by the parent and then by native node path or attempt number. The first seek includes the first key even when it is malformed. A full branch resumes strictly after its last key. Empty owners leave the batch. Shared allowance pays for each returned node and attempt, including old and superseded attempts. Refusal discards all provisional answers. For a run with one node and 101 attempts, an allowance of 106 establishes exhaustion after charging 105. At 105 the last branch is full and the answer remains unproven.

SQLite uses the existing unique indexes and a compound statement of limited seeks. PostgreSQL uses a lateral seek per input key with the same aggregate cap. The driver receives at most 100 domain rows in one result. A node row contains the selected run ID, a path of at most 2,048 characters and the node ID. SQLite bounds the path at 8,192 native bytes before conversion, preserves its native bytes for ordering and decodes in the database encoding. The attempt projection contains the selected node ID, number and three finite decisions. Invalid required values cause refusal even after an earlier positive fact. No document is transferred. Only the current bounded selections, seek positions, per-level batches and up to 100 run decisions are needed across reads.

## Work observations

The fixture starts with a node and attempt per selected run. The selected growth adds 120 nodes and 220 old attempts to the first run. The wide case places 256 KiB of text in each of the first run's parameters and its first attempt's recovery and handle fields. The final phase retains these values and adds 1,500 unrelated runs with nodes and attempts in each of the original and a second namespace, plus 1,500 unrelated graph/version pairs. The tests inspect actual statements, SQLite query plans and VM progress and PostgreSQL executed plans with buffers under forced custom and generic planning. Both PostgreSQL modes gave the same reported buffer counts. Statement counts exclude SQLite's encoding lookup.

| Selected runs | Phase | Charged rows | Statements | SQLite VM steps | PostgreSQL shared block accesses |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 | Initial | 5 | 3 | 359 | 10 |
| 50 | Initial | 250 | 3 | 21,136 | 500 |
| 100 | Initial | 500 | 5 | 50,673 | 1,200 |
| 1 | Selected growth | 345 | 8 | 27,251 | 277 |
| 50 | Selected growth | 590 | 11 | 49,773 | 923 |
| 100 | Selected growth | 840 | 13 | 77,692 | 1,776 |
| 1 | Wide | 345 | 8 | 27,251 | 277 |
| 1 | Unrelated growth | 345 | 8 | 27,251 | 294 |
| 50 | Unrelated growth | 590 | 11 | 49,773 | 1,134 |
| 100 | Unrelated growth | 840 | 13 | 77,694 | 2,183 |

**SQLite page cost.** Reading a later scalar from a selected row can traverse overflow pages belonging to earlier values. A separate diagnostic replayed the eight one-run statements with expanded fixture bindings on two closed copies of the final fixture. On one copy only, the wide parameters were replaced with an empty object and the handle and recovery values cleared. Python's `sqlite3` module (SQLite 3.53.1) queried `dbstat` on each immutable copy and found 64 run and 128 attempt overflow pages in the wide fixture and none in the narrow one. The macOS SQLite 3.54.0 CLI opened each copy afresh in immutable mode. Summed CLI statistics showed 257 versus 65 page cache misses, with 283 hits and 28,316 VM steps in each. The 192 additional misses occurred in the owner and first attempt queries. This separate engine observation illustrates why instruction counts cannot guarantee constant page work. The shared native deadline still applies. Revisit selected row width if the combined catalogue cannot meet its read budget.

The access paths and bounded results are checked. Raw page, buffer and instruction counts are diagnostics on these fixtures. No production latency, maximum physical page count or complete catalogue capacity follows from these numbers.

## Behavior and release

A real one-slot Scheduler, manual triggers and Claim refusal show an admission wait, a never-granted cancellation and a queued unassigned attempt. A separate Claim and lease recovery retain the unknown execution. Stored fixtures distinguish each independent blocker, a superseded attempt on a cancelled node, invalid scope, malformed scalars, native text ordering and a held snapshot versus a new one.

The reader owns the buffered SQL results. The caller retains its original snapshot and can still use it after success or a handled refusal. Native SQLite tracing and a PostgreSQL lock wait synchronize cancellation, expiry and concurrent shutdown. The database owner rolls back interrupted work, settles the original checkout and permits later use while open. An ambiguous PostgreSQL interruption keeps the [existing failure classification](../specs/scheduler.md#10-standalone-sqlite-versus-postgres). Public error mapping, exact category ranking and end-to-end page release remain with [#2019](https://github.com/realkarych/kora/issues/2019).

# Reading a retained run by ID

On 2026-12-13 the [single-run source](https://github.com/realkarych/kora/issues/2345#issuecomment-7672549464) was exercised on macOS arm64 with CPython 3.11.17, SQLite 3.54.1 and PostgreSQL 16.15. The initial checks used the ordinary metadata schema at `run_event_metadata_0034`. Run the cases with `KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest -q tests/db/test_known_run_observation*.py`.

On 2026-12-14 the same cases passed on both databases at `first_claim_catalog_0035`. Separately, `test_lost_http_claim_survives_direct_catalog_upgrade` recovered the original Claim after a lost response, the upgrade from 0034 and a process restart on both databases. On SQLite, `test_ordinary_upgrade_cli_preserves_receipt_from_wal` also checked that repeating the upgrade took zero steps and left the database files unchanged.

## Identity and execution state

`read_known_run_observation` takes the caller's timed read snapshot, authorized namespace ID, run ID and remaining allowance. It checks the run within that namespace, the graph in the same namespace and the exact version on that graph. A scoped miss returns no observation. A broken owner link or invalid required fact on a matching run raises `PhysicalWorkRejected` before descendant reads. No second existence query distinguishes absent and foreign IDs.

`test_known_run_survives_redeploy_and_restart` follows the second HTTP trigger in the [one-slot Scheduler case](graph-run-observation.md). It supplies only the two IDs to the reader. A subsequent deployment gets a higher version number. After Claim refusal, Scheduler recovery and database close and reopen, the run ID, graph ID and name, original version ID and number, creation and start times match the initial observation. Status stays `running` with no finish time. All unlisted top-level counts are zero.

| Observation | Pending | Waiting | Queued | Open admission | Physical work |
| --- | ---: | ---: | ---: | ---: | --- |
| Promotion | 3 | 0 | 0 | 0 | No |
| Occupied slot, before and after the new deployment | 2 | 1 | 0 | 1 | No |
| Original snapshot after Scheduler recovery | 2 | 1 | 0 | 1 | No |
| Fresh snapshot and reopened database | 2 | 0 | 1 | 0 | Yes |

This reaches a queued attempt. Worker completion and result recovery remain separate. Persisted edge cases cover the five lifecycle values, nullable times, retired versions, all ten top-level buckets and historical physical work in a body instance after cancellation. The [shared observation](../specs/graph-list.md#6-delivery-and-evidence) still accepts only selected running runs. Its physical-work flag includes uncertainty and recovery. Zero admission waits and no physical work leave settlement and the need for a person undetermined.

## Capacity and recovery after Claim

The [capacity and recovery checks](https://github.com/realkarych/kora/issues/2349#issuecomment-7673247417) use the same databases and include `tests/engine/test_run_settlement.py`. The [occupancy rules](../specs/data-model.md#131-exact-occupancy-predicates) count the run once for execution if any retained attempt is created, claimed, submitted, running or finishing. It contributes to namespace outstanding usage when pending, running, reserving execution or holding a target. The reader returns the saved nullable hold time even on a terminal run.

| Observation | Execution reserved | Outstanding | Recovery members |
| --- | --- | --- | --- |
| Running at an admission wait, before a queued attempt | No | Yes | None |
| HTTP Claim granted | Yes | Yes | None |
| Expired lease recovered, including after reopen | Yes | Yes | Granted attempt |
| Successful settlement with an unresolved attempt and hold | Yes | Yes | Original flagged attempt |
| Settled and released with the target key retained | No | No | None |
| Cancelled, only a stopped and superseded attempt flagged | No | No | Superseded attempt |

`test_known_run_recovery_after_claim_expiry` registers a Worker, claims through HTTP, advances the controlled clock by 120 seconds and applies lease recovery. It reads the same run and compares the recovery member with the granted attempt ID before closing and after reopening storage. The settlement tests exercise the real transition with seeded attempts for all five nonterminal statuses and compare the resulting observations with the admission queries. These are separate cases. They do not establish Worker completion or result retrieval.

Only the single-run traversal selects a bounded ID for flagged attempts. It counts every saved recovery flag and retains the smallest 20 matching IDs in ascending order across node and attempt batches. A larger count marks truncation. The sample case checks 0, 1, 20, 21 and 206 matches over 101 nodes, including a corrupt ID encountered after the sample fills. Membership conveys neither the full replacement barrier nor recovery authority. The [attempt operation](../specs/attempt-inspection.md#6-dependencies-and-acceptance) still needs its own filters, evidence, detail reads and continuations. The [run list](../specs/run-list.md#5-activation-and-verification) still requires set-based selection across a page.

## Current waits

On 2026-12-15 the [current wait cases](https://github.com/realkarych/kora/issues/2409) used SQLite 3.54.1 and PostgreSQL 16.15 at `first_claim_catalog_0035`. Run them with `KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest -q tests/db/test_known_run*.py tests/db/test_graph_run_observation*.py tests/db/test_admission_waits.py tests/engine/test_admission_wait.py`.

The selected observation counts open admission, approval, event, poll, retry backoff and timer waits on waiting instances at every depth. The [ownership rule](../specs/data-model.md#4-state-machines) closes the old row before replacement. A waiting instance can have no open row during settlement. The reader rejects a second open row, an unknown current kind or node status, and an admission tied to an attempt. It keeps the earliest non-null UTC admission wake, even when already due. A null minimum with a positive admission count means none has a scheduled wake. The time promises no start. The [catalogue](../specs/graph-list.md#6-delivery-and-evidence) still counts top-level admission waits only.

The one-slot Scheduler case compares the stored wake with `read_known_run_usage` in the same snapshot and follows the second run through queueing. The admission transition case refreshes the same row across a concurrent read, then closes it at expiry. Nested iterations, a preserved sibling, replacement and mixed kinds are stored database cases. Scheduler execution here covers only first-attempt top-level work.

The reader reuses the node batch and probes at most 50 waiting owners at a time, with room for two open rows per owner. Only the selected run needs wait details. The query guards the kind and nullable wake before transfer. Invalid non-null timestamps cause refusal. No reason, subscription, observation or evaluation error enters the result. SQLite uses `ix_wait_open_owner` and reads the table for the wake. PostgreSQL custom and generic plans use `ix_wait_node_status` for the owner and open status on the grown fixture.

With 101 waiting body instances the operation charged 205 rows and made three wait queries. The largest wait result held 50 rows. These figures held after adding 3,000 closed waits on one owner, 3,000 open waits in another namespace and four adjacent documents each containing 256 KiB of text. In the initial local run, SQLite steps changed from 17,643 to 17,644 and PostgreSQL shared block accesses from 202 to 305 in both modes. These measurements describe the wait queries only and are diagnostic. Blocking a wait read through the usage path exercised deadline, cancellation, rollback, reuse and shutdown.

## Saved admission explanations

On 2026-12-15 the [optional explanation read](https://github.com/realkarych/kora/issues/2421) used the same ordinary schema. Run `KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest -q tests/db/test_known_run_admission_reasons*.py tests/engine/test_admission_wait_reason.py tests/engine/test_admission_wait.py tests/engine/test_attempt_admission.py`.

With `include_admission_reasons=True`, the selected observation in `read_known_run_usage` adds `waits.admission_reasons`. Each current open admission wait contributes once to one of six counters. One counts recorded execution recovery. The other five distinguish global and namespace running attempts, graph running nodes and running runs, and runtime concurrency. Their sum equals this run's admission wait count across all levels. These are saved [version 1 explanations](../specs/data-model.md#admission-wait-reason-version-1). They carry no slot usage, limit, runtime name, version or blocker identity. They provide no additional right to inspect a shared scope.

The same wait can move from a capacity refusal to recovery without a new waiting event. A held snapshot keeps the original explanation. Clearing recovery on the attempt can bring the live recovery count to zero while the wait still records recovery. Expiry or successful admission closes the wait and removes its explanation. The live count and sample always come from the current attempt read. The counters cannot establish `next_action` or the live limiting policy.

An absent, old, inconsistent or unsupported required reason refuses the extended read. An exhaustive read with no current admission waits supplies six zeros. The default read leaves the extension absent and does not select reasons. The catalogue and sibling queries also omit them. Only the selected run's current admission owners in the existing wait batches qualify. The same [finite budget](../specs/bounded-read-projections.md#1-response-budgets-and-completeness) covers both the observation and the usage pass.

SQLite checks the storage class and a maximum of 8,192 native text bytes before returning a blob. Strict decoding covers UTF-8 and both UTF-16 byte orders. Before building a tree, the reader bounds nesting at three levels, objects at eight fields, arrays at 20 entries and decoded strings at 255 ASCII bytes. An escape counts as one character. The root, each opening delimiter and every structural comma and colon reserve 134 units each. This covers each value and key with a 32-unit slot, 64 base units and at most 38 units for a signed-domain positive integer. Each decoded string byte adds 12 units. The reader refuses above 16,384 units. It checks duplicate keys, exact positive integers, timestamp, closed field sets, canonical sample order and owner identity. The two largest writer cases use 750 and 736 canonical UTF-8 bytes.

PostgreSQL 16.15 limits indexed candidate rows before [header admission and separate expansion](https://github.com/realkarych/kora/issues/2421#issuecomment-7729336303). The stored and expanded JSONB limits are each 1,024 bytes. The maximal escaped runtime and recovery cases measured 534 and 796 expanded bytes respectively, plain and under both pglz and LZ4. One hundred admissible LZ4 headers can represent up to 26,112,400 transient expanded bytes before the raw check, excluding executor overhead. This bound does not predict process memory. Only bounded values reach native inspection. Counts are checked as exact numerics with zero scale. The driver receives an observation time and classification fields, including a scoped ID when needed to check the owner. No serialized JSONB, runtime name or blocker sample is returned by that query.

The native cases check 50 and 51 owners, three rows of headroom with dense matches, empty groups ahead of a single late match and 3,000 unrelated waits. Plan replay uses a separate diagnostic transaction after releasing the guarded snapshot. The existing snapshot owner retains cancellation, deadline, rollback and shutdown responsibility.

## Bounded work and release

One statement reserves three owner probes, including on a miss. The scoped run lookup and two correlated lookups use primary keys. SQLite guards scalar storage classes and widths before returning bytes in the database encoding. PostgreSQL excludes infinities and years outside the representable UTC range before timestamp conversion. Separate null predicates distinguish an absent start, finish or hold from an invalid value. Stored documents stay out of query results and errors.

`test_known_run_snapshot_and_plans` uses the existing growth fixture with 1,500 additional runs in each of two namespaces and 1,500 additional graphs with versions. It sets four selected run documents and the recovery document to objects each containing 256 KiB of text. One run with a single queued node and an attempt costs five rows and three statements, excluding the SQLite encoding check. The case checks SQLite seeks and PostgreSQL custom and generic plans. A second connection changes the run, node and attempt together. The original snapshot still observes queued work, the hold and one recovery member. A new snapshot sees failure with stopped execution, no hold and no recovery members. These checks cover admitted rows and indexed lookups. SQLite page reads can still grow with [earlier wide values in a selected row](graph-physical-work.md).

Each admitted node, open wait and attempt spends another row within the caller's [finite read limits](../specs/bounded-read-projections.md#1-response-budgets-and-completeness). The waiting case spends six rows. Seven remaining permit proof of exhaustion, while six leave a full last batch and cause `PhysicalWorkLimit`. The reader closes its results. The caller retains the snapshot and its original deadline. Native interruption tests block the owner statement with a SQLite trace barrier or a PostgreSQL table lock. They check rollback and return to the pool on cancellation and deadline, successful reuse and closure on shutdown.

## Usage across runs

The [usage cases](https://github.com/realkarych/kora/issues/2355#issuecomment-7674549106) use the same databases and the existing start and settlement paths. Run `KORA_TEST_DATABASES=sqlite,postgresql uv run --no-sync pytest -q tests/db/test_known_run_usage*.py tests/api/test_trigger_route.py::test_trigger_route_refuses_a_full_backlog tests/engine/test_run_settlement.py`.

| Committed observation | Namespace outstanding | Graph execution runs |
|---|---:|---:|
| Two HTTP starts accepted, backlog limit lowered from two to one, third start refused with API002 | 2, matching the refusal | 0 |
| Second run waiting without a reservation while a run on the earlier version occupies a slot | 2 | 1 |
| Successful settlement with an unresolved attempt and a retained hold | 1 | 1 |
| Settlement released the last hold and no reservation remains | 0 | 0 |

`read_known_run_usage` keeps the narrower single-run read available. A miss ends the read. A hit supplies the checked selection for a single unordered pass over the remaining runs of its namespace. Up to 100 checked selections from the same snapshot can share that pass. Their histories are excluded. The reader counts distinct runs across versions, using the same node and ordinal seeks for the siblings that require an execution check. A terminal run with only a hold contributes to backlog. A stopped terminal attempt with recovery required contributes to neither count. The tests compare the results with the admission predicates in the same snapshot, including across a concurrent commit.

Each sibling costs three rows for the run, its graph and its pinned version. The query limits the stream by the remaining allowance. Reaching that limit leaves exhaustion unproved. Before a nested seek, the reader charges the fetched batch and holds room for SQLite's next row. With SQLAlchemy 2.1.5 the asyncpg adapter can fetch 50 rows from an empty buffer. After nested reads, a smaller remaining allowance can therefore cause refusal before the next fetch even if few rows actually remain. The original five-second deadline and 100,000-row total cover the entire read. A selected run, one sibling, one node and 101 attempts consume 108 rows. With 109 available the last short batch proves completion. With 108 the read refuses.

`test_usage_namespace_seeks_and_widths` checks the namespace index and keyed graph and version probes with 4,001 unrelated runs and four excluded documents of 256 KiB each. The plans cover SQLite and both PostgreSQL plan modes on that fixture. They make no assumption about every data distribution. The 202-run case charges 614 rows and runs nested seeks while the sibling result is open. Interruption tests hold stream acquisition or a nested attempt query, check rollback and release on cancellation, deadline and shutdown, and check reuse after cancellation and deadline. PostgreSQL portals can survive result close until transaction rollback. The same physical connection has no named portal left on reuse.

The pass fixes the selected keys and contributions before its first suspension. Reusing the caller's list during the query cannot replace them. The portal error cases exercise a PostgreSQL statement timeout and a SQLite expression failure during initial fetch and refill. A PostgreSQL driver error at either stage follows the snapshot's [content-free unavailable refusal](../specs/scheduler.md#10-standalone-sqlite-versus-postgres), including SQLSTATE 57014. The tests then use the same physical connection again.

## Activation boundary

This private source grants no access. It adds no event, HTTP operation or client selector. The [ordinary run read](../specs/bounded-read-projections.md#4-normative-route-catalogue) still requires complete scalars, target and binding origin, current limits including the graph cap version, additional wait scopes and redaction, blockers, admission and recovery details, working references, selected original content and the [approved wait behavior](../specs/api-and-agent-surface.md#bounded-run-read-wait-adr-0002). The [run list](../specs/run-list.md) also needs filters, keyset paging and cost. Recovery links depend on [run-wide attempts](https://github.com/realkarych/kora/issues/1570). Each operation must preserve API, shared Python client, CLI, MCP and generated web client parity. Browser access separately requires current session, token and namespace authorization. A namespace choice alone cannot authorize a read.

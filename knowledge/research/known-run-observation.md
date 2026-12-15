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

## Bounded work and release

One statement reserves three owner probes, including on a miss. The scoped run lookup and two correlated lookups use primary keys. SQLite guards scalar storage classes and widths before returning bytes in the database encoding. PostgreSQL excludes infinities and years outside the representable UTC range before timestamp conversion. Separate null predicates distinguish an absent start, finish or hold from an invalid value. Stored documents stay out of query results and errors.

`test_known_run_snapshot_and_plans` uses the existing growth fixture with 1,500 additional runs in each of two namespaces and 1,500 additional graphs with versions. It sets four selected run documents and the recovery document to objects each containing 256 KiB of text. One run with a single queued node and an attempt costs five rows and three statements, excluding the SQLite encoding check. The case checks SQLite seeks and PostgreSQL custom and generic plans. A second connection changes the run, node and attempt together. The original snapshot still observes queued work, the hold and one recovery member. A new snapshot sees failure with stopped execution, no hold and no recovery members. These checks cover admitted rows and indexed lookups. SQLite page reads can still grow with [earlier wide values in a selected row](graph-physical-work.md).

Each admitted node, open wait and attempt spends another row within the caller's [finite read limits](../specs/bounded-read-projections.md#1-response-budgets-and-completeness). The waiting case spends six rows. Seven remaining permit proof of exhaustion, while six leave a full last batch and cause `PhysicalWorkLimit`. The reader closes its results. The caller retains the snapshot and its original deadline. Native interruption tests block the owner statement with a SQLite trace barrier or a PostgreSQL table lock. They check rollback and return to the pool on cancellation and deadline, successful reuse and closure on shutdown.

## Activation boundary

This private source grants no access. It adds no event, HTTP operation or client selector. The [ordinary run read](../specs/bounded-read-projections.md#4-normative-route-catalogue) still requires complete scalars, target and binding origin, current limits and usage, blockers, admission and recovery details, working references, selected original content and the [approved wait behavior](../specs/api-and-agent-surface.md#bounded-run-read-wait-adr-0002). Its API, shared Python client, CLI, MCP and generated web client remain subject to parity. Browser access separately requires current session, token and namespace authorization. A namespace choice alone cannot authorize a read.

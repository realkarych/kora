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

## Bounded work and release

One statement reserves three owner probes, including on a miss. The scoped run lookup and two correlated lookups use primary keys. SQLite guards scalar storage classes and widths before returning bytes in the database encoding. PostgreSQL excludes infinities and years outside the representable UTC range before timestamp conversion. Separate null predicates distinguish an absent start or finish from an invalid value. Stored documents stay out of query results and errors.

`test_known_run_snapshot_and_plans` uses the existing growth fixture with 1,500 additional runs in each of two namespaces and 1,500 additional graphs with versions. It sets four selected run documents to objects each containing 256 KiB of text. One run with a single queued node and an attempt costs five rows and three statements, excluding the SQLite encoding check. The case checks SQLite seeks and PostgreSQL custom and generic plans. A second connection changes the run, node and attempt together. The original snapshot still observes queued work. A new snapshot sees failure with stopped execution. These checks cover admitted rows and indexed lookups. SQLite page reads can still grow with [earlier wide values in a selected row](graph-physical-work.md).

Each admitted node, open wait and attempt spends another row within the caller's [finite read limits](../specs/bounded-read-projections.md#1-response-budgets-and-completeness). The waiting case spends six rows. Seven remaining permit proof of exhaustion, while six leave a full last batch and cause `PhysicalWorkLimit`. The reader closes its results. The caller retains the snapshot and its original deadline. Native interruption tests block the owner statement with a SQLite trace barrier or a PostgreSQL table lock. They check rollback and return to the pool on cancellation and deadline, successful reuse and closure on shutdown.

## Activation boundary

This private source grants no access. It adds no event, HTTP operation or client selector. The [ordinary run read](../specs/bounded-read-projections.md#4-normative-route-catalogue) still requires complete scalars, target and binding origin, separate hold, admission and recovery details, references, selected original content and the [approved wait behavior](../specs/api-and-agent-surface.md#bounded-run-read-wait-adr-0002). Its API, shared Python client, CLI, MCP and generated web client remain subject to parity. Browser access separately requires current session, token and namespace authorization. A namespace choice alone cannot authorize a read.

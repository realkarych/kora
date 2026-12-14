# ADR-0031: Use one maintenance window to prepare run-event positions

- Status: original decision accepted 2026-11-27 under [issue #1992](https://github.com/realkarych/kora/issues/1992#issuecomment-7227091941). Migration order amended 2026-12-02 under [issue #2110](https://github.com/realkarych/kora/issues/2110).
- Review record: [original wording, 2026-11-27](https://github.com/realkarych/kora/pull/1998#verification) and [December amendment](https://github.com/realkarych/kora/issues/2110)
- The owner approved the separate ordinary catalog delivery on 2026-12-13 under [#2340](https://github.com/realkarych/kora/issues/2340#issuecomment-7671740724).
- The owner approved the [ordinary position delivery order](https://github.com/realkarych/kora/issues/1999#issuecomment-7672357860) on 2026-12-13.
- Decider: project owner
- Amends: [NFR-7.2](../requirements/non-functional.md#7-operability)
- Related: [ADR-0018](0018-immutable-attempt-history.md), [ADR-0029](0029-installed-api-serving-stack.md), [run-event follow](../../knowledge/specs/run-event-follow.md)

## Context

Durable run-event positions must include every saved event from the previous writer, including events that commit late with a lower identifier. Installed SQLite serving requires its exact Alembic head, and first Claim admits specific revisions and their native schemas. An additive successor by itself does not keep the current binaries serving. The original decision reserved the first successor to `run_event_metadata_0034` for positions. The first installed Claim can qualify separately from history preparation and needs its own ordinary catalog migration.

## Decision

The next ordinary revision after `run_event_metadata_0034` is `first_claim_catalog_0035`. The ordinary catalog migration and read-only recovery of ordinary Claim responses may ship independently before the first installed Claim. The catalog starts empty on SQLite. PostgreSQL advances only its revision. An ordinary upgrade or replay supplies no installed execution authority. The first installed Claim remains subject to every installation, admission, recovery and release check in [#1974](https://github.com/realkarych/kora/issues/1974). The [ordinary migration and compatibility rules](../../knowledge/specs/installed-execution-selection.md#schema-and-upgrade) govern this transition.

Allow one operator-controlled maintenance window per existing ordinary installation for the exact transition from a genuine `first_claim_catalog_0035` to `run_event_position_0036`. [#1999](https://github.com/realkarych/kora/issues/1999) owns this transition. Ingress and original writes may be unavailable while the installation is held. The duration depends on the saved history. The private SQLite lineage still branches at `run_event_metadata_0034`. Qualified custody uses its separately qualified whole-image procedure.

Ordinary 0036 may ship before the first installed Claim once [#2340](https://github.com/realkarych/kora/issues/2340) has merged and its installed package has been verified as the predecessor. The [same-schema SQLite qualification](https://github.com/realkarych/kora/issues/2045), [protected transition](https://github.com/realkarych/kora/issues/2127) and [attested replay](https://github.com/realkarych/kora/issues/2130) retain their separate release requirements. The [first graph milestone](https://github.com/realkarych/kora/issues/1448) keeps priority.

Before changing the schema, verify the artifacts and target database, fence old admission and restart, and observe settlement of the original writers and affected external work. Keep the fence through completion or restoration. After the last original transaction settles and before DDL, capture a matching metadata and artifact restore image and verify it with the exact prior artifact in isolation. Restore may reopen that artifact only while successor production writes and external effects remain unadmitted.

Ship the guarded migration, resumable preparation, startup checks and atomic positioned writers in one releasable artifact before the migration target can advance. For an existing installation, bare `kora db upgrade` refuses this transition before advancing the revision. Preserve that command for a proven empty intended metadata catalog on either database and for a verified completed installation where it is a no-op. The runtime delivery will specify the explicit maintenance entry point and its authority.

Reopen only after the qualified successor is ready. A failed or interrupted preparation stays within the same maintenance window. The operator may resume under the same verified identity and fence, or verify a restore to the matching pre-DDL state before reopening the prior artifact. The [transition procedure](../../knowledge/specs/run-event-follow.md#legacy-prefix-and-activation) defines the evidence for both databases, including the retained Claim records and SQLite catalog.

The unreleased `run_event_position_0035` candidate has its own revision identity. It is ineligible as the catalog predecessor and as the positioned successor. Refuse it before migration or serving effects. Neither approved migration restamps or aliases that candidate. A retained installation on that candidate requires a separate decision on how to preserve its data. [#2045](https://github.com/realkarych/kora/issues/2045) qualifies the first and replacement managed SQLite artifacts on the same ready `run_event_position_0036` schema.

## Alternatives considered

- A compatible bridge release could preserve rolling operation by teaching the current serving and Claim gates to admit the successor and ensuring all writers participate at cutover. It would add a release and a separate compatibility qualification.
- A one-shot history rewrite would simplify restart bookkeeping. Its transaction and lock lifetime would grow with saved history.

## Consequences

Backfill uses bounded, restartable batches while the old installation stays fenced. Finite history and first Claim retain their saved identities and supported behavior after reopening. The positioned reader follows as a separate delivery over the prepared data.

This decision governs future deliveries. Each migration target advances only when its implementation qualifies. Installed PostgreSQL serving retains its existing refusal before database access.

## Where it is applied

- [Migration policy](../../knowledge/specs/scheduler.md#14-migrations-nfr-72)
- [Run-event legacy prefix and activation](../../knowledge/specs/run-event-follow.md#legacy-prefix-and-activation)

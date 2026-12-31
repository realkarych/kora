import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import Connection, event, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.agent_execution import AgentExecution, AgentExecutionRefused
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.routes import RouteName
from kora.db.attempt_traces_v1 import ATTEMPT_TRACES_REVISION
from kora.db.connection import (
    Database,
    DatabaseSettings,
    Dialect,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.evaluations_v1 import EVALUATIONS_REVISION
from kora.db.experiments_v1 import EXPERIMENTS_REVISION
from kora.db.first_claim_basis import claim_basis_revision, first_claim_basis_available
from kora.db.migrations import current_revision, database_is_at_head, upgrade_database
from kora.db.migrations.environment import alembic_config
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.tables import attempt, attempt_trace, node_instance, run
from kora.db.team_authentication import TeamDirectory
from kora.db.team_authorization_schema import (
    attempt_traces_available,
    team_authorization_available,
)
from kora.engine.claim_context import ClaimAccessRejected, ClaimQuery
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.models.experiments import ExperimentReceipt
from kora.models.worker_claims import WorkerClaim, WorkerClaimRequest
from kora.plugins.authentication.oidc_identity import OidcClient
from tests.api.deployment_cases import preparer
from tests.api.support import storage_dir
from tests.db.seed import DIGEST, START, Seeder
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.conftest import (
    compiled_feedback_graph,
    directory,
    team_harness,
)
from tests.team_authorization.evaluation_stand import (
    FIXED,
    Pilot,
    api_capture,
    open_pilot,
)
from tests.team_authorization.experiment_stand import (
    Draws,
    approve,
    delivery,
    designate,
    post,
)
from tests.team_authorization.test_evaluation_evidence import ONE
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "compiled_feedback_graph",
    "directory",
    "preparer",
    "signer",
    "storage_dir",
    "team_harness",
]


async def seed_attempts(writer: AsyncConnection) -> tuple[str, str]:
    seed = Seeder(writer)
    namespace = await seed.namespace()
    graph = await seed.graph(namespace)
    version = await seed.graph_version(graph)
    invocation = await seed.run(namespace, graph, version)
    node = await seed.node(invocation, "step")
    first = await seed.attempt(node, "failed")
    second = await seed.attempt(node, "succeeded", number=2)
    return first, second


async def history(reader: AsyncConnection) -> list[tuple[object, ...]]:
    rows = await reader.execute(
        select(run, node_instance, attempt)
        .join(node_instance, node_instance.c.run_id == run.c.id)
        .join(attempt, attempt.c.node_instance_id == node_instance.c.id)
        .order_by(attempt.c.number)
    )
    return [tuple(row) for row in rows]


@pytest.mark.asyncio
async def test_fresh_schema_enforces_one_bounded_trace_per_attempt(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    report = await upgrade_database(settings)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            initial = (await writer.execute(select(attempt_trace))).all()
            first, second = await seed_attempts(writer)
            trace = insert(attempt_trace).values(
                attempt_id=first,
                format_version="attempt-trace/1",
                availability="present",
                raw_output_availability="present",
                turns_availability="unavailable",
                blob_digest=DIGEST,
                source_bytes=512,
                retained_bytes=512,
                candidate_count=1,
                captured_at=START,
            )
            missing = trace.values(
                attempt_id=second,
                availability="unavailable",
                raw_output_availability="unavailable",
                blob_digest=None,
                source_bytes=None,
                retained_bytes=None,
                candidate_count=None,
            )
            absent = Seeder(writer).new_id()

        for invalid in (
            trace.values(attempt_id=absent),
            trace.values(format_version="attempt-trace/2"),
            trace.values(availability="expired"),
            trace.values(raw_output_availability="missing"),
            trace.values(turns_availability="unknown"),
            trace.values(blob_digest=None),
            trace.values(blob_digest="f" * 63),
            trace.values(blob_digest="g" * 64),
            trace.values(source_bytes=-1),
            trace.values(source_bytes=262145, retained_bytes=262145),
            trace.values(candidate_count=-1),
            trace.values(tool_call_count=-1),
            trace.values(turn_count=-1),
        ):
            with pytest.raises(IntegrityError):
                async with database.transaction() as writer:
                    await writer.execute(invalid)
        async with database.transaction() as writer:
            await writer.execute(trace)
            await writer.execute(missing)
        with pytest.raises(IntegrityError):
            async with database.transaction() as writer:
                await writer.execute(trace)
        async with database.read_snapshot() as reader:
            saved, unavailable = (
                await reader.execute(
                    select(attempt_trace).order_by(attempt_trace.c.attempt_id)
                )
            ).all()

        assert (report.from_revision, report.to_revision, report.steps) == (
            None,
            PERSONAL_PUBLICATION_REVISION,
            49,
        )
        assert initial == []
        assert saved.attempt_id == first
        assert saved.blob_digest == DIGEST
        assert saved.masked is saved.truncated is False
        assert saved.captured_at == START
        assert unavailable.attempt_id == second
        assert unavailable.blob_digest is unavailable.retained_bytes is None
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_0043_upgrade_preserves_attempts_and_never_invents_evidence(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, EXPERIMENTS_REVISION)
    before = Database(settings)
    try:
        async with before.transaction() as writer:
            await seed_attempts(writer)
            expected = await history(writer)
        assert not await database_is_at_head(before)
        with pytest.raises(
            RuntimeError,
            match="restore a compatible backup to downgrade team experiments",
        ):
            async with before.migration_connection() as writer:
                await writer.run_sync(
                    lambda sync: command.downgrade(
                        alembic_config(sync), EVALUATIONS_REVISION
                    )
                )
    finally:
        await before.close()

    report = await upgrade_database(settings)
    repeated = await upgrade_database(settings)
    after = Database(settings)
    try:
        ready = await database_is_at_head(after)
        async with after.read_snapshot() as reader:
            actual = await history(reader)
            traces = (await reader.execute(select(attempt_trace))).all()
            revision = await claim_basis_revision(reader)
            basis = await first_claim_basis_available(reader)
            team = await team_authorization_available(reader)
    finally:
        await after.close()

    assert (report.from_revision, report.to_revision, report.steps) == (
        EXPERIMENTS_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        6,
    )
    assert (
        repeated.from_revision
        == repeated.to_revision
        == revision
        == PERSONAL_PUBLICATION_REVISION
    )
    assert repeated.steps == 0
    assert ready
    assert basis
    assert team
    assert len(expected) == 2
    assert actual == expected
    assert traces == []


@pytest.mark.asyncio
async def test_ordinary_writer_cannot_apply_0044_without_the_migration_lease(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, EXPERIMENTS_REVISION)
    database = Database(settings)
    refusal = (
        pytest.raises(SqliteOrdinaryUpgradeRefused)
        if database.dialect is Dialect.SQLITE
        else pytest.raises(RuntimeError, match="dedicated migration lease")
    )
    try:
        with refusal:
            async with database.transaction() as writer:
                await writer.run_sync(
                    lambda sync: command.upgrade(
                        alembic_config(sync), ATTEMPT_TRACES_REVISION
                    )
                )
        async with database.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            exists = await reader.run_sync(
                lambda sync: inspect(sync).has_table("attempt_trace")
            )

        assert revision == EXPERIMENTS_REVISION
        assert not exists
    finally:
        await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "ALTER TABLE experiment_ticket ADD COLUMN unexpected INTEGER",
        "ALTER TABLE eval_observation ADD COLUMN unexpected INTEGER",
        "ALTER TABLE graph_protection ADD COLUMN unexpected INTEGER",
        "CREATE TABLE attempt_trace (attempt_id VARCHAR(26))",
    ],
)
async def test_0044_rejects_an_incompatible_predecessor(
    empty_database_settings: DatabaseSettings, damage: str
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, EXPERIMENTS_REVISION)
    database = Database(settings)
    try:
        async with database.transaction() as writer:
            await writer.exec_driver_sql(damage)
    finally:
        await database.close()

    with pytest.raises(RuntimeError, match="incompatible attempt trace predecessor"):
        await upgrade_database(settings)
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            available = await reader.run_sync(attempt_traces_available)
    finally:
        await reopened.close()

    assert revision == EXPERIMENTS_REVISION
    assert not available


@pytest.mark.asyncio
async def test_interrupted_0044_rolls_back_before_retry(
    empty_database_settings: DatabaseSettings,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, EXPERIMENTS_REVISION)

    def interrupt(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.lstrip().startswith("CREATE TABLE attempt_trace "):
            raise RuntimeError("interrupted trace DDL")

    def open_database(settings: DatabaseSettings) -> Database:
        database = Database(settings)
        event.listen(
            database.writer_engine.sync_engine, "after_cursor_execute", interrupt
        )
        return database

    with pytest.raises(RuntimeError, match="interrupted trace DDL"):
        await upgrade_database(settings, open_database)
    reopened = Database(settings)
    try:
        async with reopened.read_snapshot() as reader:
            revision = await reader.run_sync(current_revision)
            exists = await reader.run_sync(
                lambda sync: inspect(sync).has_table("attempt_trace")
            )
    finally:
        await reopened.close()
    retry = await upgrade_database(settings)

    assert revision == EXPERIMENTS_REVISION
    assert not exists
    assert retry.steps == 6
    assert retry.to_revision == PERSONAL_PUBLICATION_REVISION


async def recorded_turn(pilot: Pilot) -> str:
    service = pilot.case.service
    worker = pilot.worker
    principal = pilot.case.credential.principal
    ordinary = replace(
        worker.execution,
        recorded_claim=None,
        recorded_profile=None,
        recorded_supervisor=None,
        recorded_prompts=frozenset(),
    )

    def poller(team: TeamExecution) -> WorkerClaimPoll:
        return WorkerClaimPoll(
            service.database,
            {"local": service.capabilities},
            service.clock,
            service.profile.limits,
            service.profile.uncertainty,
            identifiers=service.identifiers,
            team=team,
        )

    unrecorded = poller(ordinary)
    execution = AgentExecution(
        service.database,
        service.clock,
        service.identifiers,
        service.profile.limits,
        service.records,
        team=ordinary,
    )
    request = WorkerClaimRequest(
        runtime=ordinary.runtime,
        incarnation_id=ordinary.incarnation_id,
        execution_domain_id=ordinary.execution_domain_id,
        max=1,
        claim_id=service.identifiers.new(),
    )
    query = ClaimQuery(
        worker_id=ordinary.worker_id, **request.model_dump(exclude={"max"})
    )
    dispatched: list[str] = []

    async def dispatch(claim: WorkerClaim, digest: str) -> None:
        with pytest.raises(AgentExecutionRefused):
            await execution.require_team_dispatch(claim, principal, digest)
        await worker.dispatch(claim, digest)
        dispatched.append(claim.run_id)

    refused = await unrecorded.poll(query, principal)
    wrapped = await unrecorded.poll(query, principal)
    response = await worker.claims.claim_worker(ordinary.worker_id, request)
    claim = response.claim
    assert claim is not None
    with pytest.raises(ClaimAccessRejected) as stale:
        await unrecorded.replay(query, principal)
    replayed = await poller(worker.execution).replay(query, principal)
    await replace(worker, dispatch=dispatch).execute(claim)

    assert refused is wrapped is None
    assert stale.value.reason == "stale"
    assert replayed.system.current_grant == claim.current_grant
    assert dispatched == [claim.run_id]
    return claim.run_id


@pytest.mark.asyncio
async def test_head_requires_recorded_claim_replay_and_dispatch_on_both_arms(
    case: TeamCase,
    directory: TeamDirectory,
    client: OidcClient,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    async with (
        open_pilot(
            case, directory, client, preparer, tmp_path, ONE, randomness=Draws(0, 1)
        ) as pilot,
        pilot.scheduler_turns(run_triggers=False) as turns,
    ):
        runner = case.service.evaluations
        assert runner is not None
        proposal = await pilot.propose(FIXED)
        await turns.wait_until_idle()
        await pilot.start(proposal)
        evaluations: list[str] = []
        experiments: list[tuple[str | None, str | None, str]] = []

        for _ in range(2):
            async with asyncio.timeout(20):
                await runner.step()
                await turns.advance()
                evaluations.append(await recorded_turn(pilot))
        report = await pilot.finish(proposal)
        owner = await designate(pilot, directory)
        opened = ExperimentReceipt.model_validate_json(
            (await post(pilot, approve(proposal, report, owner))).content
        )
        for index in (1, 2):
            accepted = await post(pilot, delivery(opened, index), operator=True)
            receipt = ExperimentReceipt.model_validate_json(accepted.content)
            async with asyncio.timeout(20):
                await turns.advance()
                performed = await recorded_turn(pilot)
            experiments.append((receipt.arm, receipt.run_id, performed))

        async with case.service.database.read_snapshot() as reader:
            assignments = [entry[2] for entry in experiments]
            statement = (
                select(
                    node_instance.c.run_id,
                    attempt.c.id,
                    attempt.c.execution_request,
                    attempt_trace.c.attempt_id,
                )
                .join(node_instance, attempt.c.node_instance_id == node_instance.c.id)
                .outerjoin(attempt_trace, attempt_trace.c.attempt_id == attempt.c.id)
                .where(node_instance.c.run_id.in_(assignments))
            )
            arms = (await reader.execute(statement)).all()

        hidden = [
            await pilot.browser.get(
                RouteName.ATTEMPT_TRACE.format(
                    ns="default", run="run_" + run_id, attempt="att_" + identity
                )
                + "?view="
                + view,
                headers=pilot.maker,
            )
            for run_id, identity, _, _ in arms
            for view in ("outline", "raw_output", "turns")
        ]

        assert len(arms) == 2
        for response in hidden:
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "API001"
        for _, _, descriptor, retained in arms:
            assert descriptor is not None
            assert "attempt_trace_version" not in descriptor
            assert retained is None
        assert report.eligible
        assert {report.pairs[0].baseline.run_id, report.pairs[0].candidate.run_id} == {
            "run_" + identity for identity in evaluations
        }
        assert [arm for arm, _, _ in experiments] == ["A", "B"]
        assert all(run == "run_" + actual for _, run, actual in experiments)

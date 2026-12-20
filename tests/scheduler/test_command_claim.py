import asyncio
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import Connection, event, insert, literal, select, update
from sqlalchemy.engine.interfaces import DBAPICursor
from sqlalchemy.util.concurrency import await_

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.installed_scheduler import installed_root_admission
from kora.api.installed_worker import installed_worker_profile
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.reads import MarkedRunSweep
from kora.db.tables import artifact_version, attempt, node_instance, run
from kora.engine.attempt_admission import AttemptAdmissionState
from kora.engine.staging_maintenance import StagingMaintenance, admit_staging_inventory
from kora.ir.graph_json import ObjectReader
from kora.models.graphs import DeployResponse
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from kora.scheduler.loop import first_claim_scheduler
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.scheduler_claim_support import (
    SchedulerClaimSetup,
    node_id,
    promote_and_admit_agent,
    scheduler_claim_setup,
)
from tests.api.support import api_capture, client_for
from tests.api.worker_support import CAPABILITIES
from tests.cli.test_compile_command import compile_json
from tests.db.test_run_input_parent import open_sqlite
from tests.engine.admission_processing_support import process
from tests.engine.cancellation_support import PendingCancellation, pending_cancellation

__all__ = ["api_capture", "preparer"]


@dataclass(frozen=True)
class CommandCase:
    setup: SchedulerClaimSetup
    agent: WorkerClaim
    command_id: str
    summary_id: str


@pytest_asyncio.fixture
async def command_case(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
) -> CommandCase:
    setup = await scheduler_claim_setup(
        database, preparer, api_capture, harness="codex", namespace="default"
    )
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    admission = installed_root_admission(
        database,
        profile.limits,
        setup.clock.now,
        setup.processor.identifiers,
        replace(setup.processor.installation, personal_codex=True),
        CAPABILITIES,
    )
    setup = replace(setup, processor=admission)
    headers = {"Authorization": str(setup.user.request.authorization)}
    base = "/api/v1/namespaces/default/graphs/weekly_report"
    compiled = await compile_json(Path("examples/weekly-report/graph.py").resolve())
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    async with client_for(setup.app) as client:
        publication = await client.post(
            f"{base}/versions",
            json={"graph": "weekly_report", "ir": ir, "resources": []},
            headers=headers,
        )
        assert publication.status_code == 201
        deployed = DeployResponse.model_validate(publication.json())
        start = await client.post(
            f"{base}/runs",
            json={
                "params": {
                    "messages": [{"id": "m1", "customer_id": "c1", "text": "late"}]
                }
            },
            headers=headers | {"Idempotency-Key": "weekly-report"},
        )
        assert start.status_code == 201
        accepted = AcceptedRun.model_validate(start.json())
        await promote_and_admit_agent(
            setup, accepted, deployed, key="weekly-report", node_path="triage"
        )
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as worker:
        registered = await worker.register_worker(setup.registration)
        claim = (await worker.claim_worker(registered.worker_id, setup.request)).claim
    assert claim is not None
    command = await node_id(database, claim.run_id, "rank")
    assert await process(admission, command) is AttemptAdmissionState.REFUSED
    producer = await node_id(database, claim.run_id, claim.node_path)
    summary = next(
        item
        for item in claim.output_contract
        if item["path"] == ["graph", "nodes", claim.node_path, "outputs", "summary"]
    )
    summary_id = admission.identifiers.new()
    now = setup.clock.now()
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == producer)
            .values(status="succeeded", started_at=now)
        )
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == claim.attempt_id)
            .values(
                status="succeeded",
                execution_state="stopped",
                current_dispatcher_open=False,
                lease_owner=None,
                lease_until=None,
                finished_at=now,
            )
        )
        await writer.execute(
            insert(artifact_version).values(
                id=summary_id,
                run_id=claim.run_id,
                node_instance_id=producer,
                attempt_id=claim.attempt_id,
                output_name="summary",
                type_name="StructuredOutput",
                contract_digest=summary["contract_digest"],
                validation_result={"outcome": "valid"},
                digest_selection={"fields": [""]},
                digest="a" * 64,
                payload_digest="a" * 64,
                size=42,
                status="published",
                payload_state="present",
                worker_id=registered.worker_id,
                created_at=now,
                updated_at=now,
            )
        )
    return CommandCase(setup, claim, command, summary_id)


@pytest.mark.asyncio
async def test_command_claim_and_recovery_keep_the_agent_binding(
    command_case: CommandCase, database: Database
) -> None:
    setup, agent = command_case.setup, command_case.agent
    request = setup.request.model_copy(update={"claim_id": "report"})
    worker_id = agent.current_grant.worker_id
    scheduler = first_claim_scheduler(setup.processor)

    admitted = await process(setup.processor, command_case.command_id)
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as worker:
        response = await worker.claim_worker(worker_id, request)
        replay = await worker.claim_worker(worker_id, request)
    async with database.read_transaction() as reader:
        legacy = await admit_staging_inventory(reader, agent.run_id)
        personal = await admit_staging_inventory(
            reader, agent.run_id, personal_codex=True
        )
    setup.clock.advance(121)
    await scheduler.recover()
    async with database.read_transaction() as reader:
        recovered = await reader.scalar(
            select(attempt.c.recovery_required).where(
                attempt.c.node_instance_id == command_case.command_id
            )
        )

    assert admitted is AttemptAdmissionState.QUEUED
    assert not legacy
    assert personal
    assert recovered
    assert response == replay
    claim = response.claim
    assert claim is not None
    assert claim.mode == "execute"
    assert claim.run_id == agent.run_id
    assert claim.attempt_id != agent.attempt_id
    assert claim.node_path == "rank"
    assert claim.execution_context.kind == "command"
    assert claim.params == agent.params
    assert claim.input_bindings == {
        "data": {"source": "run_parameter", "run_id": agent.run_id, "path": []},
        "groups": {
            "source": {
                "kind": "artifact",
                "artifact_version_id": command_case.summary_id,
            },
            "path": None,
            "relation": "consumed",
        },
    }


@pytest.mark.asyncio
async def test_command_refuses_stale_contract_and_replaced_publication(
    command_case: CommandCase, database: Database
) -> None:
    setup, agent = command_case.setup, command_case.agent
    request = setup.request.model_copy(update={"claim_id": "report"})
    async with database.transaction() as writer:
        digest = await writer.scalar(select(artifact_version.c.contract_digest))
        await writer.execute(update(artifact_version).values(contract_digest="f" * 64))

    stale = await process(setup.processor, command_case.command_id)
    async with database.transaction() as writer:
        await writer.execute(update(artifact_version).values(contract_digest=digest))
    current = await process(setup.processor, command_case.command_id)
    async with database.transaction() as writer:
        await writer.execute(
            update(artifact_version).values(id=setup.processor.identifiers.new())
        )
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as worker:
        response = await worker.claim_worker(agent.current_grant.worker_id, request)
    async with database.read_transaction() as reader:
        status = await reader.scalar(
            select(attempt.c.status).where(
                attempt.c.node_instance_id == command_case.command_id
            )
        )

    assert stale is AttemptAdmissionState.REFUSED
    assert current is AttemptAdmissionState.QUEUED
    assert response.claim is None
    assert status == "created"


@pytest.mark.asyncio
async def test_admission_rechecks_the_publication_under_the_run_lock(
    command_case: CommandCase, database: Database
) -> None:
    acquired = asyncio.Event()
    resume = asyncio.Event()
    reader = database.reader_engine.sync_engine
    owner = command_case.setup.processor

    def pause(
        connection: Connection, cursor: DBAPICursor, statement: str, *arguments: object
    ) -> None:
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "pg_catalog" not in statement
            and "artifact_version" in statement
            and not acquired.is_set()
        ):
            acquired.set()
            await_(resume.wait())

    event.listen(reader, "after_cursor_execute", pause)
    pending = asyncio.create_task(process(owner, command_case.command_id))
    try:
        await asyncio.wait_for(acquired.wait(), 10)
        async with database.transaction() as writer:
            await writer.execute(
                update(artifact_version).values(id=owner.identifiers.new())
            )
    finally:
        resume.set()
        try:
            result = await pending
        finally:
            event.remove(reader, "after_cursor_execute", pause)
    async with database.read_transaction() as connection:
        current = await connection.scalar(
            select(node_instance.c.current_attempt_id).where(
                node_instance.c.id == command_case.command_id
            )
        )

    assert result is AttemptAdmissionState.REFUSED
    assert current is None


@pytest.fixture
def maintenance(command_case: CommandCase, database: Database) -> StagingMaintenance:
    admission = command_case.setup.processor
    return StagingMaintenance(
        database,
        admission.limits.promotion,
        admission.limits.sources.attempt_row,
        admission.clock,
        admission.identifiers,
        admission.selection.runtime,
        personal_codex=True,
    )


@pytest.mark.asyncio
async def test_expired_two_step_run_releases_undispatched_command(
    command_case: CommandCase, database: Database, maintenance: StagingMaintenance
) -> None:
    admission = command_case.setup.processor
    run_id = command_case.agent.run_id
    assert (
        await process(admission, command_case.command_id)
        is AttemptAdmissionState.QUEUED
    )
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == run_id)
            .values(deadline_expired_at=admission.clock())
        )

    settled = await maintenance.settle_marked(
        run_id, deadline=asyncio.get_running_loop().time() + 10.0, stopped=lambda: False
    )
    async with database.read_transaction() as reader:
        statuses = await reader.execute(
            select(node_instance.c.kind, attempt.c.status)
            .join(attempt, attempt.c.node_instance_id == node_instance.c.id)
            .where(node_instance.c.run_id == run_id)
        )

    assert settled
    assert {kind: status for kind, status in statuses} == {
        "agent": "succeeded",
        "command": "cancelled",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "remaining"),
    [
        ("succeeded", None),
        ("failed", None),
        ("cancelled", None),
        ("failed", "lost"),
        ("cancelled", "node"),
        ("failed", "recovery"),
        ("failed", "attempt"),
        ("cancelled", "target"),
    ],
)
async def test_terminal_sweep_keeps_only_runs_with_outstanding_work(
    command_case: CommandCase,
    database: Database,
    maintenance: StagingMaintenance,
    status: str,
    remaining: str | None,
) -> None:
    run_id = command_case.agent.run_id
    now = command_case.setup.clock.now()
    query = select(run).where(run.c.id == run_id)
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == run_id)
            .values(
                status=status,
                finished_at=now,
                needs_scheduling=True,
                target_key="held" if remaining == "target" else None,
                target_held_since=now if remaining == "target" else None,
            )
        )
        if remaining != "node":
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.id == command_case.command_id)
                .values(status=status)
            )
        if remaining in ("attempt", "recovery", "lost"):
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == command_case.agent.attempt_id)
                .values(
                    status="finishing" if remaining == "attempt" else "lost",
                    recovery_required=remaining == "recovery",
                )
            )
        before = (await writer.execute(query)).mappings().one()

    changed = await maintenance.settle_marked(
        run_id, deadline=asyncio.get_running_loop().time() + 10, stopped=lambda: False
    )
    async with database.read_transaction() as reader:
        after = (await reader.execute(query)).mappings().one()
        page = await MarkedRunSweep().next_page(reader)

    assert not changed
    marked = remaining not in (None, "lost")
    assert dict(after) == {**before, "needs_scheduling": marked}
    assert (run_id in page.run_ids) is marked


def cancellation_maintenance(case: PendingCancellation) -> StagingMaintenance:
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    return StagingMaintenance(
        case.database,
        profile.limits.expiry,
        profile.limits.snapshot.sources.attempt_row,
        case.clock.now,
        case.identifiers(),
        "local",
    )


@pytest.mark.asyncio
async def test_scheduler_consumes_cancellation_before_promotion(
    database: Database,
) -> None:
    case = await pending_cancellation(database)
    maintenance = cancellation_maintenance(case)
    await case.apply()
    before, events, receipts = await case.snapshot()

    changed = await maintenance.settle_marked(
        case.run_id,
        deadline=asyncio.get_running_loop().time() + 10,
        stopped=lambda: False,
    )
    after = await case.snapshot()

    assert not changed
    assert before["status"] == "cancelled"
    assert before["needs_scheduling"] is True
    assert after == (before | {"needs_scheduling": False}, events, receipts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("finished_at", "invalid"),
        ("target_held_since", b"invalid"),
        ("started_at", "invalid"),
    ],
)
async def test_unreadable_cancellation_does_not_block_next_mark(
    tmp_path: Path, column: str, value: str | bytes
) -> None:
    database = await open_sqlite(tmp_path)
    try:
        case = await pending_cancellation(database)
        maintenance = cancellation_maintenance(case)
        await case.apply()
        async with database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == case.original_id)
                .values({"status": "cancelled", column: literal(value)})
            )
        async with database.read_transaction() as reader:
            before = await MarkedRunSweep().next_page(reader)

        for run_id in before.run_ids:
            await maintenance.settle_marked(
                run_id,
                deadline=asyncio.get_running_loop().time() + 10,
                stopped=lambda: False,
            )
        async with database.read_transaction() as reader:
            after = await MarkedRunSweep().next_page(reader)

        assert tuple(before.run_ids) == (case.original_id, case.run_id)
        assert tuple(after.run_ids) == (case.original_id,)
        assert database.units_in_flight() == 0
    finally:
        await database.close()

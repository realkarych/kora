import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.installed_scheduler import installed_root_admission
from kora.api.installed_worker import installed_worker_profile
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    attempt,
    event,
    inbound_event,
    node_instance,
    run,
    run_promotion_admission,
)
from kora.db.transactions import WRITER_LEASE
from kora.engine.admission_processing import AdmissionProcessor
from kora.engine.graph_snapshot import GraphSnapshotLimits
from kora.engine.pending_promotion import PendingPromotion
from kora.engine.run_promotion import PromotionOutcome
from kora.engine.staging_maintenance import StagingMaintenance, admit_staging_inventory
from kora.engine.start_capacity import Overlap
from kora.engine.team_execution import TeamExecution
from kora.graph import CompiledGraph, compile_graph
from kora.ir.deployment_checks import DeploymentSelection
from kora.ir.document import GraphDocument
from kora.models.graphs import DeployResponse
from kora.models.runs import AcceptedRun
from kora.scheduler.loop import first_claim_scheduler
from tests.api.deployment_cases import GRAPH, HARNESS, NAMESPACE, preparer, skeleton_ir
from tests.api.personal_wave2_support import LOOP
from tests.api.scheduler_claim_support import scheduler_claim_setup
from tests.api.support import api_capture, application, client_for, deployment_services
from tests.api.test_personal_dag_wave2_validation import PERSONAL, SINGLE, TEAM
from tests.api.worker_support import CAPABILITIES
from tests.db.closing import ConnectionLedger
from tests.db.seed import FakeClock, fixed_randomness
from tests.engine.claim_support import state
from tests.engine.graph_output_cases import child
from tests.engine.test_http_trigger_admission import KEY
from tests.plugins.authentication.support import seed_case

__all__ = ["api_capture", "preparer"]


def pending_promotion(database: Database) -> PendingPromotion:
    profile = installed_worker_profile("2000")
    assert profile is not None
    snapshot = profile.limits.snapshot
    clock = FakeClock()
    clock.advance(1)
    return PendingPromotion(
        database,
        GraphSnapshotLimits(
            snapshot.graph, snapshot.graph_native_bytes, snapshot.owner_text_bytes
        ),
        profile.limits.expiry,
        clock.now,
        IdentifierGenerator(clock.now, fixed_randomness(41)),
    )


def graph_path(graph: str) -> str:
    return f"/api/v1/namespaces/{NAMESPACE}/graphs/{graph}"


async def deploy(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    timeout: str,
    *,
    graph: str = GRAPH,
    overlap: Overlap | None = None,
) -> DeployResponse:
    ir = skeleton_ir(graph=graph)
    child(ir, "runtime")["limits"] = {"timeout": timeout}
    if overlap is not None:
        child(ir, "graph")["overlap"] = overlap
    response = await client.post(
        f"{graph_path(graph)}/versions",
        json={"graph": graph, "ir": ir, "resources": []},
        headers=headers,
    )
    assert response.status_code == 201
    return DeployResponse.model_validate(response.json())


async def trigger(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    *,
    graph: str = GRAPH,
    key: str = KEY,
) -> AcceptedRun:
    response = await client.post(
        f"{graph_path(graph)}/runs",
        json={"params": {}},
        headers=headers | {"Idempotency-Key": key},
    )
    assert response.status_code == 201
    return AcceptedRun.model_validate(response.json())


RECORDED = replace(TEAM, recorded_codex=True)
CLAUDE = replace(TEAM, harness="claude", team_agent=False)
DOCKER = replace(TEAM, runtime_name="docker")


async def pending_graph(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    example: str,
    installation: DeploymentSelection,
) -> str:
    user = await seed_case(database, NAMESPACE)
    headers = {"Authorization": str(user.request.authorization)}
    services = deployment_services(database, preparer, installation.harness)
    app = application(database, api_capture, replace(services, selection=installation))
    source = {"single": SINGLE, "loop": LOOP}.get(example)
    if source is None:
        source = Path("examples", example, "graph.py").read_text()
    path = tmp_path / "graph.py"
    path.write_text(source.replace('namespace="default"', f'namespace="{NAMESPACE}"'))
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    ir = compiled.document
    child(ir, "runtime")["runtime"] = installation.runtime_name
    graph = GraphDocument.model_validate(ir).graph.id
    params = {"message": "delivery"} if graph == "support_topic" else {}
    async with client_for(app) as client:
        deployed = await client.post(
            f"{graph_path(graph)}/versions",
            json={"graph": graph, "ir": ir, "resources": []},
            headers=headers,
        )
        assert deployed.status_code == 201, deployed.text
        started = await client.post(
            f"{graph_path(graph)}/runs",
            json={"params": params},
            headers=headers | {"Idempotency-Key": KEY},
        )
        assert started.status_code == 201, started.text
    return AcceptedRun.model_validate(started.json()).run_id.removeprefix("run_")


async def two_ticks(admission: AdmissionProcessor) -> None:
    scheduler = first_claim_scheduler(admission)
    ticks = 0

    async def trigger_tick() -> bool:
        nonlocal ticks
        if ticks == 2:
            scheduler.stop()
        ticks += 1
        return True

    scheduler.triggers = trigger_tick

    await scheduler.run()


def recorded_maintenance(
    promotion: PendingPromotion, namespace_id: str
) -> StagingMaintenance:
    profile = installed_worker_profile("2000")
    assert profile is not None

    async def deny_trial(connection: AsyncConnection, identity: str) -> bool:
        return False

    team = TeamExecution(
        "codex",
        "local",
        "worker",
        "incarnation",
        "domain",
        lambda: True,
        namespace_id=namespace_id,
        recorded_profile="a" * 64,
        recorded_supervisor=lambda _: True,
        recorded_claim=deny_trial,
    )
    assert team.checked_reviews
    return StagingMaintenance(
        promotion.database,
        promotion.limits,
        profile.limits.snapshot.sources.attempt_row,
        promotion.clock,
        promotion.identifiers,
        "local",
        team=team,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("example", "owner", "foreign"),
    [
        ("single", PERSONAL, CLAUDE),
        ("loop", PERSONAL, CLAUDE),
        ("review", TEAM, CLAUDE),
        ("support-topic", DOCKER, CLAUDE),
        ("single", PERSONAL, TEAM),
        ("single", PERSONAL, RECORDED),
        ("loop", PERSONAL, TEAM),
        ("loop", PERSONAL, RECORDED),
        ("review", TEAM, PERSONAL),
        ("checked-review", RECORDED, PERSONAL),
        ("checked-review", RECORDED, TEAM),
    ],
)
async def test_scheduler_leaves_incompatible_pins_pending(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    example: str,
    owner: DeploymentSelection,
    foreign: DeploymentSelection,
) -> None:
    run_id = await pending_graph(
        database, preparer, api_capture, tmp_path, example, owner
    )
    profile = installed_worker_profile("2000")
    assert profile is not None
    promotion = pending_promotion(database)
    admission = installed_root_admission(
        database,
        profile.limits,
        promotion.clock,
        promotion.identifiers,
        foreign,
        CAPABILITIES,
    )
    direct = replace(
        promotion,
        personal_codex=foreign.personal,
        team_agent=foreign.team_agent,
        checked_reviews=foreign.recorded_codex,
        harness=foreign.harness,
        runtime_name=foreign.runtime_name,
    )
    deadline = asyncio.get_running_loop().time() + 10

    await two_ticks(admission)
    outcome = await direct.process(run_id, deadline=deadline, stopped=lambda: False)
    async with database.read_snapshot() as reader:
        saved = (
            await reader.execute(
                select(run.c.status, run.c.started_at).where(run.c.id == run_id)
            )
        ).one()
        nodes = await reader.scalar(
            select(node_instance.c.id).where(node_instance.c.run_id == run_id)
        )
        attempts = await reader.scalar(select(attempt.c.id))
        started = await reader.scalar(
            select(event.c.id).where(
                event.c.run_id == run_id, event.c.kind == "run.started"
            )
        )

    assert outcome is PromotionOutcome.REFUSED
    assert tuple(saved) == ("pending", None)
    assert nodes is attempts is started is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("example", "owner"),
    [
        ("single", PERSONAL),
        ("loop", PERSONAL),
        ("review", TEAM),
        ("checked-review", RECORDED),
        ("support-topic", RECORDED),
    ],
)
async def test_promotion_and_staging_respect_the_pinned_profile(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    example: str,
    owner: DeploymentSelection,
) -> None:
    run_id = await pending_graph(
        database, preparer, api_capture, tmp_path, example, owner
    )
    promotion = pending_promotion(database)
    deadline = asyncio.get_running_loop().time() + 10
    recorded = replace(promotion, checked_reviews=True)
    personal = replace(promotion, personal_codex=True)
    ordinary = replace(promotion, team_agent=True)
    allowed = (
        personal if owner.personal else recorded if owner.recorded_codex else ordinary
    )
    denied = [replace(personal, team_agent=True)]
    if owner.personal:
        denied.extend([ordinary, recorded])
    elif example != "support-topic":
        denied.append(personal)

    outcomes = [
        await profile.process(run_id, deadline=deadline, stopped=lambda: False)
        for profile in denied
    ]
    applied = await allowed.process(run_id, deadline=deadline, stopped=lambda: False)
    async with database.read_snapshot() as reader:
        shared = await admit_staging_inventory(reader, run_id, checked_reviews=True)
        wrong_harness = await admit_staging_inventory(
            reader, run_id, checked_reviews=True, harness="pi"
        )
        wrong_runtime = await admit_staging_inventory(
            reader, run_id, checked_reviews=True, runtime_name="docker"
        )
        local_team = await admit_staging_inventory(
            reader, run_id, team_agent=True, harness="codex", runtime_name="local"
        )

    assert outcomes == [PromotionOutcome.REFUSED] * len(denied)
    assert applied is PromotionOutcome.APPLIED
    assert shared is owner.team_agent
    assert not wrong_harness
    assert not wrong_runtime
    assert local_team is (example in ("review", "support-topic"))


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [True, False])
async def test_recorded_maintenance_leaves_overdue_claude_queue_untouched(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture, direct: bool
) -> None:
    setup = await scheduler_claim_setup(
        database, preparer, api_capture, harness="claude"
    )
    headers = {"Authorization": str(setup.user.request.authorization)}
    ir = skeleton_ir(harness="claude")
    nodes = child(ir, "graph", "nodes")
    del nodes["gate"], nodes["approve"]
    child(ir, "runtime")["limits"] = {"timeout": "1h"}
    async with client_for(setup.app) as client:
        deployed = await client.post(
            f"{graph_path(GRAPH)}/versions",
            json={"graph": GRAPH, "ir": ir, "resources": []},
            headers=headers,
        )
        assert deployed.status_code == 201, deployed.text
        accepted = await trigger(client, headers)
    run_id = accepted.run_id.removeprefix("run_")
    setup.clock.advance(1)
    promotion = replace(
        pending_promotion(database),
        clock=setup.clock.now,
        identifiers=setup.processor.identifiers,
        harness="claude",
        runtime_name="local",
    )
    profile = installed_worker_profile("2000")
    assert profile is not None
    claude = installed_root_admission(
        database,
        profile.limits,
        promotion.clock,
        promotion.identifiers,
        CLAUDE,
        CAPABILITIES,
    )
    if direct:
        applied = await promotion.process(
            run_id,
            deadline=asyncio.get_running_loop().time() + 10,
            stopped=lambda: False,
        )
        assert applied is PromotionOutcome.APPLIED
    await two_ticks(claude)
    before = await state(database)
    maintenance = recorded_maintenance(promotion, str(before["run"][0]["namespace_id"]))
    foreign = installed_root_admission(
        database,
        profile.limits,
        promotion.clock,
        promotion.identifiers,
        RECORDED,
        CAPABILITIES,
    )
    setup.clock.advance(3602)
    deadline = asyncio.get_running_loop().time() + 10

    async with database.read_snapshot() as reader:
        recorded = await admit_staging_inventory(reader, run_id, checked_reviews=True)
    expired = await maintenance.expire_running(
        run_id, deadline=deadline, stopped=lambda: False
    )
    settled = await maintenance.settle_marked(
        run_id, deadline=deadline, stopped=lambda: False
    )
    await two_ticks(foreign)
    after = await state(database)
    await two_ticks(claude)
    closed = await state(database)

    assert before["run"][0]["status"] == "running"
    assert before["run"][0]["limits"] == {"timeout": "1h"}
    assert [row["status"] for row in before["attempt"]] == ["created"]
    assert not recorded
    assert not expired
    assert not settled
    assert after == before
    assert closed["run"][0]["status"] == "failed"
    assert closed["attempt"][0]["status"] == "cancelled"
    assert closed["attempt"][0]["cancel_cause"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("example", ["support-topic", "review"])
async def test_recorded_maintenance_refuses_docker_graphs(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    example: str,
) -> None:
    run_id = await pending_graph(
        database, preparer, api_capture, tmp_path, example, DOCKER
    )
    promotion = replace(
        pending_promotion(database),
        team_agent=True,
        harness="codex",
        runtime_name="docker",
    )
    deadline = asyncio.get_running_loop().time() + 10
    applied = await promotion.process(run_id, deadline=deadline, stopped=lambda: False)
    assert applied is PromotionOutcome.APPLIED
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == run_id)
            .values(deadline_expired_at=promotion.clock())
        )
    before = await state(database)
    maintenance = recorded_maintenance(promotion, str(before["run"][0]["namespace_id"]))

    async with database.read_snapshot() as reader:
        recorded = await admit_staging_inventory(reader, run_id, checked_reviews=True)
        docker = await admit_staging_inventory(
            reader, run_id, team_agent=True, harness="codex", runtime_name="docker"
        )
    expired = await maintenance.expire_running(
        run_id, deadline=deadline, stopped=lambda: False
    )
    after = await state(database)

    assert docker
    assert not recorded
    assert not expired
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [3, 32])
async def test_personal_transforms_cannot_promote_on_recorded_team(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    size: int,
) -> None:
    user = await seed_case(database, NAMESPACE)
    headers = {"Authorization": str(user.request.authorization)}
    services = deployment_services(database, preparer, "codex")
    app = application(
        database,
        api_capture,
        replace(services, selection=replace(services.selection, personal=True)),
    )
    path = tmp_path / "graph.py"
    path.write_text(
        "from kora.graph import (PARAMS, Constant, Input, JsonType, Project, "
        "Runtime, Schema, graph, node)\n\n"
        f'@graph(namespace="{NAMESPACE}", runtime=Runtime.LOCAL)\n'
        f"def {GRAPH}():\n"
        '    item = node.transform("copy", inputs=[Input("data", PARAMS)], '
        'op=Project([Constant("text", "typed")]), '
        "output_schema=Schema(type=JsonType.OBJECT))\n"
    )
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    ir = compiled.document
    nodes = child(ir, "graph", "nodes")
    for index in range(1, size):
        nodes[f"copy_{index}"] = nodes["copy"]
    async with client_for(app) as client:
        response = await client.post(
            f"{graph_path(GRAPH)}/versions",
            headers=headers,
            json={"graph": GRAPH, "ir": ir, "resources": []},
        )
        assert response.status_code == 201, response.text
        accepted = await trigger(client, headers)
    identity = accepted.run_id.removeprefix("run_")
    promotion = pending_promotion(database)
    team = replace(promotion, checked_reviews=True)
    personal = replace(promotion, personal_codex=True)
    mixed = replace(team, personal_codex=True)
    deadline = asyncio.get_running_loop().time() + 10

    invalid = await mixed.process(identity, deadline=deadline, stopped=lambda: False)
    refused = await team.process(identity, deadline=deadline, stopped=lambda: False)
    applied = await personal.process(identity, deadline=deadline, stopped=lambda: False)
    async with database.read_snapshot() as reader:
        stored = set(
            await reader.scalars(
                select(node_instance.c.node_path).where(
                    node_instance.c.run_id == identity
                )
            )
        )
        admitted = await admit_staging_inventory(reader, identity, personal_codex=True)
        shared = await admit_staging_inventory(reader, identity, checked_reviews=True)
        ambiguous = await admit_staging_inventory(
            reader, identity, checked_reviews=True, personal_codex=True
        )

    assert invalid is refused is PromotionOutcome.REFUSED
    assert applied is PromotionOutcome.APPLIED
    assert stored == nodes.keys()
    assert admitted
    assert not shared
    assert not ambiguous


@pytest.mark.asyncio
async def test_scheduler_promotes_original_pin_after_later_deploy(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    user = await seed_case(database, NAMESPACE)
    headers = {"Authorization": str(user.request.authorization)}
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    promotion = pending_promotion(database)
    ledger = ConnectionLedger(database)
    async with client_for(app) as client:
        original = await deploy(client, headers, "01h")
        accepted = await trigger(client, headers)
        newer = await deploy(client, headers, "02h")
    run_id = accepted.run_id.removeprefix("run_")
    deadline = asyncio.get_running_loop().time() + 10.0

    outcome = await promotion.process(run_id, deadline=deadline, stopped=lambda: False)
    async with database.read_transaction() as reader:
        with await reader.execute(select(run).where(run.c.id == run_id)) as result:
            saved = result.mappings().one()
        with await reader.execute(
            select(event.c.payload).where(
                event.c.run_id == run_id, event.c.kind == "run.started"
            )
        ) as result:
            started = result.scalar_one()
        with await reader.execute(
            select(node_instance.c.node_path).where(node_instance.c.run_id == run_id)
        ) as result:
            nodes = set(result.scalars())

    assert outcome is PromotionOutcome.APPLIED
    assert (
        accepted.graph_version_id == original.graph_version_id != newer.graph_version_id
    )
    assert saved["graph_version_id"] == original.graph_version_id.removeprefix("gv_")
    assert saved["status"] == "running"
    assert saved["limits"] == {"timeout": "01h"}
    assert started["graph_version"] == saved["graph_version_id"]
    assert nodes == {"agent", "gate", "approve"}
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["missing", "overwidth", "wrong_receipt"])
async def test_scheduler_refuses_unadmitted_or_overwidth_source(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    source: str,
) -> None:
    user = await seed_case(database, NAMESPACE)
    headers = {"Authorization": str(user.request.authorization)}
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    promotion = pending_promotion(database)
    ledger = ConnectionLedger(database)
    async with client_for(app) as client:
        await deploy(client, headers, "01h")
        accepted = await trigger(client, headers)
    run_id = accepted.run_id.removeprefix("run_")
    async with database.transaction() as writer:
        match = run_promotion_admission.c.run_id == run_id
        if source == "missing":
            await writer.execute(delete(run_promotion_admission).where(match))
        elif source == "overwidth":
            await writer.execute(
                update(run_promotion_admission)
                .where(match)
                .values(run_bytes=promotion.limits.parent_bytes + 1)
            )
        else:
            receipt_id = (
                select(run_promotion_admission.c.receipt_id)
                .where(match)
                .scalar_subquery()
            )
            await writer.execute(
                update(inbound_event)
                .where(inbound_event.c.id == receipt_id)
                .values(start_outcome={"version": 1})
            )
    deadline = asyncio.get_running_loop().time() + 10.0

    outcome = await promotion.process(run_id, deadline=deadline, stopped=lambda: False)
    async with database.read_transaction() as reader:
        status = await reader.scalar(select(run.c.status).where(run.c.id == run_id))
        node = await reader.scalar(
            select(node_instance.c.id).where(node_instance.c.run_id == run_id)
        )
        started = await reader.scalar(
            select(event.c.id).where(
                event.c.run_id == run_id, event.c.kind == "run.started"
            )
        )

    assert outcome is PromotionOutcome.REFUSED
    assert status == "pending"
    assert node is None
    assert started is None
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()


@contextmanager
def promotion_statements(
    database: Database,
) -> Generator[list[tuple[str, bool]], None, None]:
    statements: list[tuple[str, bool]] = []
    engines = {database.reader_engine.sync_engine, database.writer_engine.sync_engine}

    def capture(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        statements.append((statement.lower(), WRITER_LEASE in connection.info))

    for engine in engines:
        sqlalchemy_event.listen(engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        for engine in engines:
            sqlalchemy_event.remove(engine, "before_cursor_execute", capture)


async def admitted_runs(
    database: Database, run_ids: tuple[str, ...]
) -> dict[str, tuple[object, ...]]:
    statement = (
        select(
            run_promotion_admission.c.run_id,
            run_promotion_admission.c.receipt_id,
            run_promotion_admission.c.run_bytes,
            run_promotion_admission.c.receipt_bytes,
            run_promotion_admission.c.graph_version_id,
            run.c.status,
        )
        .join(run, run.c.id == run_promotion_admission.c.run_id)
        .where(run.c.id.in_(run_ids))
    )
    async with database.read_transaction() as reader:
        with await reader.execute(statement) as result:
            return {row[0]: tuple(row[1:]) for row in result}


@pytest.mark.asyncio
async def test_pending_promotion_skips_blocked_queue_before_payload_or_writer(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    user = await seed_case(database, NAMESPACE)
    headers = {"Authorization": str(user.request.authorization)}
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    promotion = pending_promotion(database)
    independent_graph = "independent"

    async def process(accepted: AcceptedRun) -> PromotionOutcome:
        deadline = asyncio.get_running_loop().time() + 10.0
        return await promotion.process(
            accepted.run_id.removeprefix("run_"),
            deadline=deadline,
            stopped=lambda: False,
        )

    async with client_for(app) as client:
        await deploy(client, headers, "01h", overlap="queue")
        await deploy(client, headers, "01h", graph=independent_graph)
        running = await trigger(client, headers, key="queue-running")
        assert await process(running) is PromotionOutcome.APPLIED
        older = await trigger(client, headers, key="queue-older")
        younger = await trigger(client, headers, key="queue-younger")
        independent = await trigger(
            client, headers, graph=independent_graph, key="queue-independent"
        )
    blocked_ids = tuple(
        candidate.run_id.removeprefix("run_") for candidate in (older, younger)
    )
    running_id = running.run_id.removeprefix("run_")
    independent_id = independent.run_id.removeprefix("run_")
    all_ids = (running_id, *blocked_ids, independent_id)
    before = await admitted_runs(database, all_ids)
    ledger = ConnectionLedger(database)

    with promotion_statements(database) as blocked:
        for candidate in (younger, older):
            await process(candidate)
    blocked_checkouts = ledger.checkouts
    with promotion_statements(database) as available:
        outcome = await process(independent)
    after = await admitted_runs(database, all_ids)
    async with database.read_transaction() as reader:
        with await reader.execute(
            select(event.c.run_id).where(
                event.c.run_id.in_(all_ids), event.c.kind == "run.started"
            )
        ) as result:
            started = set(result.scalars())

    assert set(before) == set(after) == set(all_ids)
    assert blocked_checkouts == len(blocked_ids)
    assert any("run_promotion_admission" in sql for sql, _ in blocked)
    assert all(
        "graph_version_read_admission" not in sql and "v.ir" not in sql and not writer
        for sql, writer in blocked
    )
    assert all(
        after[run_id] == before[run_id] and after[run_id][-1] == "pending"
        for run_id in blocked_ids
    )
    assert after[running_id] == before[running_id]
    assert after[running_id][-1] == "running"
    assert outcome is PromotionOutcome.APPLIED
    assert any("graph_version_read_admission" in sql for sql, _ in available)
    assert any(writer for _, writer in available)
    assert after[independent_id][:-1] == before[independent_id][:-1]
    assert after[independent_id][-1] == "running"
    assert started == {running_id, independent_id}
    assert ledger.outstanding == database.units_in_flight() == 0

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.installed_scheduler import installed_root_admission
from kora.api.installed_worker import installed_worker_profile
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import run
from kora.engine.graph_execution_contract import check_detached_execution_contract
from kora.engine.graph_output_inventory import read_graph_output_inventory
from kora.engine.readiness import prepare_readiness
from kora.engine.subgraphs import Work
from kora.graph import CompiledGraph, compile_graph
from kora.scheduler.loop import bounded_claim_scheduler
from kora.scheduler.subgraphs import SubgraphScheduler
from tests.api.deployment_cases import NAMESPACE, preparer
from tests.api.personal_wave2_support import LOOP
from tests.api.scheduler_claim_support import scheduler_claim_setup
from tests.api.support import api_capture, application, client_for, deployment_services
from tests.api.worker_support import CAPABILITIES
from tests.db.closing import ConnectionLedger
from tests.engine.claim_support import state
from tests.engine.test_graph_output_inventory import observe_calls
from tests.engine.test_pending_promotion import (
    graph_path,
    promotion_statements,
    trigger,
)

__all__ = ["api_capture", "preparer"]


async def unexpected_output(identity: str) -> bytes:
    raise AssertionError("No output has been published")


async def tick(owner: SubgraphScheduler) -> None:
    scheduler = bounded_claim_scheduler(owner.admission, read_output=owner.read_output)
    started = False

    async def stop_after_tick() -> bool:
        nonlocal started
        if started:
            scheduler.stop()
        started = True
        return True

    scheduler.triggers = stop_after_tick
    await scheduler.run()


async def promoted_loop(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    harness: str,
    *,
    publish: bool = False,
) -> tuple[str, SubgraphScheduler]:
    setup = await scheduler_claim_setup(
        database, preparer, api_capture, harness=harness
    )
    services = deployment_services(database, preparer, harness)
    installation = replace(services.selection, personal=True)
    app = application(database, api_capture, replace(services, selection=installation))
    path = tmp_path / "graph.py"
    source = LOOP if publish else LOOP.split("    publish =")[0]
    source = source.replace("Harness.CODEX", f"Harness.{harness.upper()}")
    path.write_text(source.replace('namespace="default"', f'namespace="{NAMESPACE}"'))
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph)
    headers = {"Authorization": str(setup.user.request.authorization)}
    async with client_for(app) as client:
        deployed = await client.post(
            f"{graph_path('workflow')}/versions",
            json={"graph": "workflow", "ir": compiled.document, "resources": []},
            headers=headers,
        )
        assert deployed.status_code == 201, deployed.text
        accepted = await trigger(client, headers, graph="workflow")
    profile = installed_worker_profile("2000")
    assert profile is not None
    setup.clock.advance(1)
    admission = installed_root_admission(
        database,
        profile.limits,
        setup.clock.now,
        setup.processor.identifiers,
        installation,
        CAPABILITIES,
    )
    owner = SubgraphScheduler(admission, unexpected_output)
    await tick(owner)
    return accepted.run_id.removeprefix("run_"), owner


@pytest.mark.asyncio
async def test_admission_defers_the_first_node_waiting_on_a_subgraph(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    _, owner = await promoted_loop(
        database, preparer, api_capture, tmp_path, "pi", publish=True
    )
    operations = (
        check_detached_execution_contract.__code__,
        read_graph_output_inventory.__code__,
        prepare_readiness.__code__,
    )

    with observe_calls(operations) as checks:
        await tick(owner)
    saved = await state(database)
    statuses = {row["node_path"]: row["status"] for row in saved["node_instance"]}

    assert statuses["refine"] == "running"
    assert statuses["publish"] == "pending"
    assert checks == [1, 1, 0]
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("harness", "other"), [("codex", "pi"), ("pi", "codex")])
@pytest.mark.parametrize("phase", ["running", "overdue", "marked"])
async def test_personal_subgraph_requires_the_pinned_harness(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
    harness: str,
    other: str,
    phase: str,
) -> None:
    run_id, owner = await promoted_loop(
        database, preparer, api_capture, tmp_path, harness
    )
    foreign = SubgraphScheduler(
        replace(
            owner.admission,
            installation=replace(owner.admission.installation, harness=other),
        ),
        unexpected_output,
    )
    terminal = phase == "marked"
    if phase != "running":
        for _ in range(2):
            assert await owner.process(
                run_id,
                deadline=asyncio.get_running_loop().time() + 10,
                stopped=lambda: False,
            )
        if terminal:
            assert await owner.process(
                run_id,
                deadline=asyncio.get_running_loop().time() + 10,
                stopped=lambda: False,
                cancel=True,
            )
        else:
            async with database.transaction() as writer:
                await writer.execute(
                    update(run)
                    .where(run.c.id == run_id)
                    .values(deadline_expired_at=owner.admission.clock())
                )
    deadline = asyncio.get_running_loop().time() + 10
    plan = await owner.prepare(run_id, deadline, terminal=terminal)
    assert plan is not None
    before = await state(database)
    ledger = ConnectionLedger(database)

    work = await foreign.apply(run_id, plan, deadline, lambda: False)
    checkouts = ledger.checkouts
    with promotion_statements(database) as statements:
        refused = await foreign.prepare(run_id, deadline, terminal=terminal)
        changed = await foreign.process(
            run_id, deadline=deadline, stopped=lambda: False, terminal=terminal
        )
    direct = await state(database)
    await tick(foreign)
    swept = await state(database)
    await tick(owner)
    matched = await state(database)

    assert direct == swept == before
    assert work == Work()
    assert checkouts == 0
    assert refused is None
    assert not changed
    assert statements
    assert not any(writer for _, writer in statements)
    assert ledger.outstanding == database.units_in_flight() == 0
    saved = matched["run"][0]
    if phase == "running":
        assert len(before["node_instance"]) == 1
        assert saved["status"] == "running"
        assert {row["node_path"] for row in matched["node_instance"]} == {
            "refine",
            "refine@1.seed",
            "refine@1.draft",
            "refine@1.check",
            "refine@1.gate",
            "refine@1.accept",
        }
    elif phase == "overdue":
        assert [row["status"] for row in before["attempt"]] == ["created"]
        assert saved["status"] == "failed"
        assert matched["attempt"][0]["status"] == "cancelled"
        assert matched["attempt"][0]["cancel_cause"] == "timeout"
    else:
        assert before["run"][0]["status"] == "cancelled"
        assert before["run"][0]["needs_scheduling"]
        assert [row["status"] for row in before["attempt"]] == ["cancelled"]
        assert saved["status"] == "cancelled"
        assert not saved["needs_scheduling"]

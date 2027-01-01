import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.installed_worker import installed_worker_profile
from kora.db.connection import Database
from kora.db.tables import attempt, node_instance, run
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.run_cancellation import RunCancellation
from kora.engine.run_materialization import prepare_run_materialization
from kora.engine.run_promotion import PromotionOutcome
from kora.engine.staging_maintenance import StagingMaintenance, admit_staging_inventory
from kora.ir.document import GraphDocument
from kora.ir.personal_dag import dag_issue
from kora.protocols.authentication import NamespaceGrant, Principal
from tests.api.run_read_support import token
from tests.api.test_fan_out_supplied_routes import supplied_ir
from tests.db.seed import FakeClock, Seeder
from tests.engine.promotion_support import PromotionCase, append_pending
from tests.engine.test_pending_promotion import pending_promotion
from tests.engine.test_readiness import save_readiness_source


async def _seed_legacy(
    database: Database, path: Path, max_ir_bytes: int
) -> PromotionCase:
    raw = supplied_ir(path, "fallback_needs_batch")
    graph = GraphDocument.model_validate(raw).graph
    assert dag_issue(graph) is not None
    assert dag_issue(graph, recorded_routes=True) is None
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace("default")
        scope = GraphResourceScope(
            namespace, await seed.graph(namespace, "batch"), seed.new_id()
        )
    checked = await save_readiness_source(database, scope, raw)
    materialization = prepare_run_materialization(
        checked, max_ir_bytes=max_ir_bytes, max_top_level_nodes=32
    )
    return PromotionCase(
        scope,
        checked.pin,
        materialization,
        seed.new_id(),
        seed.new_id(),
        FakeClock(),
        seed.generator,
    )


async def _promoted_attempt(database: Database, base: PromotionCase) -> tuple[str, str]:
    case = await append_pending(database, base)
    assert await case.promote(database) is PromotionOutcome.APPLIED
    node = node_instance.c
    async with database.transaction() as writer:
        scatter = (node.run_id == case.run_id) & (node.node_path == "analysis__batch")
        node_id = await writer.scalar(select(node.id).where(scatter))
        assert isinstance(node_id, str)
        attempt_id = await Seeder(writer, base.clock).attempt(node_id, "created")
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == attempt_id)
            .values(execution_state="not_started")
        )
        await writer.execute(
            update(node_instance)
            .where(node.id == node_id)
            .values(status="queued", attempt_count=1, current_attempt_id=attempt_id)
        )
    return case.run_id, attempt_id


@pytest.mark.asyncio
async def test_legacy_fallback_needs_batch_retires_terminal_cancel_only(
    database: Database, tmp_path: Path
) -> None:
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    limits = profile.limits
    base = await _seed_legacy(
        database,
        tmp_path / "graph.py",
        limits.snapshot.graph.identity.max_encoded_bytes,
    )
    cancel_id, cancelled_attempt = await _promoted_attempt(database, base)
    active_id, active_attempt = await _promoted_attempt(database, base)
    pending = await append_pending(database, base)
    namespace, now, identifiers = (
        base.scope.namespace_id,
        base.clock.now,
        base.identifiers,
    )
    grant = NamespaceGrant(namespace_id=namespace, transcripts=False)
    user = Principal(
        kind="user",
        owner="saved-actor",
        token_id=await token(database, namespace),
        runtime=None,
        namespaces=(grant,),
        approve=False,
        platform=False,
    )
    action = RunCancellation(user, "default", cancel_id, now, identifiers, limits)
    promotion = replace(
        pending_promotion(database),
        clock=now,
        identifiers=identifiers,
        personal_codex=True,
    )
    maintenance = StagingMaintenance(
        database,
        limits.expiry,
        limits.snapshot.sources.attempt_row,
        now,
        identifiers,
        "local",
        personal_codex=True,
    )
    base.clock.advance(1)
    deadline = asyncio.get_running_loop().time() + 10

    async with database.read_snapshot() as reader:
        preview = await action.preview(reader, 0, 50)
    async with database.transaction() as writer:
        outstanding = await action.apply(writer, preview.revision, "retire")
    async with database.read_snapshot() as reader:
        cancellation_status = select(run.c.status, run.c.needs_scheduling).where(
            run.c.id == cancel_id
        )
        before = tuple((await reader.execute(cancellation_status)).one())
    await maintenance.settle_marked(cancel_id, deadline=deadline, stopped=lambda: False)
    await maintenance.settle_marked(active_id, deadline=deadline, stopped=lambda: False)
    promoted = await promotion.process(
        pending.run_id, deadline=deadline, stopped=lambda: False
    )
    async with database.read_snapshot() as reader:
        cancelled_eligible = await admit_staging_inventory(
            reader, cancel_id, personal_codex=True
        )
        active_eligible = await admit_staging_inventory(
            reader, active_id, personal_codex=True
        )
        statuses = select(
            run.c.id, run.c.status, run.c.needs_scheduling, run.c.started_at
        )
        rows = {row[0]: tuple(row[1:]) for row in await reader.execute(statuses)}
        attempts = dict(
            (await reader.execute(select(attempt.c.id, attempt.c.status))).all()
        )

    assert (preview.cancellable, outstanding) == (True, 0)
    assert (before, attempts[cancelled_attempt]) == (("cancelled", True), "cancelled")
    assert promoted is PromotionOutcome.REFUSED
    assert rows[pending.run_id] == ("pending", False, None)
    assert (cancelled_eligible, active_eligible) == (False, False)
    assert rows[active_id][:2] == ("running", True)
    assert attempts[active_attempt] == "created"
    assert rows[cancel_id][:2] == ("cancelled", False)

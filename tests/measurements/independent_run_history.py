import asyncio

from sqlalchemy import func, select

from kora.db.connection import Database
from kora.db.reads import MarkedRunSweep, namespace_outstanding_usage
from kora.db.tables import (
    artifact_version,
    attempt,
    attempt_dispatcher,
    event,
    node_instance,
    run,
    wait,
    worker,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import TransitionLocks
from kora.engine.staging_maintenance import StagingMaintenance
from kora.standalone.personal_service import PersonalService


async def rescan(service: PersonalService) -> set[str]:
    limits = service.profile.limits
    maintenance = StagingMaintenance(
        service.database,
        limits.expiry,
        limits.snapshot.sources.attempt_row,
        service.clock.now,
        service.identifiers,
        "local",
        personal_codex=True,
    )
    stop = asyncio.Event()
    sweep = MarkedRunSweep()
    seen: set[str] = set()
    async with service.database.read_transaction() as reader:
        expected = set(
            (
                await reader.execute(select(run.c.id).where(run.c.needs_scheduling))
            ).scalars()
        )

    while True:
        async with service.database.read_transaction() as reader:
            page = await sweep.next_page(reader)
        for run_id in page.run_ids:
            assert run_id not in seen
            seen.add(run_id)
            changed = await maintenance.settle_marked(
                run_id,
                deadline=asyncio.get_running_loop().time() + limits.read_seconds,
                stopped=stop.is_set,
            )
            assert not changed
        if page.ceiling is None:
            break

    assert seen == expected
    return seen


async def check_new_mark(service: PersonalService, run_id: str) -> None:
    limits = service.profile.limits
    scope = select(run.c.namespace_id, run.c.graph_id, run.c.graph_version_id).where(
        run.c.id == run_id
    )

    async with service.database.transaction() as writer:
        locks = TransitionLocks(writer)
        assert await locks.acquire_run(run_id)
        owner = (await writer.execute(scope)).one()
        context = ExpiryContext(
            writer,
            locks,
            GraphResourceScope(*owner),
            run_id,
            service.clock.now,
            service.identifiers,
            limits.expiry,
            limits.snapshot.sources.attempt_row,
        )
        await locks.acquire_scopes(context.capacity_scopes("local"))
        await context.mark(service.clock.now())
    marked = await rescan(service)
    remaining = await rescan(service)

    assert marked == {run_id}
    assert not remaining


async def check_history(
    database: Database, attempts: dict[str, str], failure: str, slots: int
) -> tuple[int, int]:
    size = len(attempts)
    history = (
        select(
            run.c.id.label("run_id"),
            run.c.status.label("run_status"),
            node_instance.c.status.label("node_status"),
            attempt.c.id.label("attempt_id"),
            attempt.c.status,
            attempt.c.error_class,
            attempt.c.created_at,
            attempt_dispatcher.c.granted_at,
            attempt_dispatcher.c.closed_at,
            attempt.c.finished_at,
            run.c.finished_at.label("run_finished"),
        )
        .select_from(run)
        .join(node_instance, node_instance.c.run_id == run.c.id)
        .join(attempt, attempt.c.node_instance_id == node_instance.c.id)
        .join(attempt_dispatcher, attempt_dispatcher.c.attempt_id == attempt.c.id)
        .where(
            attempt.c.lease_owner.is_(None),
            attempt.c.lease_until.is_(None),
            attempt.c.execution_state == "stopped",
            attempt.c.recovery_required.is_(False),
            attempt_dispatcher.c.evidence.is_not(None),
        )
        .order_by(attempt.c.created_at)
    )

    async with database.read_transaction() as reader:
        namespace = await reader.scalar(select(run.c.namespace_id))
        assert isinstance(namespace, str)
        outstanding = await namespace_outstanding_usage(reader, namespace)
        capacities = (await reader.execute(select(worker.c.capacity))).scalars().all()
        rows = (await reader.execute(history)).all()
        waits = (await reader.execute(select(wait.c.status, wait.c.reason))).all()
        terminal = (
            await reader.execute(
                select(event.c.run_id, event.c.kind).where(
                    event.c.kind.in_(("run.succeeded", "run.failed", "run.cancelled"))
                )
            )
        ).all()
        counts = [
            await reader.scalar(select(func.count()).select_from(table))
            for table in (
                run,
                node_instance,
                attempt,
                attempt_dispatcher,
                artifact_version,
            )
        ]

    assert outstanding == 0
    assert capacities == [slots]
    assert counts == [size, size, size, size, 2 * (size - 1)]
    assert len(terminal) == len(rows) == size
    assert {"run_" + key: state for key, state in terminal} == {
        key: "run.failed" if key == failure else "run.succeeded" for key in attempts
    }
    assert {"run_" + row.run_id: row.attempt_id for row in rows} == attempts
    reservations = [(row.created_at, 1) for row in rows]
    reservations.extend((row.finished_at, -1) for row in rows)
    intervals = [(row.granted_at, 1) for row in rows]
    intervals.extend((row.closed_at, -1) for row in rows)
    for row in rows:
        failed = "run_" + row.run_id == failure
        expected = "failed" if failed else "succeeded"
        assert row.run_status == row.node_status == row.status == expected
        assert row.error_class == ("artifact_invalid" if failed else None)
        assert row.created_at <= row.granted_at < row.closed_at <= row.finished_at
        assert row.finished_at <= row.run_finished
    for lifetime in (reservations, intervals):
        occupied = peak = 0
        for _, delta in sorted(lifetime):
            occupied += delta
            assert 0 <= occupied <= slots
            peak = max(peak, occupied)
        assert peak == slots
        assert occupied == 0
    assert waits
    for status, reason in waits:
        assert status == "satisfied"
        assert reason["kind"] == "concurrency_limit"
        assert reason["scope"]["kind"] == "global"
        assert reason["limit_name"] == "max_running_attempts"
        assert reason["limit"] == reason["used"] == slots
    return len(waits), peak

import asyncio
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, utc_now
from kora.db.connection import Database
from kora.db.pending_head_discovery import PendingHeadSweep
from kora.db.tables import approval_request, node_instance, run, wait
from kora.engine.bound_approval import (
    BoundApprovalSpec,
    HeadReader,
    open_bound_approval,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.locks import TransitionLocks
from kora.ir.json import JsonObjectField
from kora.ir.vcs_ref import VcsRef
from kora.observability import LoggingSettings
from kora.plugins.vcs.fake.provider import DirVcs
from kora.plugins.vcs.git.provider import GitVcs
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.scheduler.pending_head import ObservationCreditPool, PendingHeadObserver
from tests.db.seed import Seeder
from tests.engine.promotion_support import READ_LIMITS
from tests.engine.test_bound_approval import (
    BoundCase,
    delete_branch,
    make_ref,
    make_spec,
    open_case_approval,
    push_new_commit,
    seed_bound_case,
)
from tests.plugins.vcs.git_support import GONE_REPO, make_world
from tests.scheduler.test_first_claim_scheduler import scheduler


@pytest.fixture
def kora_capture() -> Generator[Capture]:
    with captured(
        CONFORMANCE_COMPONENT, LoggingSettings(), "pending-head-scheduler", utc_now
    ) as capture:
        yield capture


class _TrackingReader:
    def __init__(self, inner: HeadReader, database: Database) -> None:
        self.inner = inner
        self.database = database
        self.calls = 0
        self.in_flight_db: list[int] = []

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        self.calls += 1
        self.in_flight_db.append(self.database.units_in_flight())
        return await self.inner.head_sha(ref, ctx)


class _SlowReader:
    def __init__(
        self,
        sha: str,
        started: asyncio.Event,
        gate: asyncio.Event,
        *,
        ready_after: int = 1,
    ) -> None:
        self.sha = sha
        self.started = started
        self.gate = gate
        self.ready_after = ready_after
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.cancelled = 0

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if self.active == self.ready_after:
            self.started.set()
        try:
            await self.gate.wait()
            return self.sha
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1


class _ScriptedReader:
    def __init__(self, outcomes: list[str | KoraProtocolError]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        self.calls += 1
        item = self.outcomes.pop(0)
        if isinstance(item, KoraProtocolError):
            raise item
        return item


async def _add_bound_approval(
    database: Database,
    case: BoundCase,
    world_ref: VcsRef,
    sha: str,
    *,
    suffix: str,
) -> tuple[str, str, str]:
    async with database.transaction() as writer:
        seed = Seeder(writer, case.clock, case.identifiers)
        run_id = await seed.run(
            case.scope.namespace_id,
            case.scope.graph_id,
            case.scope.version_id,
            needs_scheduling=False,
        )
        node_id = await seed.node(run_id, f"approve_{suffix}", status="pending")
        from kora.db.tables import artifact_version
        from tests.db.seed import DIGEST

        artifact_id = seed.new_id()
        await writer.execute(
            artifact_version.insert().values(
                id=artifact_id,
                run_id=run_id,
                node_instance_id=node_id,
                attempt_id=None,
                output_name="patch",
                type_name="VcsRef",
                contract_digest=DIGEST,
                validation_result={"outcome": "valid"},
                digest_selection=[""],
                derived_payload=None,
                cel_projection=None,
                cel_projection_set=None,
                digest=DIGEST,
                storage_ref=None,
                size=16,
                inline={},
                payload_digest=DIGEST,
                status="published",
                payload_state="present",
                worker_id=None,
                image_digest=None,
                **seed.stamps(),
            )
        )
        locks = TransitionLocks(writer)
        await locks.acquire_run(run_id)
        context = ExpiryContext(
            writer,
            locks,
            case.scope,
            run_id,
            case.clock.now,
            case.identifiers,
            READ_LIMITS,
            1_000_000,
        )
        opened = await open_bound_approval(
            context,
            BoundApprovalSpec(
                node_id=node_id,
                node_path=f"approve_{suffix}",
                context_artifact_version_id=artifact_id,
                bound_commit_sha=sha,
                gate_digests={"gate": "a" * 64},
                target_ref=world_ref,
                form=JsonObjectField({"version": 2, "question": "Ship?"}),
                wake_at=case.wake_at,
            ),
        )
    return run_id, opened.approval_id, opened.wait_id


def test_credit_pool_bounds_and_rejects_invalid_capacity() -> None:
    pool = ObservationCreditPool(2)

    first = pool.try_acquire()
    second = pool.try_acquire()
    third = pool.try_acquire()
    pool.release()
    fourth = pool.try_acquire()
    pool.release()
    pool.release()

    assert first is True
    assert second is True
    assert third is False
    assert fourth is True
    assert pool.in_use == 0
    assert pool.available == 2
    with pytest.raises(ValueError, match="capacity"):
        ObservationCreditPool(0)
    with pytest.raises(RuntimeError):
        pool.release()


def test_git_and_dir_vcs_satisfy_reads_heads_protocol() -> None:
    from kora.executor.entry import ReadsHeads

    git_bases = GitVcs.__mro__
    dir_bases = DirVcs.__mro__

    assert ReadsHeads in git_bases
    assert ReadsHeads in dir_bases
    assert callable(GitVcs.head_sha)
    assert callable(DirVcs.head_sha)


@pytest.mark.asyncio
async def test_sweep_paginates_bound_approvals_and_rewinds(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    ref = make_ref(world, world.base)
    first = await open_case_approval(database, case, make_spec(case, world))
    _, second_id, _ = await _add_bound_approval(
        database, case, ref, world.base, suffix="b"
    )
    _, third_id, _ = await _add_bound_approval(
        database, case, ref, world.base, suffix="c"
    )
    async with database.transaction() as writer:
        seed = Seeder(writer, case.clock, case.identifiers)
        u_run = await seed.run(
            case.scope.namespace_id, case.scope.graph_id, case.scope.version_id
        )
        u_node = await seed.node(u_run, "unbound", status="waiting")
        u_wait = seed.new_id()
        await writer.execute(
            wait.insert().values(
                id=u_wait,
                node_instance_id=u_node,
                attempt_id=None,
                kind="approval",
                status="open",
                **seed.stamps(),
            )
        )
        await writer.execute(
            approval_request.insert().values(
                id=u_node,
                node_instance_id=u_node,
                wait_id=u_wait,
                channel="inbox",
                form={"version": 1},
                bound_commit_sha=None,
                run_cost={},
                status="pending",
                **seed.stamps(),
            )
        )
    sweep = PendingHeadSweep(page_size=2)

    async with database.read_transaction() as reader:
        page1 = await sweep.next_page(reader)
        page2 = await sweep.next_page(reader)
    sweep.rewind_to(page1.candidates[0].approval_id, page1.ceiling)
    async with database.read_transaction() as reader:
        rewound = await sweep.next_page(reader)

    expected_ids = sorted([first.approval_id, second_id, third_id])
    assert [c.approval_id for c in page1.candidates] == expected_ids[:2]
    assert [c.approval_id for c in page2.candidates] == expected_ids[2:]
    assert [c.approval_id for c in rewound.candidates] == expected_ids[1:]


@pytest.mark.asyncio
async def test_observer_invalidates_moved_candidate_outside_db_transactions(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    moved_sha = push_new_commit(world, "moved content")
    reader = _TrackingReader(world.provider, database)
    pool = ObservationCreditPool(capacity=2)
    observer = PendingHeadObserver(
        database,
        reader,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    sweep = PendingHeadSweep(page_size=10)

    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    result = await observer.process_page(page, lambda: False)
    async with database.read_transaction() as conn:
        req_row = (
            await conn.execute(
                select(
                    approval_request.c.status,
                    approval_request.c.observed_head_sha,
                    approval_request.c.evaluation_error,
                ).where(approval_request.c.id == opened.approval_id)
            )
        ).one()
        wait_row = (
            await conn.execute(
                select(wait.c.status, wait.c.reason).where(wait.c.id == opened.wait_id)
            )
        ).one()
        node_status = await conn.scalar(
            select(node_instance.c.status).where(node_instance.c.id == case.node_id)
        )
        needs_scheduling = await conn.scalar(
            select(run.c.needs_scheduling).where(run.c.id == case.run_id)
        )

    assert result.changed is True
    assert result.deferred is False
    assert result.physical_calls == 1
    assert reader.calls == 1
    assert reader.in_flight_db == [0]
    assert pool.in_use == 0
    assert req_row.status == "invalidated"
    assert req_row.observed_head_sha == moved_sha
    assert req_row.evaluation_error == {
        "error_class": "candidate_moved",
        "reason": "candidate_moved",
    }
    assert wait_row.status == "cancelled"
    assert wait_row.reason == {
        "error_class": "candidate_moved",
        "code": "candidate_moved",
    }
    assert node_status == "failed"
    assert needs_scheduling is True


@pytest.mark.asyncio
async def test_observer_invalidates_missing_ref_as_artifact_invalid(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    delete_branch(world)
    pool = ObservationCreditPool(capacity=1)
    observer = PendingHeadObserver(
        database,
        world.provider,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    sweep = PendingHeadSweep(page_size=10)

    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    result = await observer.process_page(page, lambda: False)
    async with database.read_transaction() as conn:
        req_row = (
            await conn.execute(
                select(
                    approval_request.c.status,
                    approval_request.c.evaluation_error,
                ).where(approval_request.c.id == opened.approval_id)
            )
        ).one()

    assert result.changed is True
    assert pool.in_use == 0
    assert req_row.status == "invalidated"
    assert req_row.evaluation_error == {
        "error_class": "artifact_invalid",
        "reason": "vcs_ref_missing",
    }


@pytest.mark.asyncio
async def test_observer_persists_backoff_across_restart_and_skips_credits(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await open_case_approval(database, case, make_spec(case, world, repo=GONE_REPO))
    pool = ObservationCreditPool(capacity=1)
    observer_one = PendingHeadObserver(
        database,
        world.provider,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    sweep = PendingHeadSweep(page_size=10)

    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    first = await observer_one.process_page(page, lambda: False)
    observer_restarted = PendingHeadObserver(
        database,
        world.provider,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    during_backoff = await observer_restarted.process_page(page, lambda: False)
    case.clock.moment = case.clock.moment + timedelta(seconds=10)
    scripted = _ScriptedReader([world.base])
    observer_recovered = PendingHeadObserver(
        database,
        scripted,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    after_backoff = await observer_recovered.process_page(page, lambda: False)

    assert first.changed is False
    assert first.physical_calls == 1
    assert during_backoff.changed is False
    assert during_backoff.physical_calls == 0
    assert after_backoff.changed is False
    assert after_backoff.physical_calls == 1
    assert scripted.calls == 1
    assert pool.in_use == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [1, 2])
async def test_observer_cancels_in_flight_calls_and_releases_credits_on_stop(
    database: Database, tmp_path: Path, kora_capture: Capture, capacity: int
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await open_case_approval(database, case, make_spec(case, world))
    await _add_bound_approval(
        database, case, make_ref(world, world.base), world.base, suffix="b"
    )
    started = asyncio.Event()
    slow = _SlowReader(world.base, started, asyncio.Event(), ready_after=capacity)
    pool = ObservationCreditPool(capacity=capacity)
    observer = PendingHeadObserver(
        database,
        slow,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    sweep = PendingHeadSweep(page_size=10)
    stopped = False

    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    task = asyncio.create_task(observer.process_page(page, lambda: stopped))
    await asyncio.wait_for(started.wait(), timeout=5.0)
    assert pool.in_use == capacity
    stopped = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert slow.cancelled == capacity
    assert slow.active == 0
    assert pool.in_use == 0
    assert pool.available == capacity


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [1, 2])
async def test_scheduler_stop_drains_heads_without_starting_another(
    database: Database, tmp_path: Path, kora_capture: Capture, capacity: int
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await open_case_approval(database, case, make_spec(case, world))
    ref = make_ref(world, world.base)
    await _add_bound_approval(database, case, ref, world.base, suffix="b")
    await _add_bound_approval(database, case, ref, world.base, suffix="c")
    readers = [
        _SlowReader(world.base, asyncio.Event(), asyncio.Event()) for _ in range(3)
    ]
    pending = iter(readers)

    class ControlledReader:
        async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
            reader = next(pending)
            if reader is readers[0]:
                task = asyncio.current_task()
                assert task is not None
                task.add_done_callback(lambda _: readers[1].gate.set())
            return await reader.head_sha(ref, ctx)

    pool = ObservationCreditPool(capacity=capacity)
    observer = PendingHeadObserver(
        database,
        ControlledReader(),
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
        per_tick_budget=3,
    )
    owner = scheduler(database, case.clock, 55, pending_heads=observer)

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        tasks.create_task(owner.run())
        for reader in readers[:capacity]:
            await reader.started.wait()
        owner.stop()
        readers[0].gate.set()

    assert [r.calls for r in readers] == [1, capacity - 1, 0]
    assert all(r.cancelled == 0 for r in readers)
    assert all(r.active == 0 for r in readers)
    assert pool.available == capacity
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [1, 2])
async def test_observer_enforces_per_tick_budget_and_defers_remaining(
    database: Database, tmp_path: Path, kora_capture: Capture, budget: int
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    ref = make_ref(world, world.base)
    await open_case_approval(database, case, make_spec(case, world))
    await _add_bound_approval(database, case, ref, world.base, suffix="b")
    await _add_bound_approval(database, case, ref, world.base, suffix="c")
    scripted = _ScriptedReader([world.base, world.base, world.base])
    pool = ObservationCreditPool(capacity=2)
    checks = 0

    def context() -> ProtocolContext:
        nonlocal checks
        checks += 1
        return world.context()

    observer = PendingHeadObserver(
        database,
        scripted,
        context,
        case.clock.now,
        case.identifiers,
        pool=pool,
        per_tick_budget=budget,
    )
    sweep = PendingHeadSweep(page_size=10)

    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    batch = await observer.process_page(page, lambda: False)
    sweep.rewind_to(batch.rewind_cursor, batch.rewind_ceiling)
    async with database.read_transaction() as conn:
        next_page = await sweep.next_page(conn)

    assert len(page.candidates) == 3
    assert batch.deferred is True
    assert checks == scripted.calls == batch.physical_calls == budget
    assert batch.rewind_cursor == page.candidates[budget - 1].approval_id
    assert next_page.candidates == page.candidates[budget:]
    assert pool.in_use == 0


@pytest.mark.asyncio
async def test_backoff_leaves_tick_budget_for_next_approval(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await open_case_approval(database, case, make_spec(case, world, repo=GONE_REPO))
    ref = make_ref(world, world.base)
    await _add_bound_approval(database, case, ref, world.base, suffix="b")
    await _add_bound_approval(database, case, ref, world.base, suffix="c")
    sweep = PendingHeadSweep(page_size=10)
    pool = ObservationCreditPool(capacity=2)
    observer = PendingHeadObserver(
        database,
        world.provider,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
        per_tick_budget=1,
    )
    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    first = await observer.process_page(page, lambda: False)

    second = await observer.process_page(page, lambda: False)
    sweep.rewind_to(second.rewind_cursor, second.rewind_ceiling)
    async with database.read_transaction() as conn:
        remaining = await sweep.next_page(conn)
    last = await observer.process_page(remaining, lambda: False)

    assert first.physical_calls == second.physical_calls == last.physical_calls == 1
    assert first.rewind_cursor == page.candidates[0].approval_id
    assert second.rewind_cursor == page.candidates[1].approval_id
    assert remaining.candidates == page.candidates[2:]
    assert last.deferred is False
    assert pool.in_use == 0


@pytest.mark.asyncio
async def test_observer_returns_noop_when_run_cancelled_during_check(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    moved_sha = push_new_commit(world, "moved after cancel")
    started = asyncio.Event()
    gate = asyncio.Event()
    slow = _SlowReader(moved_sha, started, gate)
    pool = ObservationCreditPool(capacity=1)
    observer = PendingHeadObserver(
        database,
        slow,
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    sweep = PendingHeadSweep(page_size=10)

    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    task = asyncio.create_task(observer.process_page(page, lambda: False))
    await asyncio.wait_for(started.wait(), timeout=5.0)
    async with database.transaction() as writer:
        await writer.execute(
            update(run).where(run.c.id == case.run_id).values(status="cancelled")
        )
    gate.set()
    batch = await task
    async with database.read_transaction() as conn:
        status = await conn.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )

    assert batch.changed is False
    assert batch.physical_calls == 1
    assert status == "pending"
    assert pool.in_use == 0


@pytest.mark.asyncio
async def test_observer_isolates_transient_db_lock_error_and_releases_credit(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    from kora.engine.locks import LockError

    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await open_case_approval(database, case, make_spec(case, world))

    class _LockErrorReader:
        async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
            raise LockError("simulated lock timeout")

    pool = ObservationCreditPool(capacity=1)
    observer = PendingHeadObserver(
        database,
        _LockErrorReader(),
        world.context,
        case.clock.now,
        case.identifiers,
        pool=pool,
    )
    sweep = PendingHeadSweep(page_size=10)

    async with database.read_transaction() as conn:
        page = await sweep.next_page(conn)
    batch = await observer.process_page(page, lambda: False)

    assert batch.changed is False
    assert batch.physical_calls == 1
    assert pool.in_use == 0
    assert pool.available == 1

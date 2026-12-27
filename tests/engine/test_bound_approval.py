import asyncio
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, utc_now
from kora.db.connection import Database, Dialect
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    approval_request,
    artifact_version,
    event,
    node_instance,
    run,
    wait,
)
from kora.engine.bound_approval import (
    MAX_BACKOFF_FAILURES,
    MAX_BACKOFF_SECONDS,
    MAX_EVALUATION_ERROR_BYTES,
    MAX_GATE_DIGESTS,
    MAX_OBSERVATION_BYTES,
    ApprovedHeadInvalid,
    BoundApprovalConflict,
    BoundApprovalInvalid,
    BoundApprovalSpec,
    HeadReader,
    ObservationBackoff,
    OpenedBoundApproval,
    PendingHeadObservation,
    PendingHeadTarget,
    check_bound_head,
    is_commit_sha,
    observe_pending_head,
    open_bound_approval,
    read_bound_approval,
    resolve_bound_approval,
    snapshot_bound_approval,
    verify_approved_head,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.inbox import pending as pending_unbound_inbox
from kora.engine.locks import TransitionLocks
from kora.ir.cost import RunCost
from kora.ir.json import JsonObjectField
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref import VcsRef
from kora.observability import LoggingSettings
from kora.protocols.authentication import NamespaceGrant, Principal
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.inbox import BoundInboxAnswer
from tests.db.seed import DIGEST, START, FakeClock, Seeder, fixed_randomness
from tests.engine.promotion_support import READ_LIMITS
from tests.plugins.vcs.git_support import GONE_REPO, REPO, World, git, make_world

BRANCH = "main"
GATE_DIGEST_A = "a" * 64
GATE_DIGEST_B = "b" * 64
MAX_INITIAL_SHA1_BYTES = 64_449


@pytest.fixture
def kora_capture() -> Generator[Capture]:
    with captured(
        CONFORMANCE_COMPONENT, LoggingSettings(), "bound-approval", utc_now
    ) as capture:
        yield capture


@dataclass(frozen=True, slots=True)
class BoundCase:
    scope: GraphResourceScope
    run_id: str
    node_id: str
    node_path: str
    artifact_id: str
    clock: FakeClock
    identifiers: IdentifierGenerator
    wake_at: datetime


def make_ref(
    world: World, commit: str, *, repo: str = REPO, branch: str = BRANCH
) -> VcsRef:
    return VcsRef.model_validate(
        {
            "repo": repo,
            "branch": branch,
            "commit": commit,
            "base_commit": world.base,
            "changed_paths": ["a.txt"],
            "diff_stat": "1 file changed",
            "pushed_by": world.provider.remotes[REPO].principal.model_dump(),
        }
    )


def push_new_commit(world: World, content: str, branch: str = BRANCH) -> str:
    target = world.seed / "a.txt"
    target.write_text(content, encoding="utf-8")
    git(world.home, "add", "a.txt", cwd=world.seed)
    git(world.home, "commit", "-q", "-m", "update candidate", cwd=world.seed)
    commit = git(world.home, "rev-parse", "HEAD", cwd=world.seed)
    git(
        world.home,
        "push",
        "-q",
        str(world.remote),
        f"HEAD:refs/heads/{branch}",
        cwd=world.seed,
    )
    return commit


def delete_branch(world: World, branch: str = BRANCH) -> None:
    git(
        world.home,
        f"--git-dir={world.remote}",
        "update-ref",
        "-d",
        f"refs/heads/{branch}",
    )


async def seed_bound_case(
    database: Database,
    node_status: str = "pending",
    *,
    namespace_name: str = "default",
    random_seed: int = 7,
) -> BoundCase:
    clock = FakeClock(START)
    identifiers = IdentifierGenerator(clock.now, fixed_randomness(random_seed))
    async with database.transaction() as writer:
        seed = Seeder(writer, clock, identifiers)
        namespace_id = await seed.namespace(namespace_name)
        graph_id = await seed.graph(namespace_id)
        version_id = await seed.graph_version(graph_id)
        run_id = await seed.run(
            namespace_id, graph_id, version_id, needs_scheduling=False
        )
        node_id = await seed.node(run_id, "approve_release", status=node_status)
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
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == node_id)
            .values(consumed_versions={"prior": "keep"})
        )
    return BoundCase(
        scope=GraphResourceScope(namespace_id, graph_id, version_id),
        run_id=run_id,
        node_id=node_id,
        node_path="approve_release",
        artifact_id=artifact_id,
        clock=clock,
        identifiers=identifiers,
        wake_at=START + timedelta(hours=1),
    )


def make_spec(
    case: BoundCase,
    world: World,
    *,
    repo: str = REPO,
    commit: str | None = None,
    gate_digests: dict[str, str] | None = None,
    wake_at: datetime | None = None,
) -> BoundApprovalSpec:
    sha = world.base if commit is None else commit
    return BoundApprovalSpec(
        node_id=case.node_id,
        node_path=case.node_path,
        context_artifact_version_id=case.artifact_id,
        bound_commit_sha=sha,
        gate_digests=(
            {"tests": GATE_DIGEST_B, "checks": GATE_DIGEST_A}
            if gate_digests is None
            else gate_digests
        ),
        target_ref=make_ref(world, sha, repo=repo),
        form=JsonObjectField({"version": 2, "question": "Approve release?"}),
        wake_at=case.wake_at if wake_at is None else wake_at,
    )


def sized_approval(spec: BoundApprovalSpec, initial_bytes: int) -> BoundApprovalSpec:
    target = PendingHeadTarget(
        ref=spec.target_ref,
        bound_commit_sha=spec.bound_commit_sha,
        gate_digests=spec.gate_digests,
    )
    observation = PendingHeadObservation(
        current=target,
        bound_commit_sha=spec.bound_commit_sha,
        gate_digests=spec.gate_digests,
    )
    extra = initial_bytes - len(observation.model_dump_json().encode())
    assert extra >= 0
    padding = "é" * (extra // 2) + "x" * (extra % 2)
    document = spec.model_dump(mode="json")
    document["target_ref"]["diff_stat"] += padding
    return BoundApprovalSpec.model_validate(document)


async def open_case_approval(
    database: Database,
    case: BoundCase,
    spec: BoundApprovalSpec,
    *,
    acquire_lock: bool = True,
) -> OpenedBoundApproval:
    async with database.transaction() as writer:
        locks = TransitionLocks(writer)
        if acquire_lock:
            await locks.acquire_run(case.run_id)
        context = ExpiryContext(
            writer,
            locks,
            case.scope,
            case.run_id,
            case.clock.now,
            case.identifiers,
            READ_LIMITS,
            1_000_000,
        )
        return await open_bound_approval(context, spec)


class ObservingReader:
    def __init__(self, inner: HeadReader, database: Database) -> None:
        self.inner = inner
        self.database = database
        self.calls = 0
        self.in_flight_during_call: list[int] = []
        self.writer_free_during_call: list[bool] = []

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        self.calls += 1
        self.in_flight_during_call.append(self.database.units_in_flight())
        self.writer_free_during_call.append(self.database.writer_is_free())
        return await self.inner.head_sha(ref, ctx)


class BarrierReader:
    def __init__(self, inner: HeadReader) -> None:
        self.inner = inner
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        self.entered.set()
        await self.release.wait()
        return await self.inner.head_sha(ref, ctx)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0" * 40, True),
        ("f" * 64, True),
        ("A" * 40, False),
        ("0" * 39, False),
        ("0" * 65, False),
        ("g" * 40, False),
        (123, False),
    ],
)
def test_is_commit_sha_validates_hex_length(value: object, expected: bool) -> None:
    candidate = value

    result = is_commit_sha(candidate)

    assert result is expected


def test_bound_approval_spec_rejects_mismatched_and_oversized_inputs(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    valid_ref = make_ref(world, world.base)

    with pytest.raises(ValidationError):
        BoundApprovalSpec(
            node_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
            node_path="approve",
            context_artifact_version_id="01ARZ3NDEKTSV4RRFFQ69G5FAW",
            bound_commit_sha="f" * 40,
            gate_digests={},
            target_ref=valid_ref,
            form=JsonObjectField({"question": "ok"}),
        )
    with pytest.raises(ValidationError):
        BoundApprovalSpec(
            node_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
            node_path="approve",
            context_artifact_version_id="01ARZ3NDEKTSV4RRFFQ69G5FAW",
            bound_commit_sha=world.base,
            gate_digests={
                f"gate_{index}": GATE_DIGEST_A for index in range(MAX_GATE_DIGESTS + 1)
            },
            target_ref=valid_ref,
            form=JsonObjectField({"question": "ok"}),
        )
    with pytest.raises(ValidationError):
        BoundApprovalSpec(
            node_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
            node_path="approve",
            context_artifact_version_id="01ARZ3NDEKTSV4RRFFQ69G5FAW",
            bound_commit_sha=world.base,
            gate_digests={"checks": "not-a-sha256"},
            target_ref=valid_ref,
            form=JsonObjectField({"question": "ok"}),
        )

    assert is_commit_sha(world.base)


def test_check_bound_head_handles_unchanged_moved_missing_and_unreachable() -> None:
    bound = "1" * 40
    moved = "2" * 40

    unchanged = check_bound_head(bound, bound)

    assert unchanged == bound
    with pytest.raises(ApprovedHeadInvalid) as moved_error:
        check_bound_head(bound, moved)
    assert moved_error.value.error_class is ErrorClass.CANDIDATE_MOVED
    assert moved_error.value.observed_head_sha == moved
    with pytest.raises(ApprovedHeadInvalid) as missing_error:
        check_bound_head(bound, None, error_code="vcs_ref_missing")
    assert missing_error.value.error_class is ErrorClass.ARTIFACT_INVALID
    assert missing_error.value.reason == "vcs_ref_missing"
    with pytest.raises(KoraProtocolError) as unreachable_error:
        check_bound_head(bound, None, error_code="vcs_remote_unreachable")
    assert unreachable_error.value.code == "vcs_remote_unreachable"
    assert unreachable_error.value.retryable is True
    with pytest.raises(BoundApprovalInvalid):
        check_bound_head("bad", bound)


@pytest.mark.asyncio
async def test_open_bound_approval_persists_columns_and_isolates_unbound_inbox(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    spec = make_spec(case, world)

    opened = await open_case_approval(database, case, spec)
    async with database.read_transaction() as reader:
        req = (
            (
                await reader.execute(
                    select(approval_request).where(
                        approval_request.c.id == opened.approval_id
                    )
                )
            )
            .mappings()
            .one()
        )
        timer = (
            (await reader.execute(select(wait).where(wait.c.id == opened.wait_id)))
            .mappings()
            .one()
        )
        node = (
            (
                await reader.execute(
                    select(node_instance).where(node_instance.c.id == case.node_id)
                )
            )
            .mappings()
            .one()
        )
        events = [
            row.kind
            for row in (
                await reader.execute(
                    select(event.c.kind)
                    .where(event.c.run_id == case.run_id)
                    .order_by(event.c.id)
                )
            ).all()
        ]
        unbound_items = await pending_unbound_inbox(
            reader, case.scope.namespace_id, run_id=case.run_id
        )

    assert req["status"] == "pending"
    assert req["bound_commit_sha"] == world.base
    if database.dialect is Dialect.SQLITE:
        assert list(req["bound_digests"].keys()) == ["checks", "tests"]
    assert req["bound_digests"] == {"checks": GATE_DIGEST_A, "tests": GATE_DIGEST_B}
    assert req["observed_head_sha"] is None
    assert req["context_artifact_version_id"] == case.artifact_id
    assert req["run_cost_version"] == 1
    assert req["delivery"] == {
        "version": 1,
        "marker": opened.approval_id,
        "desired_state": "open",
        "revision": 1,
    }
    assert timer["kind"] == "approval"
    assert timer["status"] == "open"
    assert timer["wake_at"] == case.wake_at
    parsed = PendingHeadObservation.model_validate(timer["observation"])
    assert parsed.current is not None
    assert parsed.current.bound_commit_sha == world.base
    assert parsed.current.ref == spec.target_ref
    assert node["status"] == "waiting"
    assert node["consumed_versions"] == {"prior": "keep", "context": case.artifact_id}
    assert events == ["node.waiting", "approval.requested"]
    assert unbound_items == []
    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_open_bound_approval_refuses_missing_lock_duplicate_and_terminal_node(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    terminal = await seed_bound_case(
        database, node_status="succeeded", namespace_name="other", random_seed=8
    )
    spec = make_spec(case, world)
    terminal_spec = make_spec(terminal, world)

    with pytest.raises(BoundApprovalConflict):
        await open_case_approval(database, case, spec, acquire_lock=False)
    await open_case_approval(database, case, spec)
    with pytest.raises(BoundApprovalConflict):
        await open_case_approval(database, case, spec)
    with pytest.raises(BoundApprovalConflict):
        await open_case_approval(database, terminal, terminal_spec)

    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_observe_pending_head_unchanged_fetches_outside_transaction(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    case.clock.advance(15)
    reader_spy = ObservingReader(world.provider, database)

    outcome = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        reader_spy,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    async with database.read_transaction() as reader:
        req = (
            (
                await reader.execute(
                    select(approval_request).where(
                        approval_request.c.id == opened.approval_id
                    )
                )
            )
            .mappings()
            .one()
        )
        timer = (
            (await reader.execute(select(wait).where(wait.c.id == opened.wait_id)))
            .mappings()
            .one()
        )
        node_status = await reader.scalar(
            select(node_instance.c.status).where(node_instance.c.id == case.node_id)
        )

    assert outcome.status == "unchanged"
    assert outcome.observed_head_sha == world.base
    assert reader_spy.calls == 1
    assert reader_spy.in_flight_during_call == [0]
    assert reader_spy.writer_free_during_call == [True]
    assert req["status"] == "pending"
    assert req["observed_head_sha"] == world.base
    assert timer["status"] == "open"
    assert timer["wake_at"] == case.wake_at
    parsed = PendingHeadObservation.model_validate(timer["observation"])
    assert parsed.current is not None
    assert parsed.last_observed_at == case.clock.now()
    assert parsed.last_observed_head_sha == world.base
    assert parsed.backoff.failures == 0
    assert node_status == "waiting"


@pytest.mark.asyncio
async def test_observe_pending_head_invalidates_moved_commit_and_is_idempotent(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    moved_sha = push_new_commit(world, "changed after review\n")
    case.clock.advance(30)
    reader_spy = ObservingReader(world.provider, database)

    first = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        reader_spy,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    second = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        reader_spy,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    async with database.read_transaction() as reader:
        req = (
            (
                await reader.execute(
                    select(approval_request).where(
                        approval_request.c.id == opened.approval_id
                    )
                )
            )
            .mappings()
            .one()
        )
        timer = (
            (await reader.execute(select(wait).where(wait.c.id == opened.wait_id)))
            .mappings()
            .one()
        )
        node_status = await reader.scalar(
            select(node_instance.c.status).where(node_instance.c.id == case.node_id)
        )
        needs_scheduling = await reader.scalar(
            select(run.c.needs_scheduling).where(run.c.id == case.run_id)
        )
        events = [
            (row.kind, row.payload)
            for row in (
                await reader.execute(
                    select(event.c.kind, event.c.payload)
                    .where(event.c.run_id == case.run_id)
                    .order_by(event.c.id)
                )
            ).all()
        ]

    assert first.status == "invalidated"
    assert first.error_class is ErrorClass.CANDIDATE_MOVED
    assert first.observed_head_sha == moved_sha
    assert second.status == "noop"
    assert second.approval_status == "invalidated"
    assert second.node_status == "failed"
    assert reader_spy.calls == 1
    assert req["status"] == "invalidated"
    assert req["observed_head_sha"] == moved_sha
    assert req["evaluation_error"] == {
        "error_class": "candidate_moved",
        "reason": "candidate_moved",
    }
    assert req["delivery"] == {
        "version": 1,
        "marker": opened.approval_id,
        "desired_state": "closed",
        "revision": 2,
    }
    assert timer["status"] == "cancelled"
    assert timer["reason"] == {
        "error_class": "candidate_moved",
        "code": "candidate_moved",
    }
    parsed = PendingHeadObservation.model_validate(timer["observation"])
    assert parsed.current is None
    assert parsed.last_observed_head_sha == moved_sha
    assert node_status == "failed"
    assert needs_scheduling is True
    assert [kind for kind, _ in events] == [
        "node.waiting",
        "approval.requested",
        "approval.invalidated",
        "node.failed",
    ]
    assert events[2][1]["error_class"] == "candidate_moved"
    assert events[2][1]["observed_head_sha"] == moved_sha
    assert events[3][1]["error_class"] == "candidate_moved"


@pytest.mark.asyncio
async def test_observe_pending_head_missing_ref_invalidates_as_artifact_invalid(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    delete_branch(world)
    case.clock.advance(20)

    outcome = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        world.provider,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    async with database.read_transaction() as reader:
        req = (
            (
                await reader.execute(
                    select(approval_request).where(
                        approval_request.c.id == opened.approval_id
                    )
                )
            )
            .mappings()
            .one()
        )
        timer = (
            (await reader.execute(select(wait).where(wait.c.id == opened.wait_id)))
            .mappings()
            .one()
        )
        node_status = await reader.scalar(
            select(node_instance.c.status).where(node_instance.c.id == case.node_id)
        )

    assert outcome.status == "invalidated"
    assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
    assert outcome.reason == "vcs_ref_missing"
    assert req["status"] == "invalidated"
    assert req["observed_head_sha"] is None
    assert req["evaluation_error"] == {
        "error_class": "artifact_invalid",
        "reason": "vcs_ref_missing",
    }
    assert timer["status"] == "cancelled"
    assert timer["reason"] == {
        "error_class": "artifact_invalid",
        "code": "vcs_ref_missing",
    }
    assert PendingHeadObservation.model_validate(timer["observation"]).current is None
    assert node_status == "failed"


@pytest.mark.asyncio
async def test_observe_pending_head_unreachable_backs_off_without_moving_wake_at(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(
        database, case, make_spec(case, world, repo=GONE_REPO)
    )
    spy = ObservingReader(world.provider, database)

    first = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        spy,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    case.clock.advance(2)
    skipped = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        spy,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    case.clock.advance(3)
    second = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        spy,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    async with database.read_transaction() as reader:
        req = (
            (
                await reader.execute(
                    select(approval_request).where(
                        approval_request.c.id == opened.approval_id
                    )
                )
            )
            .mappings()
            .one()
        )
        timer = (
            (await reader.execute(select(wait).where(wait.c.id == opened.wait_id)))
            .mappings()
            .one()
        )
        node_status = await reader.scalar(
            select(node_instance.c.status).where(node_instance.c.id == case.node_id)
        )

    assert first.status == "retry_backoff"
    assert first.backoff_until == START + timedelta(seconds=5)
    assert skipped.status == "backoff_active"
    assert skipped.backoff_until == START + timedelta(seconds=5)
    assert spy.calls == 2
    assert second.status == "retry_backoff"
    assert second.backoff_until == START + timedelta(seconds=15)
    assert second.backoff_until is not None
    assert second.backoff_until - (START + timedelta(seconds=5)) <= timedelta(
        seconds=MAX_BACKOFF_SECONDS
    )
    assert req["status"] == "pending"
    assert timer["status"] == "open"
    assert timer["wake_at"] == case.wake_at
    parsed = PendingHeadObservation.model_validate(timer["observation"])
    assert parsed.current is not None
    assert parsed.backoff.failures == 2
    assert parsed.backoff.last_error_code == "vcs_remote_unreachable"
    assert node_status == "waiting"


@pytest.mark.asyncio
async def test_observe_pending_head_handles_concurrent_invalidation_cleanly(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    barrier = BarrierReader(world.provider)
    task = asyncio.create_task(
        observe_pending_head(
            database,
            case.scope.namespace_id,
            opened.approval_id,
            barrier,
            world.context(),
            case.clock.now,
            case.identifiers,
        )
    )
    await asyncio.wait_for(barrier.entered.wait(), timeout=10)
    async with database.transaction() as writer:
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == opened.approval_id)
            .values(status="approved")
        )
        await writer.execute(
            update(wait).where(wait.c.id == opened.wait_id).values(status="resolved")
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == case.node_id)
            .values(status="succeeded")
        )
    push_new_commit(world, "moved after approval already finished\n")
    barrier.release.set()

    outcome = await task
    async with database.read_transaction() as reader:
        req_status = await reader.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )
        node_status = await reader.scalar(
            select(node_instance.c.status).where(node_instance.c.id == case.node_id)
        )

    assert outcome.status == "noop"
    assert outcome.approval_status == "approved"
    assert outcome.node_status == "succeeded"
    assert req_status == "approved"
    assert node_status == "succeeded"


@pytest.mark.asyncio
async def test_verify_approved_head_checks_live_git_remote(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    ref = make_ref(world, world.base)
    gone_ref = make_ref(world, world.base, repo=GONE_REPO)

    verified = await verify_approved_head(
        world.provider, ref, world.base, world.context()
    )
    moved_sha = push_new_commit(world, "late push\n")

    assert verified == world.base
    with pytest.raises(ApprovedHeadInvalid) as moved_error:
        await verify_approved_head(world.provider, ref, world.base, world.context())
    assert moved_error.value.error_class is ErrorClass.CANDIDATE_MOVED
    assert moved_error.value.observed_head_sha == moved_sha
    with pytest.raises(KoraProtocolError) as unreachable_error:
        await verify_approved_head(
            world.provider, gone_ref, world.base, world.context()
        )
    assert unreachable_error.value.code == "vcs_remote_unreachable"


@pytest.mark.asyncio
async def test_verify_approved_head_rejects_deleted_branch(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    ref = make_ref(world, world.base)
    delete_branch(world)

    with pytest.raises(ApprovedHeadInvalid) as missing_error:
        await verify_approved_head(world.provider, ref, world.base, world.context())

    assert missing_error.value.error_class is ErrorClass.ARTIFACT_INVALID
    assert missing_error.value.reason == "vcs_ref_missing"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node_status", "run_updates"),
    [
        ("skipped", {}),
        ("pending", {"status": "pending"}),
        ("pending", {"status": "succeeded"}),
        ("pending", {"finished_at": START}),
        ("pending", {"deadline_expired_at": START}),
    ],
)
async def test_open_bound_approval_refuses_skipped_node_and_inactive_run(
    database: Database,
    tmp_path: Path,
    kora_capture: Capture,
    node_status: str,
    run_updates: dict[str, object],
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database, node_status=node_status)
    if run_updates:
        async with database.transaction() as writer:
            await writer.execute(
                update(run).where(run.c.id == case.run_id).values(**run_updates)
            )
    spec = make_spec(case, world)

    with pytest.raises(BoundApprovalConflict):
        await open_case_approval(database, case, spec)

    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_open_bound_approval_rejects_nul_character_in_form(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    spec = make_spec(case, world).model_copy(
        update={"form": JsonObjectField({"question": "bad\u0000form"})}
    )

    with pytest.raises(BoundApprovalInvalid):
        await open_case_approval(database, case, spec)

    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_observe_pending_head_rejects_mutated_target_ref(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    barrier = BarrierReader(world.provider)
    task = asyncio.create_task(
        observe_pending_head(
            database,
            case.scope.namespace_id,
            opened.approval_id,
            barrier,
            world.context(),
            case.clock.now,
            case.identifiers,
        )
    )
    await asyncio.wait_for(barrier.entered.wait(), timeout=10)
    mutated_ref = make_ref(world, world.base, branch="release")
    assert opened.observation.current is not None
    mutated_observation = opened.observation.model_copy(
        update={
            "current": opened.observation.current.model_copy(
                update={"ref": mutated_ref}
            )
        }
    ).model_dump(mode="json")
    async with database.transaction() as writer:
        await writer.execute(
            update(wait)
            .where(wait.c.id == opened.wait_id)
            .values(observation=mutated_observation)
        )
    barrier.release.set()

    with pytest.raises(BoundApprovalConflict, match="target ref changed"):
        await task

    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_observe_pending_head_concurrent_unreachable_skips_double_backoff(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(
        database, case, make_spec(case, world, repo=GONE_REPO)
    )
    barrier = BarrierReader(world.provider)
    task = asyncio.create_task(
        observe_pending_head(
            database,
            case.scope.namespace_id,
            opened.approval_id,
            barrier,
            world.context(),
            case.clock.now,
            case.identifiers,
        )
    )
    await asyncio.wait_for(barrier.entered.wait(), timeout=10)
    first = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        world.provider,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    barrier.release.set()

    second = await task
    async with database.read_transaction() as reader:
        raw_obs = await reader.scalar(
            select(wait.c.observation).where(wait.c.id == opened.wait_id)
        )

    assert first.status == "retry_backoff"
    assert first.backoff_until == START + timedelta(seconds=5)
    assert second.status == "backoff_active"
    assert second.backoff_until == first.backoff_until
    parsed = PendingHeadObservation.model_validate(raw_obs)
    assert parsed.backoff.failures == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sha_length", "maximum"), [(40, MAX_INITIAL_SHA1_BYTES), (64, 64_425)]
)
async def test_open_reserves_room_for_the_verified_head_and_action(
    database: Database,
    tmp_path: Path,
    kora_capture: Capture,
    sha_length: int,
    maximum: int,
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    spec = make_spec(case, world, commit="a" * sha_length)
    too_large = [sized_approval(spec, size) for size in (maximum + 1, 65_530)]
    fits = sized_approval(spec, maximum)

    for oversized in too_large:
        with pytest.raises(BoundApprovalInvalid, match="maximum byte size"):
            await open_case_approval(database, case, oversized)
    async with database.read_transaction() as reader:
        request = await reader.scalar(select(approval_request.c.id))
        timer = await reader.scalar(select(wait.c.id))
        node = await reader.scalar(select(node_instance.c.status))
    opened = await open_case_approval(database, case, fits)

    assert MAX_OBSERVATION_BYTES == 65_536
    assert (request, timer, node) == (None, None, "pending")
    assert len(opened.observation.model_dump_json().encode()) == maximum
    assert opened.observation.last_observed_head_sha is None
    assert opened.observation.last_observed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [20, MAX_BACKOFF_FAILURES - 1])
async def test_observe_pending_head_caps_retry_backoff_delay(
    database: Database, tmp_path: Path, kora_capture: Capture, failures: int
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    spec = sized_approval(
        make_spec(case, world, repo=GONE_REPO), MAX_INITIAL_SHA1_BYTES
    )
    opened = await open_case_approval(database, case, spec)
    seeded = opened.observation.model_copy(
        update={
            "last_observed_at": START,
            "last_observed_head_sha": world.base,
            "backoff": ObservationBackoff(
                failures=failures,
                next_attempt_at=START - timedelta(seconds=1),
                last_error_code="vcs_remote_unreachable",
            ),
        }
    ).model_dump(mode="json")
    async with database.transaction() as writer:
        await writer.execute(
            update(approval_request).values(observed_head_sha=world.base)
        )
        await writer.execute(
            update(wait).where(wait.c.id == opened.wait_id).values(observation=seeded)
        )

    outcome = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        world.provider,
        world.context(),
        case.clock.now,
        case.identifiers,
    )
    async with database.read_transaction() as reader:
        raw_obs = await reader.scalar(
            select(wait.c.observation).where(wait.c.id == opened.wait_id)
        )

    assert outcome.status == "retry_backoff"
    assert outcome.backoff_until == START + timedelta(seconds=MAX_BACKOFF_SECONDS)
    parsed = PendingHeadObservation.model_validate(raw_obs)
    assert parsed.backoff.failures == failures + 1
    assert parsed.last_observed_head_sha == world.base
    assert parsed.current == opened.observation.current
    assert len(parsed.model_dump_json().encode()) <= MAX_OBSERVATION_BYTES


@pytest.mark.asyncio
async def test_observe_pending_head_near_limit_observation_round_trips(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    paths = [f"pkg/sub/file_{index:04d}_abcdefghijkl.py" for index in range(1700)]
    large_ref = VcsRef.model_validate(
        {
            "repo": REPO,
            "branch": BRANCH,
            "commit": world.base,
            "base_commit": world.base,
            "changed_paths": paths,
            "diff_stat": "1800 files changed",
            "pushed_by": world.provider.remotes[REPO].principal.model_dump(),
        }
    )
    spec = BoundApprovalSpec(
        node_id=case.node_id,
        node_path=case.node_path,
        context_artifact_version_id=case.artifact_id,
        bound_commit_sha=world.base,
        gate_digests={"checks": GATE_DIGEST_A},
        target_ref=large_ref,
        form=JsonObjectField({"version": 2, "question": "Approve large patch?"}),
        wake_at=case.wake_at,
    )
    opened = await open_case_approval(
        database, case, sized_approval(spec, MAX_INITIAL_SHA1_BYTES)
    )
    raw_size = len(opened.observation.model_dump_json().encode("utf-8"))

    outcome = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        world.provider,
        world.context(),
        case.clock.now,
        case.identifiers,
    )

    assert raw_size == MAX_INITIAL_SHA1_BYTES
    assert outcome.status == "unchanged"
    assert outcome.observed_head_sha == world.base


@pytest.mark.asyncio
async def test_observe_pending_head_reports_contended_when_lock_not_acquired(
    database: Database,
    tmp_path: Path,
    kora_capture: Capture,
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    held = asyncio.Event()
    release = asyncio.Event()

    async def hold_run_lock() -> None:
        async with database.transaction() as holder:
            locks = TransitionLocks(holder)
            await locks.acquire_run(case.run_id)
            held.set()
            await release.wait()

    if database.dialect is Dialect.POSTGRESQL:
        holder_task = asyncio.create_task(hold_run_lock())
        await asyncio.wait_for(held.wait(), timeout=10)
        try:
            outcome = await observe_pending_head(
                database,
                case.scope.namespace_id,
                opened.approval_id,
                world.provider,
                world.context(),
                case.clock.now,
                case.identifiers,
                wait_for_lock=False,
            )
        finally:
            release.set()
            await asyncio.wait_for(holder_task, timeout=10)
    else:
        outcome = await observe_pending_head(
            database,
            case.scope.namespace_id,
            opened.approval_id,
            world.provider,
            world.context(),
            case.clock.now,
            case.identifiers,
            wait_for_lock=False,
        )

    assert outcome.status == (
        "contended" if database.dialect is Dialect.POSTGRESQL else "unchanged"
    )
    assert outcome.approval_status == "pending"
    assert outcome.node_status == "waiting"


@pytest.mark.asyncio
async def test_observe_pending_head_accepts_externally_cleared_current_target(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    cleared = opened.observation.model_copy(update={"current": None}).model_dump(
        mode="json"
    )
    async with database.transaction() as writer:
        await writer.execute(
            update(wait).where(wait.c.id == opened.wait_id).values(observation=cleared)
        )

    outcome = await observe_pending_head(
        database,
        case.scope.namespace_id,
        opened.approval_id,
        world.provider,
        world.context(),
        case.clock.now,
        case.identifiers,
    )

    assert outcome.status == "noop"
    assert outcome.approval_status == "pending"


def _reviewer_principal(namespace_id: str, identifier: str) -> Principal:
    return Principal(
        kind="user",
        owner="reviewer",
        token_id=identifier,
        namespaces=(NamespaceGrant(namespace_id=namespace_id, transcripts=True),),
        approve=True,
        platform=False,
        runtime=None,
    )


@pytest.mark.asyncio
async def test_resolve_bound_approval_stale_revision_does_not_invalidate_moved_head(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    moved_sha = push_new_commit(world, "moved before stale reply")
    principal = _reviewer_principal(case.scope.namespace_id, case.identifiers.new())
    stale_answer = BoundInboxAnswer(revision="0" * 64, decision="approve")

    async with database.transaction() as writer:
        locks = TransitionLocks(writer)
        await locks.acquire_run(case.run_id)
        context = ExpiryContext(
            writer,
            locks,
            case.scope,
            case.run_id,
            case.clock.now,
            case.identifiers,
            READ_LIMITS,
            1_000_000,
        )
        result = await resolve_bound_approval(
            context,
            opened.approval_id,
            reply=(principal, stale_answer, lambda: True),
            observed_head_sha=moved_sha,
            expected_target_ref=make_ref(world, world.base),
        )
    async with database.read_transaction() as reader:
        status = await reader.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )

    assert result.status == "stale"
    assert result.approval_status == "pending"
    assert status == "pending"


@pytest.mark.asyncio
async def test_resolve_bound_approval_revoked_authority_does_not_invalidate_moved_head(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    moved_sha = push_new_commit(world, "moved before revoked reply")
    principal = _reviewer_principal(case.scope.namespace_id, case.identifiers.new())
    async with database.read_transaction() as reader:
        record = await read_bound_approval(
            reader, case.scope.namespace_id, opened.approval_id
        )
    assert record is not None
    answer = BoundInboxAnswer(revision=record.revision, decision="approve")

    async with database.transaction() as writer:
        locks = TransitionLocks(writer)
        await locks.acquire_run(case.run_id)
        context = ExpiryContext(
            writer,
            locks,
            case.scope,
            case.run_id,
            case.clock.now,
            case.identifiers,
            READ_LIMITS,
            1_000_000,
        )
        result = await resolve_bound_approval(
            context,
            opened.approval_id,
            reply=(principal, answer, lambda: False),
            observed_head_sha=moved_sha,
            expected_target_ref=make_ref(world, world.base),
        )
    async with database.read_transaction() as reader:
        status = await reader.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )

    assert result.status == "stale"
    assert result.approval_status == "pending"
    assert status == "pending"


@pytest.mark.asyncio
async def test_resolve_bound_approval_rejects_drifted_expected_target_ref(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    principal = _reviewer_principal(case.scope.namespace_id, case.identifiers.new())
    async with database.read_transaction() as reader:
        record = await read_bound_approval(
            reader, case.scope.namespace_id, opened.approval_id
        )
    assert record is not None
    answer = BoundInboxAnswer(revision=record.revision, decision="approve")
    drifted_ref = make_ref(world, world.base, branch="other")

    async with database.transaction() as writer:
        locks = TransitionLocks(writer)
        await locks.acquire_run(case.run_id)
        context = ExpiryContext(
            writer,
            locks,
            case.scope,
            case.run_id,
            case.clock.now,
            case.identifiers,
            READ_LIMITS,
            1_000_000,
        )
        with pytest.raises(BoundApprovalConflict, match="target ref changed"):
            await resolve_bound_approval(
                context,
                opened.approval_id,
                reply=(principal, answer, lambda: True),
                observed_head_sha=world.base,
                expected_target_ref=drifted_ref,
            )

    async with database.read_transaction() as reader:
        status = await reader.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )
    assert status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_error",
    [
        {"error_class": "not_a_real_class", "reason": "candidate_moved"},
        {"error_class": "candidate_moved"},
        {"error_class": "candidate_moved", "reason": "x" * MAX_EVALUATION_ERROR_BYTES},
    ],
    ids=["invalid-class", "missing-reason", "oversized"],
)
async def test_read_bound_approval_fails_closed_on_corrupt_or_oversized_error(
    database: Database,
    tmp_path: Path,
    kora_capture: Capture,
    bad_error: dict[str, object],
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    async with database.transaction() as writer:
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == opened.approval_id)
            .values(evaluation_error=bad_error)
        )

    async with database.read_transaction() as reader:
        with pytest.raises(BoundApprovalInvalid, match="evaluation_error"):
            await read_bound_approval(
                reader, case.scope.namespace_id, opened.approval_id
            )

    assert opened.approval_id != ""


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["node", "gates"])
@pytest.mark.parametrize("during_read", [False, True])
async def test_pending_head_cannot_use_another_review(
    database: Database,
    tmp_path: Path,
    kora_capture: Capture,
    change: str,
    during_read: bool,
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    changed_digests = {"tests": GATE_DIGEST_A}

    async def change_review() -> None:
        async with database.transaction() as writer:
            timer = update(wait).where(wait.c.id == opened.wait_id)
            if change == "node":
                seed = Seeder(writer, case.clock, case.identifiers)
                other = await seed.node(case.run_id, "other", status="waiting")
                await writer.execute(timer.values(node_instance_id=other))
                return
            await writer.execute(
                update(approval_request)
                .where(approval_request.c.id == opened.approval_id)
                .values(bound_digests=changed_digests)
            )
            if during_read:
                changed = opened.observation.model_dump(mode="json")
                changed["gate_digests"] = changed_digests
                changed["current"]["gate_digests"] = changed_digests
                await writer.execute(timer.values(observation=changed))

    class Reader(ObservingReader):
        async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
            if during_read:
                await change_review()
            return await super().head_sha(ref, ctx)

    spy = Reader(world.provider, database)
    if not during_read:
        await change_review()

    with pytest.raises(BoundApprovalConflict):
        await observe_pending_head(
            database,
            case.scope.namespace_id,
            opened.approval_id,
            spy,
            world.context(),
            case.clock.now,
            case.identifiers,
        )
    async with database.read_transaction() as reader:
        if change == "node":
            record = await read_bound_approval(
                reader, case.scope.namespace_id, opened.approval_id
            )
            assert record is None
        observed = await reader.scalar(
            select(approval_request.c.observed_head_sha).where(
                approval_request.c.id == opened.approval_id
            )
        )

    assert observed is None
    assert spy.calls == (1 if during_read else 0)
    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_legacy_cost_does_not_invent_a_review_estimate(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    async with database.transaction() as writer:
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == opened.approval_id)
            .values(
                run_cost_version=None,
                run_cost={"version": 1, "arbitrary": "historical"},
            )
        )

    async with database.read_transaction() as reader:
        record = await read_bound_approval(
            reader, case.scope.namespace_id, opened.approval_id
        )

    assert record is not None
    assert record.cost is None
    assert record.item.cost_digest is None


@pytest.mark.asyncio
async def test_oversized_legacy_cost_cannot_be_reviewed_or_approved(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(database, case, make_spec(case, world))
    namespace = case.scope.namespace_id
    async with database.transaction() as writer:
        record = await read_bound_approval(writer, namespace, opened.approval_id)
        assert record is not None
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == opened.approval_id)
            .values(run_cost_version=None, run_cost={"old": "x" * RunCost.byte_limit})
        )

    async with database.read_transaction() as reader:
        with pytest.raises(BoundApprovalInvalid, match="cost snapshot"):
            await read_bound_approval(reader, namespace, opened.approval_id)
    with pytest.raises(BoundApprovalInvalid, match="cost snapshot"):
        await snapshot_bound_approval(
            database, namespace, opened.approval_id, record.revision, case.clock.now
        )

    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["bound_digests", "observation"])
async def test_oversized_review_evidence_is_not_treated_as_absent(
    database: Database, tmp_path: Path, kora_capture: Capture, change: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    opened = await open_case_approval(
        database, case, make_spec(case, world, gate_digests={})
    )
    oversized = {"checks": "x" * (MAX_OBSERVATION_BYTES * 8)}
    async with database.transaction() as writer:
        if change == "bound_digests":
            await writer.execute(
                update(approval_request)
                .where(approval_request.c.id == opened.approval_id)
                .values(bound_digests=oversized)
            )
        else:
            await writer.execute(
                update(wait)
                .where(wait.c.id == opened.wait_id)
                .values(observation=oversized)
            )
    spy = ObservingReader(world.provider, database)

    async with database.read_transaction() as reader:
        with pytest.raises(BoundApprovalInvalid, match=change):
            await read_bound_approval(
                reader, case.scope.namespace_id, opened.approval_id
            )
    with pytest.raises(BoundApprovalInvalid, match=change):
        await observe_pending_head(
            database,
            case.scope.namespace_id,
            opened.approval_id,
            spy,
            world.context(),
            case.clock.now,
            case.identifiers,
        )

    assert spy.calls == 0
    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_redaction_does_not_make_invalid_repair_evidence_approvable(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    spec = make_spec(case, world)
    opened = await open_case_approval(database, case, spec)
    namespace = case.scope.namespace_id
    async with database.transaction() as writer:
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == opened.approval_id)
            .values(form={"kind": "local_repair", "question": "Approve?"})
        )

    async with database.read_transaction() as reader:
        record = await read_bound_approval(reader, namespace, opened.approval_id)
    assert record is not None
    with pytest.raises(BoundApprovalConflict, match="repair evidence"):
        await snapshot_bound_approval(
            database, namespace, opened.approval_id, record.revision, case.clock.now
        )

    assert not record.evidence_valid
    assert record.item.form == {"kind": "unavailable"}
    assert record.item.target_ref == spec.target_ref
    assert record.item.bound_commit_sha == spec.bound_commit_sha
    assert database.units_in_flight() == 0
    assert database.writer_is_free()

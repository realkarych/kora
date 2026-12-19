import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from kora.conformance.capture import Capture
from kora.conformance.common import kora_capture
from kora.conformance.vcs import (
    Kept,
    authorization,
    grant,
    pinned,
    publish_request,
    run,
)
from kora.executor.authorization import PinnedPublication
from kora.executor.entry import (
    Executor,
    PreparedResult,
    PreparedRevision,
    PublishOutcome,
    PublishPermit,
    RemoteState,
    RevisionSink,
)
from kora.executor.failures import ExecutorError, Phase
from kora.executor.launcher import (
    Ending,
    LaunchSpec,
    ProcessLauncher,
    StepLauncher,
    StepOutcome,
)
from kora.executor.steps import Areas
from kora.ir import VcsRef
from kora.ir.node import ErrorClass
from kora.plugins.runtime.local.publication import (
    COMPONENT,
    LocalPublication,
    PublicationRefused,
    PublicationServices,
    PublicationState,
)
from kora.plugins.vcs.git import GitVcs
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import GrantBinding
from kora.protocols.runtime import PublicationAuthorization
from kora.protocols.secret_value import SecretValue
from kora.protocols.vcs import PublicationInput, PublishPlan, WorkspaceRef
from tests.plugins.vcs.git_support import (
    PUBLISH_BRANCH,
    HeldHook,
    World,
    git,
    make_world,
    write,
)

__all__ = ["kora_capture"]


def services_for(provider: GitVcs) -> PublicationServices:
    return PublicationServices(
        tools=provider.tools,
        destinations=provider,
        sources=provider,
        heads=provider,
    )


def runner_for(
    world: World, launcher: ProcessLauncher | None = None
) -> LocalPublication:
    return LocalPublication(
        services_for(world.provider),
        launcher or ProcessLauncher(),
        world.clock,
        world.capture.diagnostics.logger(COMPONENT),
    )


def publication_children(areas: Areas) -> list[str]:
    assert areas.publication is not None
    return sorted(path.name for path in areas.publication.iterdir())


def make_plan(world: World, checkout_root: str) -> PublishPlan:
    request = publish_request(world.remote_fixture(), world.checkout())
    return run(
        world.provider.publish_plan(
            replace(request, root=checkout_root),
            world.context(),
        )
    )


def publication_events(capture: Capture) -> list[dict[str, object]]:
    return [
        record
        for record in capture.finish()
        if record.get("event") == "runtime.local.publication"
    ]


class GatedLauncher(ProcessLauncher):
    def __init__(self, match_arg: str) -> None:
        super().__init__()
        self._match_arg = match_arg
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, spec: LaunchSpec) -> StepOutcome:
        if any(self._match_arg in arg for arg in spec.argv):
            self.entered.set()
            await self.release.wait()
        return await super().run(spec)


class FailingPushLauncher(ProcessLauncher):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    async def run(self, spec: LaunchSpec) -> StepOutcome:
        if "push" in spec.argv:
            raise self._error
        return await super().run(spec)


class ResponseLossLauncher(ProcessLauncher):
    def __init__(self, *, execute_push: bool) -> None:
        super().__init__()
        self._execute_push = execute_push
        self.intercepted = False

    async def run(self, spec: LaunchSpec) -> StepOutcome:
        if "push" in spec.argv and not self.intercepted:
            self.intercepted = True
            if self._execute_push:
                await super().run(spec)
            return StepOutcome(
                ending=Ending.TIMED_OUT,
                exit_code=None,
                stdout=b"",
                stdout_overflow=False,
                stderr=b"",
                stderr_dropped=0,
                peak_rss_bytes=0,
            )
        return await super().run(spec)


class MissingRefExecutor(Executor):
    def __init__(
        self,
        services: PublicationServices,
        launcher: StepLauncher,
        outcome: PublishOutcome,
    ) -> None:
        super().__init__(
            services.tools,
            launcher,
            services.destinations,
            services.sources,
            services.heads,
            services.settings,
        )
        self._outcome = outcome

    async def publish(
        self,
        prepared: PreparedResult,
        plan: PublishPlan,
        authorization: PublicationAuthorization,
        grant: GrantBinding,
        permit: PublishPermit | None,
        ctx: ProtocolContext,
        recorded: PublishOutcome | None = None,
    ) -> PublishOutcome:
        return self._outcome


@dataclass(frozen=True)
class MissingRefServices(PublicationServices):
    outcome: PublishOutcome | None = None

    def executor(self, launcher: StepLauncher) -> Executor:
        assert self.outcome is not None
        return MissingRefExecutor(self, launcher, self.outcome)


class OutsideRevisionExecutor(Executor):
    def __init__(
        self,
        services: PublicationServices,
        launcher: StepLauncher,
        outside_location: Path,
    ) -> None:
        super().__init__(
            services.tools,
            launcher,
            services.destinations,
            services.sources,
            services.heads,
            services.settings,
        )
        self._outside_location = outside_location

    async def prepare_and_inspect(
        self,
        plan: PublishPlan,
        sealed: PublicationInput,
        workspace: WorkspaceRef,
        pinned: PinnedPublication,
        areas: Areas,
        secrets: Sequence[SecretValue],
        protected_paths: tuple[str, ...],
        sink: RevisionSink,
        ctx: ProtocolContext,
        persisted: PreparedRevision | None = None,
    ) -> PreparedResult:
        fake_revision = PreparedRevision(
            commit="0" * 40,
            commit_bytes=b"commit",
            base_commit="0" * 40,
            location=str(self._outside_location),
            plan_digest="sha256:" + "0" * 64,
            input_digest=sealed.digest,
            prepared_digest="sha256:" + "1" * 64,
        )
        await sink.keep(fake_revision)
        raise RuntimeError("injected")


@dataclass(frozen=True)
class OutsideRevisionServices(PublicationServices):
    outside_location: Path | None = None

    def executor(self, launcher: StepLauncher) -> Executor:
        assert self.outside_location is not None
        return OutsideRevisionExecutor(self, launcher, self.outside_location)


class UnreachableHeadProvider(GitVcs):
    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        raise KoraProtocolError("vcs_remote_unreachable", "unreachable", True, {})


def test_local_publication_happy_path_publishes_verified_vcs_ref(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(
        world.candidate(checkout),
        {"a.txt": "updated\n", "nested/new.txt": "hello\n"},
    )
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    sink = Kept()
    ctx = world.context()

    async def execute() -> tuple[PublishOutcome, str, bool]:
        prepared = await publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            sink,
            ctx,
        )
        outcome = await publication.publish(
            prepared,
            plan,
            authorization(prepared),
            grant(),
            PublishPermit(prepared.publication.operation_id),
            ctx,
        )
        assert outcome.ref is not None
        remote_sha = await world.provider.head_sha(outcome.ref, ctx)
        cleaned = await publication.cleanup()
        return outcome, remote_sha, cleaned

    outcome, remote_sha, cleaned = run(execute())
    events = publication_events(kora_capture)

    assert outcome.state == "pushed"
    assert outcome.ref is not None
    assert outcome.ref.commit == remote_sha
    assert outcome.ref.commit == world.remote_head()
    assert outcome.ref.base_commit == world.base
    assert outcome.ref.branch == PUBLISH_BRANCH
    assert set(outcome.ref.changed_paths) == {"a.txt", "nested/new.txt"}
    assert outcome.ref.pushed_by.identity() == (
        world.binding().binding.principal.identity()
    )
    assert publication.state is PublicationState.PUBLISHED
    assert cleaned is True
    assert len(sink.revisions) == 1
    assert publication_children(checkout.areas) == []
    assert publication.outcome == outcome
    assert [(event["phase"], event["outcome"]) for event in events] == [
        ("inspect", "prepared"),
        ("publish", "pushed"),
    ]
    assert all(
        set(event).issuperset({"phase", "outcome", "waited_ms"}) for event in events
    )
    assert all(str(world.remote) not in str(event) for event in events)
    assert all(type(event["waited_ms"]) is int for event in events)


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("missing_authorization", "publish_unauthorized"),
        ("missing_grant", "publish_unauthorized"),
        ("missing_permit", "publish_unauthorized"),
        ("wrong_permit", "publish_permit_mismatch"),
    ],
)
def test_local_publication_refuses_missing_authorization_grant_or_permit(
    tmp_path: Path, kora_capture: Capture, case: str, expected_code: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "updated\n"})
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )
    auth = None if case == "missing_authorization" else authorization(prepared)
    binding = None if case == "missing_grant" else grant()
    permit = (
        None
        if case == "missing_permit"
        else PublishPermit(
            "op-wrong" if case == "wrong_permit" else prepared.publication.operation_id
        )
    )

    with pytest.raises(PublicationRefused) as raised:
        run(publication.publish(prepared, plan, auth, binding, permit, ctx))

    assert raised.value.code == expected_code
    assert world.remote_head() is None
    assert publication.state is PublicationState.PREPARED
    assert run(publication.cleanup()) is True
    assert publication_children(checkout.areas) == []


@pytest.mark.parametrize("field", ["prepared_digest", "destination_digest"])
def test_local_publication_refuses_mismatched_digests(
    tmp_path: Path, kora_capture: Capture, field: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "updated\n"})
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )
    forged = authorization(prepared).model_copy(update={field: "sha256:" + "0" * 64})

    with pytest.raises(ExecutorError) as raised:
        run(
            publication.publish(
                prepared,
                plan,
                forged,
                grant(),
                PublishPermit(prepared.publication.operation_id),
                ctx,
            )
        )

    assert raised.value.code == "publication_authorization_mismatch"
    assert raised.value.phase is Phase.PUBLISH
    assert world.remote_head() is None
    assert publication.state is PublicationState.PREPARED
    assert run(publication.cleanup()) is True
    assert publication_children(checkout.areas) == []


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("missing_area", "area_missing"),
        ("repo_mismatch", "workload_conflict"),
        ("attempt_mismatch", "workload_conflict"),
        ("base_differs", "workspace_base_differs"),
    ],
)
def test_local_publication_refuses_invalid_prepare_inputs(
    tmp_path: Path, kora_capture: Capture, case: str, expected_code: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "updated\n"})
    plan = make_plan(world, checkout.request.root)
    workspace = checkout.workspace()
    pin = pinned(world.binding())
    areas = checkout.areas
    if case == "missing_area":
        areas = Areas(areas.candidate, areas.control, None)
    elif case == "repo_mismatch":
        workspace = workspace.model_copy(update={"repo": "other"})
    elif case == "attempt_mismatch":
        pin = pin.model_copy(update={"attempt_id": "other-attempt"})
    else:
        workspace = workspace.model_copy(update={"base_commit": "0" * 40})
    publication = runner_for(world)

    with pytest.raises(PublicationRefused) as raised:
        run(publication.prepare(plan, workspace, pin, areas, Kept(), world.context()))

    assert raised.value.code == expected_code
    assert publication.state is PublicationState.IDLE
    assert world.remote_head() is None


def test_local_publication_refuses_second_prepare_and_mismatched_result(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    first_checkout = world.checkout()
    second_checkout = world.checkout()
    write(world.candidate(first_checkout), {"a.txt": "first\n"})
    write(world.candidate(second_checkout), {"a.txt": "second\n"})
    first_plan = make_plan(world, first_checkout.request.root)
    second_plan = make_plan(world, second_checkout.request.root)
    first = runner_for(world)
    second = runner_for(world)
    ctx = world.context()
    run(
        first.prepare(
            first_plan,
            first_checkout.workspace(),
            pinned(world.binding()),
            first_checkout.areas,
            Kept(),
            ctx,
        )
    )
    other = run(
        second.prepare(
            second_plan,
            second_checkout.workspace(),
            pinned(world.binding()),
            second_checkout.areas,
            Kept(),
            ctx,
        )
    )

    with pytest.raises(PublicationRefused) as repeat_raised:
        run(
            first.prepare(
                first_plan,
                first_checkout.workspace(),
                pinned(world.binding()),
                first_checkout.areas,
                Kept(),
                ctx,
            )
        )
    with pytest.raises(PublicationRefused) as mismatch_raised:
        run(
            first.publish(
                other,
                second_plan,
                authorization(other),
                grant(),
                PublishPermit(other.publication.operation_id),
                ctx,
            )
        )

    assert repeat_raised.value.code == "publication_busy"
    assert mismatch_raised.value.code == "workload_conflict"
    assert run(first.cleanup()) is True
    assert run(second.cleanup()) is True
    assert publication_children(first_checkout.areas) == []
    assert publication_children(second_checkout.areas) == []


def test_local_publication_refuses_publish_outside_prepared_state(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    ctx = world.context()
    fresh = runner_for(world)

    pub_checkout = world.checkout()
    write(world.candidate(pub_checkout), {"a.txt": "published-state\n"})
    pub_plan = make_plan(world, pub_checkout.request.root)
    published_runner = runner_for(world)
    pub_prepared = run(
        published_runner.prepare(
            pub_plan,
            pub_checkout.workspace(),
            pinned(world.binding()),
            pub_checkout.areas,
            Kept(),
            ctx,
        )
    )
    run(
        published_runner.publish(
            pub_prepared,
            pub_plan,
            authorization(pub_prepared),
            grant(),
            PublishPermit(pub_prepared.publication.operation_id),
            ctx,
        )
    )

    conflict_checkout = world.checkout()
    write(world.candidate(conflict_checkout), {"a.txt": "conflict-state\n"})
    conflict_plan = make_plan(world, conflict_checkout.request.root)
    conflict_runner = runner_for(world)
    conflict_prepared = run(
        conflict_runner.prepare(
            conflict_plan,
            conflict_checkout.workspace(),
            pinned(world.binding()),
            conflict_checkout.areas,
            Kept(),
            ctx,
        )
    )
    run(
        conflict_runner.publish(
            conflict_prepared,
            conflict_plan,
            authorization(conflict_prepared),
            grant(),
            PublishPermit(conflict_prepared.publication.operation_id),
            ctx,
        )
    )

    unknown_checkout = world.checkout()
    write(world.candidate(unknown_checkout), {"a.txt": "unknown-state\n"})
    unknown_plan = make_plan(world, unknown_checkout.request.root)
    unknown_runner = runner_for(world, ResponseLossLauncher(execute_push=False))
    unknown_prepared = run(
        unknown_runner.prepare(
            unknown_plan,
            unknown_checkout.workspace(),
            pinned(world.binding()),
            unknown_checkout.areas,
            Kept(),
            ctx,
        )
    )
    run(
        unknown_runner.publish(
            unknown_prepared,
            unknown_plan,
            authorization(unknown_prepared),
            grant(),
            PublishPermit(unknown_prepared.publication.operation_id),
            ctx,
        )
    )

    reconciled_checkout = world.checkout()
    write(world.candidate(reconciled_checkout), {"a.txt": "reconciled-state\n"})
    reconciled_plan = make_plan(world, reconciled_checkout.request.root)
    reconciled_runner = runner_for(world, ResponseLossLauncher(execute_push=False))
    reconciled_prepared = run(
        reconciled_runner.prepare(
            reconciled_plan,
            reconciled_checkout.workspace(),
            pinned(world.binding()),
            reconciled_checkout.areas,
            Kept(),
            ctx,
        )
    )
    run(
        reconciled_runner.publish(
            reconciled_prepared,
            reconciled_plan,
            authorization(reconciled_prepared),
            grant(),
            PublishPermit(reconciled_prepared.publication.operation_id),
            ctx,
        )
    )
    run(reconciled_runner.reconcile(reconciled_prepared, ctx))

    codes: dict[str, str] = {}
    for name, instance, item, item_plan in (
        ("idle", fresh, pub_prepared, pub_plan),
        ("published", published_runner, pub_prepared, pub_plan),
        ("conflict", conflict_runner, conflict_prepared, conflict_plan),
        ("unknown", unknown_runner, unknown_prepared, unknown_plan),
        ("reconciled", reconciled_runner, reconciled_prepared, reconciled_plan),
    ):
        with pytest.raises(PublicationRefused) as raised:
            run(
                instance.publish(
                    item,
                    item_plan,
                    authorization(item),
                    grant(),
                    PublishPermit(item.publication.operation_id),
                    ctx,
                )
            )
        codes[name] = raised.value.code

    assert fresh.state is PublicationState.IDLE
    assert published_runner.state is PublicationState.PUBLISHED
    assert conflict_runner.state is PublicationState.CONFLICT
    assert unknown_runner.state is PublicationState.UNKNOWN
    assert reconciled_runner.state is PublicationState.RECONCILED
    assert codes == {
        "idle": "publication_not_prepared",
        "published": "publication_not_prepared",
        "conflict": "publication_not_prepared",
        "unknown": "publication_not_prepared",
        "reconciled": "publication_not_prepared",
    }
    assert run(published_runner.cleanup()) is True
    assert run(conflict_runner.cleanup()) is True
    assert run(unknown_runner.cleanup(discard_unknown=True)) is True
    assert run(reconciled_runner.cleanup()) is True


def test_local_publication_unexpected_publish_error_moves_to_unknown(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "boom\n"})
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world, FailingPushLauncher(RuntimeError("boom")))
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )

    with pytest.raises(RuntimeError, match="boom"):
        run(
            publication.publish(
                prepared,
                plan,
                authorization(prepared),
                grant(),
                PublishPermit(prepared.publication.operation_id),
                ctx,
            )
        )

    assert publication.state is PublicationState.UNKNOWN
    assert publication.retained_for_reconciliation is True
    assert run(publication.cleanup()) is False
    assert run(publication.cleanup(discard_unknown=True)) is True


def test_local_publication_refuses_cleanup_and_reconcile_while_active(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    ctx = world.context()
    prepare_gate = GatedLauncher("decoder.py")
    preparing = runner_for(world, prepare_gate)
    prep_checkout = world.checkout()
    write(world.candidate(prep_checkout), {"a.txt": "active\n"})
    prep_plan = make_plan(world, prep_checkout.request.root)
    publish_gate = GatedLauncher("push")
    publishing = runner_for(world, publish_gate)
    pub_checkout = world.checkout()
    write(world.candidate(pub_checkout), {"a.txt": "active-pub\n"})
    pub_plan = make_plan(world, pub_checkout.request.root)
    pub_prepared = run(
        publishing.prepare(
            pub_plan,
            pub_checkout.workspace(),
            pinned(world.binding()),
            pub_checkout.areas,
            Kept(),
            ctx,
        )
    )

    async def exercise() -> tuple[str, str, str, str]:
        prep_task = asyncio.create_task(
            preparing.prepare(
                prep_plan,
                prep_checkout.workspace(),
                pinned(world.binding()),
                prep_checkout.areas,
                Kept(),
                ctx,
            )
        )
        await asyncio.wait_for(prepare_gate.entered.wait(), 30.0)
        with pytest.raises(PublicationRefused) as prep_cleanup_err:
            await preparing.cleanup()
        with pytest.raises(PublicationRefused) as prep_reconcile_err:
            await preparing.reconcile(pub_prepared, ctx)
        prepare_gate.release.set()
        await prep_task

        pub_task = asyncio.create_task(
            publishing.publish(
                pub_prepared,
                pub_plan,
                authorization(pub_prepared),
                grant(),
                PublishPermit(pub_prepared.publication.operation_id),
                ctx,
            )
        )
        await asyncio.wait_for(publish_gate.entered.wait(), 30.0)
        with pytest.raises(PublicationRefused) as pub_cleanup_err:
            await publishing.cleanup()
        with pytest.raises(PublicationRefused) as pub_reconcile_err:
            await publishing.reconcile(pub_prepared, ctx)
        publish_gate.release.set()
        await pub_task
        await preparing.cleanup()
        await publishing.cleanup()
        return (
            prep_cleanup_err.value.code,
            prep_reconcile_err.value.code,
            pub_cleanup_err.value.code,
            pub_reconcile_err.value.code,
        )

    results = run(exercise())

    assert results == (
        "publication_busy",
        "publication_busy",
        "publication_busy",
        "publication_busy",
    )


@pytest.mark.parametrize("state", ["pushed", "equal"])
def test_local_publication_refuses_settled_outcome_without_ref(
    tmp_path: Path, kora_capture: Capture, state: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "missing-ref\n"})
    plan = make_plan(world, checkout.request.root)
    ctx = world.context()
    base_services = services_for(world.provider)
    prepared_runner = runner_for(world)
    prepared = run(
        prepared_runner.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )
    missing = PublishOutcome(
        state="pushed" if state == "pushed" else "equal",
        operation_id=prepared.publication.operation_id,
        ref=None,
        principal=world.binding().binding.principal,
    )
    services = MissingRefServices(
        tools=base_services.tools,
        destinations=base_services.destinations,
        sources=base_services.sources,
        heads=base_services.heads,
        settings=base_services.settings,
        outcome=missing,
    )
    publication = LocalPublication(
        services,
        ProcessLauncher(),
        world.clock,
        world.capture.diagnostics.logger(COMPONENT),
    )
    second_checkout = world.checkout()
    write(world.candidate(second_checkout), {"a.txt": "missing-ref-2\n"})
    second_plan = make_plan(world, second_checkout.request.root)
    reprepared = run(
        publication.prepare(
            second_plan,
            second_checkout.workspace(),
            pinned(world.binding()),
            second_checkout.areas,
            Kept(),
            ctx,
        )
    )

    with pytest.raises(PublicationRefused) as raised:
        run(
            publication.publish(
                reprepared,
                second_plan,
                authorization(reprepared),
                grant(),
                PublishPermit(reprepared.publication.operation_id),
                ctx,
            )
        )

    assert raised.value.code == "publication_ref_missing"
    assert publication.state is PublicationState.UNKNOWN
    assert run(prepared_runner.cleanup()) is True
    assert run(publication.cleanup(discard_unknown=True)) is True


def test_local_publication_preserves_external_persisted_revision(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    ctx = world.context()
    owner_checkout = world.checkout()
    write(world.candidate(owner_checkout), {"a.txt": "external\n"})
    owner_plan = make_plan(world, owner_checkout.request.root)
    owner_sink = Kept()
    owner = runner_for(world)
    run(
        owner.prepare(
            owner_plan,
            owner_checkout.workspace(),
            pinned(world.binding()),
            owner_checkout.areas,
            owner_sink,
            ctx,
        )
    )
    persisted = owner_sink.revisions[0]
    persisted_dir = Path(persisted.location)
    fail_checkout = world.checkout()
    write(world.candidate(fail_checkout), {"a.txt": "retry-fail\n"})
    fail_plan = make_plan(world, fail_checkout.request.root)
    failing = runner_for(world)
    cancel_checkout = world.checkout()
    write(world.candidate(cancel_checkout), {"a.txt": "retry-cancel\n"})
    cancel_plan = make_plan(world, cancel_checkout.request.root)
    cancel_gate = GatedLauncher("export.py")
    cancelling = runner_for(world, cancel_gate)

    with pytest.raises(ExecutorError) as failed_err:
        run(
            failing.prepare(
                fail_plan,
                fail_checkout.workspace(),
                pinned(world.binding()),
                fail_checkout.areas,
                Kept(),
                ctx,
                persisted=persisted,
            )
        )

    async def cancel_with_persisted() -> None:
        task = asyncio.create_task(
            cancelling.prepare(
                cancel_plan,
                cancel_checkout.workspace(),
                pinned(world.binding()),
                cancel_checkout.areas,
                Kept(),
                ctx,
                persisted=persisted,
            )
        )
        await asyncio.wait_for(cancel_gate.entered.wait(), 30.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(cancel_with_persisted())

    assert failed_err.value.code == "workload_conflict"
    assert failing.state is PublicationState.FAILED
    assert cancelling.state is PublicationState.CANCELLED
    assert persisted_dir.is_dir()
    assert publication_children(fail_checkout.areas) == []
    assert publication_children(cancel_checkout.areas) == []
    assert run(owner.cleanup()) is True


def test_local_publication_handles_branch_conflict_and_cleans_up(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "candidate\n"})
    git(
        world.home,
        "push",
        "-q",
        str(world.remote),
        f"{world.base}:refs/heads/{PUBLISH_BRANCH}",
        cwd=world.seed,
    )
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )

    outcome = run(
        publication.publish(
            prepared,
            plan,
            authorization(prepared),
            grant(),
            PublishPermit(prepared.publication.operation_id),
            ctx,
        )
    )
    cleaned = run(publication.cleanup())
    cleaned_again = run(publication.cleanup())

    assert outcome.state == "conflict"
    assert outcome.ref is None
    assert publication.state is PublicationState.CONFLICT
    assert world.remote_head() == world.base
    assert cleaned is True
    assert cleaned_again is True
    assert publication_children(checkout.areas) == []


def test_local_publication_handles_destination_change_and_cleans_up(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "candidate\n"})
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )
    world.replace_remote_root()

    with pytest.raises(ExecutorError) as raised:
        run(
            publication.publish(
                prepared,
                plan,
                authorization(prepared),
                grant(),
                PublishPermit(prepared.publication.operation_id),
                ctx,
            )
        )
    cleaned = run(publication.cleanup())

    assert raised.value.code == "destination_changed"
    assert publication.state is PublicationState.PREPARED
    assert world.remote_head() is None
    assert cleaned is True
    assert publication_children(checkout.areas) == []


def test_local_publication_cleans_up_on_prepare_failure(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"keep/old.txt": "modified\n"})
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)

    with pytest.raises(ExecutorError) as raised:
        run(
            publication.prepare(
                plan,
                checkout.workspace(),
                pinned(world.binding()),
                checkout.areas,
                Kept(),
                world.context(),
                protected_paths=("keep/**",),
            )
        )

    assert raised.value.failure_class is ErrorClass.PROTECTED_PATH_MODIFIED
    assert publication.state is PublicationState.FAILED
    assert publication_children(checkout.areas) == []
    assert world.remote_head() is None


def test_local_publication_cancels_prepare_after_sink_and_cleans_up(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "cancelled\n"})
    plan = make_plan(world, checkout.request.root)
    launcher = GatedLauncher("decoder.py")
    publication = runner_for(world, launcher=launcher)
    sink = Kept()

    async def execute() -> bool:
        task = asyncio.create_task(
            publication.prepare(
                plan,
                checkout.workspace(),
                pinned(world.binding()),
                checkout.areas,
                sink,
                world.context(),
            )
        )
        await asyncio.wait_for(launcher.entered.wait(), 30.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await publication.cleanup()

    cleaned = run(execute())

    assert cleaned is True
    assert len(sink.revisions) == 1
    assert not Path(sink.revisions[0].location).exists()
    assert publication.state is PublicationState.CANCELLED
    assert publication_children(checkout.areas) == []
    assert world.remote_head() is None


def test_local_publication_cancels_publish_and_retains_state_for_reconciliation(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "in-flight\n"})
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )

    async def execute() -> tuple[
        PublicationState, bool, list[str], bool, RemoteState, bool
    ]:
        with HeldHook(world.remote, tmp_path / "hook") as hook:
            task = asyncio.create_task(
                publication.publish(
                    prepared,
                    plan,
                    authorization(prepared),
                    grant(),
                    PublishPermit(prepared.publication.operation_id),
                    ctx,
                )
            )
            await hook.entered()
            task.cancel()
            hook.proceed()
            with pytest.raises(asyncio.CancelledError):
                await task
        after_cancel = publication.state
        retained = publication.retained_for_reconciliation
        children_before = publication_children(checkout.areas)
        skipped_cleanup = await publication.cleanup()
        reconciled = await publication.reconcile(prepared, ctx)
        final_cleanup = await publication.cleanup()
        return (
            after_cancel,
            retained,
            children_before,
            skipped_cleanup,
            reconciled,
            final_cleanup,
        )

    after_cancel, retained, children_before, skipped, reconciled, cleaned = run(
        execute()
    )

    assert after_cancel is PublicationState.UNKNOWN
    assert retained is True
    assert len(children_before) == 2
    assert skipped is False
    assert reconciled in (RemoteState.ABSENT, RemoteState.EQUAL)
    assert publication.state is PublicationState.RECONCILED
    assert cleaned is True
    assert publication_children(checkout.areas) == []


@pytest.mark.parametrize(
    ("execute_push", "expected_remote"),
    [
        (True, RemoteState.EQUAL),
        (False, RemoteState.ABSENT),
    ],
)
def test_local_publication_reconciles_after_simulated_response_loss(
    tmp_path: Path,
    kora_capture: Capture,
    execute_push: bool,
    expected_remote: RemoteState,
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "lost-reply\n"})
    plan = make_plan(world, checkout.request.root)
    launcher = ResponseLossLauncher(execute_push=execute_push)
    publication = runner_for(world, launcher=launcher)
    ctx = world.context()

    async def execute() -> tuple[str, bool, bool, RemoteState, bool]:
        prepared = await publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
        outcome = await publication.publish(
            prepared,
            plan,
            authorization(prepared),
            grant(),
            PublishPermit(prepared.publication.operation_id),
            ctx,
        )
        retained = publication.retained_for_reconciliation
        skipped = await publication.cleanup()
        reconciled = await publication.reconcile(prepared, ctx)
        cleaned = await publication.cleanup()
        return outcome.state, retained, skipped, reconciled, cleaned

    outcome_state, retained, skipped, reconciled, cleaned = run(execute())

    assert launcher.intercepted is True
    assert outcome_state == "unknown"
    assert retained is True
    assert skipped is False
    assert reconciled is expected_remote
    assert publication.state is PublicationState.RECONCILED
    assert cleaned is True
    assert publication_children(checkout.areas) == []
    assert (world.remote_head() is not None) is execute_push


def test_local_publication_reconcile_unreachable_and_error_event(
    tmp_path: Path, kora_capture: Capture
) -> None:
    unreachable_root = tmp_path / "unreachable"
    unreachable_root.mkdir()
    unreachable_world = make_world(
        unreachable_root,
        kora_capture,
        provider_type=UnreachableHeadProvider,
    )
    checkout = unreachable_world.checkout()
    write(unreachable_world.candidate(checkout), {"a.txt": "unreachable\n"})
    plan = make_plan(unreachable_world, checkout.request.root)
    publication = runner_for(
        unreachable_world, ResponseLossLauncher(execute_push=False)
    )
    ctx = unreachable_world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(unreachable_world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )
    run(
        publication.publish(
            prepared,
            plan,
            authorization(prepared),
            grant(),
            PublishPermit(prepared.publication.operation_id),
            ctx,
        )
    )

    state = run(publication.reconcile(prepared, ctx))
    unreachable_world.replace_remote_root()
    with pytest.raises(ExecutorError) as raised:
        run(publication.reconcile(prepared, ctx))
    events = publication_events(kora_capture)

    assert state is RemoteState.UNREACHABLE
    assert publication.state is PublicationState.UNKNOWN
    assert publication.retained_for_reconciliation is True
    assert raised.value.code == "destination_changed"
    assert events[-2]["phase"] == "reconcile"
    assert events[-2]["outcome"] == "unreachable"
    assert events[-1]["phase"] == "reconcile"
    assert events[-1]["outcome"] == "refused"
    assert run(publication.cleanup(discard_unknown=True)) is True


def test_local_publication_discard_unknown_releases_retained_state(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "abandoned\n"})
    plan = make_plan(world, checkout.request.root)
    launcher = ResponseLossLauncher(execute_push=False)
    publication = runner_for(world, launcher=launcher)
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )
    run(
        publication.publish(
            prepared,
            plan,
            authorization(prepared),
            grant(),
            PublishPermit(prepared.publication.operation_id),
            ctx,
        )
    )

    kept = run(publication.cleanup())
    before_discard = publication_children(checkout.areas)
    discarded = run(publication.cleanup(discard_unknown=True))
    after_discard = publication_children(checkout.areas)

    assert kept is False
    assert len(before_discard) == 2
    assert discarded is True
    assert after_discard == []


def test_local_publication_cleanup_refuses_outside_and_symlinked_paths(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "symlink-check\n"})
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    ctx = world.context()
    prepared = run(
        publication.prepare(
            plan,
            checkout.workspace(),
            pinned(world.binding()),
            checkout.areas,
            Kept(),
            ctx,
        )
    )
    outside = tmp_path / "outside-target"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("intact\n", encoding="utf-8")
    prepared_path = Path(prepared.revision.location)
    backup = tmp_path / "real-prepared"
    prepared_path.rename(backup)
    prepared_path.symlink_to(outside)

    outside_checkout = world.checkout()
    write(world.candidate(outside_checkout), {"a.txt": "outside-check\n"})
    outside_plan = make_plan(world, outside_checkout.request.root)
    base_services = services_for(world.provider)
    outside_pub = LocalPublication(
        OutsideRevisionServices(
            tools=base_services.tools,
            destinations=base_services.destinations,
            sources=base_services.sources,
            heads=base_services.heads,
            settings=base_services.settings,
            outside_location=outside,
        ),
        ProcessLauncher(),
        world.clock,
        world.capture.diagnostics.logger(COMPONENT),
    )

    with pytest.raises(RuntimeError, match="injected"):
        run(
            outside_pub.prepare(
                outside_plan,
                outside_checkout.workspace(),
                pinned(world.binding()),
                outside_checkout.areas,
                Kept(),
                ctx,
            )
        )
    cleaned = run(publication.cleanup())
    events = publication_events(kora_capture)

    assert cleaned is False
    assert outside.is_dir()
    assert marker.read_text(encoding="utf-8") == "intact\n"
    assert prepared_path.is_symlink()
    assert publication.sealed is not None
    assert not Path(publication.sealed.location).exists()
    assert publication_children(outside_checkout.areas) == []
    assert [
        (event["phase"], event["outcome"])
        for event in events
        if event["phase"] == "cleanup"
    ] == [("cleanup", "refused"), ("cleanup", "refused")]

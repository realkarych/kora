import asyncio
from dataclasses import replace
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
from kora.executor.entry import PublishPermit, RemoteState
from kora.executor.failures import ExecutorError, Phase
from kora.executor.launcher import Ending, LaunchSpec, ProcessLauncher, StepOutcome
from kora.executor.steps import Areas
from kora.ir.node import ErrorClass
from kora.plugins.runtime.local.publication import (
    COMPONENT,
    LocalPublication,
    PublicationRefused,
    PublicationServices,
    PublicationState,
)
from kora.plugins.vcs.git import GitVcs
from kora.protocols.vcs import PublishPlan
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


def test_local_publication_happy_path_publishes_verified_vcs_ref(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(
        world.candidate(checkout), {"a.txt": "updated\n", "nested/new.txt": "hello\n"}
    )
    plan = make_plan(world, checkout.request.root)
    publication = runner_for(world)
    sink = Kept()
    ctx = world.context()

    async def execute() -> tuple[PublicationState, bool]:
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
        assert outcome.state == "pushed"
        assert outcome.ref is not None
        ref = outcome.ref
        remote_sha = await world.provider.head_sha(ref, ctx)
        assert ref.commit == remote_sha
        assert ref.commit == world.remote_head()
        assert ref.base_commit == world.base
        assert ref.branch == PUBLISH_BRANCH
        assert set(ref.changed_paths) == {"a.txt", "nested/new.txt"}
        assert ref.pushed_by.identity() == world.binding().binding.principal.identity()
        cleaned = await publication.cleanup()
        return publication.state, cleaned

    state, cleaned = run(execute())

    assert state is PublicationState.PUBLISHED
    assert cleaned is True
    assert len(sink.revisions) == 1
    assert publication_children(checkout.areas) == []
    assert publication.outcome is not None
    assert publication.outcome.ref is not None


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


def test_local_publication_cancels_prepare_and_cleans_up(
    tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    checkout = world.checkout()
    write(world.candidate(checkout), {"a.txt": "cancelled\n"})
    plan = make_plan(world, checkout.request.root)
    launcher = GatedLauncher("decoder.py")
    publication = runner_for(world, launcher=launcher)

    async def execute() -> bool:
        task = asyncio.create_task(
            publication.prepare(
                plan,
                checkout.workspace(),
                pinned(world.binding()),
                checkout.areas,
                Kept(),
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

    async def execute() -> tuple[bool, bool, RemoteState, bool]:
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
        retained = publication.retained_for_reconciliation
        skipped_cleanup = await publication.cleanup()
        reconciled = await publication.reconcile(prepared, ctx)
        final_cleanup = await publication.cleanup()
        return retained, skipped_cleanup, reconciled, final_cleanup

    retained, skipped_cleanup, reconciled, final_cleanup = run(execute())

    assert retained is True
    assert skipped_cleanup is False
    assert reconciled in (RemoteState.ABSENT, RemoteState.EQUAL)
    assert publication.state is PublicationState.RECONCILED
    assert final_cleanup is True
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

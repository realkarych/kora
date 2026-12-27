import asyncio
import json
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast

import pytest
from sqlalchemy import Connection, event, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, context_for, utc_now
from kora.conformance.github import (
    ChangeRequestCounts,
    ChangeRequestExercise,
    call_context,
)
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import approval_request, artifact_version, node_instance, run, wait
from kora.engine.bound_approval import (
    MAX_OBSERVATION_BYTES,
    WAIT_KIND_APPROVAL,
    BoundApprovalSpec,
    ObservationBackoff,
    PendingHeadObservation,
    open_bound_approval,
    read_bound_approval,
)
from kora.engine.draft_change_request import (
    DraftChangeRequestConflict,
    DraftChangeRequestInvalid,
    DraftChangeRequestOutcome,
    dispatch_draft_change_request,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import TransitionLocks
from kora.engine.wait_events import activate_wait_event
from kora.ir import PrincipalRef
from kora.ir.json import JsonObjectField
from kora.ir.node import ErrorClass
from kora.ir.vcs_ref import VcsRef
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability import Level, LoggingSettings
from kora.plugins.vcs.git import GitVcs, create_provider
from kora.plugins.vcs.git.github_model import GitHubConfiguration
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.secret_value import SecretScope
from kora.protocols.vcs import (
    ChangeRequestDispatch,
    ChangeRequestFact,
    ChangeRequestIdentity,
    ChangeRequestResult,
    ChangeRequestSearch,
)
from tests.db.closing import until
from tests.db.seed import DIGEST, START, FakeClock, Seeder, fixed_randomness
from tests.engine.expiry_support import expiry_context
from tests.engine.promotion_support import READ_LIMITS
from tests.engine.test_bound_approval import ObservingReader
from tests.engine.test_wait_events import waiting
from tests.fixtures.provider_tooling.src.kora_tooling_fixture.github_exercises import (
    exercise_for,
)
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.vcs.git_support import git as git_cmd
from tests.support.configured_conformance import vcs_configuration
from tests.support.github_host import (
    BOT_ID,
    BOT_LOGIN,
    CREDENTIAL_MARKER,
    HEAD_BRANCH,
    HOST_TEXT_MARKER,
    NUMBER,
    WEB_RESOURCE,
    ChangeRequestCase,
    GitHubState,
    PublishedGit,
    PullRequest,
    github_host,
    host_configuration,
    published_git,
)
from tests.support.https_fixture import create_authority

GATE_DIGEST = "a" * 64
REPO_NAME = "fixture-code-host"
APPROVER: dict[str, str] = {"kind": "user", "owner": "maintainer", "token_id": "tok-1"}
APPROVED_RESPONSE: dict[str, object] = {"version": 1, "decision": "approve"}


@dataclass(frozen=True, slots=True)
class SeededApproval:
    scope: GraphResourceScope
    run_id: str
    node_id: str
    wait_id: str
    approval_id: str
    bound_commit_sha: str
    target_ref: VcsRef
    clock: FakeClock
    identifiers: IdentifierGenerator


@dataclass(frozen=True)
class Harness:
    provider: GitVcs
    context: ProtocolContext
    case: ChangeRequestExercise
    server: GitHubState
    published: PublishedGit
    capture: Capture

    @property
    def precreate_search(self) -> ChangeRequestSearch:
        return ChangeRequestSearch(self.case.precreate, "precreate")

    @property
    def precreate_context(self) -> ProtocolContext:
        return call_context(self.context, self.case.precreate)

    @property
    def create_context(self) -> ProtocolContext:
        return call_context(self.context, self.case.dispatch.call)

    @property
    def recovery_search(self) -> ChangeRequestSearch:
        return ChangeRequestSearch(self.case.recovery, "historical")

    @property
    def recovery_context(self) -> ProtocolContext:
        return call_context(self.context, self.case.recovery)


def _published_ref(published: PublishedGit) -> VcsRef:
    return VcsRef.model_validate(
        {
            "repo": REPO_NAME,
            "branch": HEAD_BRANCH,
            "commit": published.head,
            "base_commit": published.base,
            "changed_paths": ["file.txt"],
            "diff_stat": "1 file changed",
            "pushed_by": {
                "provider_instance": "fixture-git",
                "stable_id": "fixture-publisher",
                "kind": "user",
                "display_name": "Fixture publisher",
            },
        }
    )


def _dispatch_for(
    case: ChangeRequestExercise, published: PublishedGit
) -> ChangeRequestDispatch:
    ref = _published_ref(published)
    intent = replace(case.dispatch.call.intent, published=ref)
    call = replace(case.dispatch.call, intent=intent)
    return replace(case.dispatch, call=call, draft=True)


def _search_for(
    search: ChangeRequestSearch, published: PublishedGit
) -> ChangeRequestSearch:
    ref = _published_ref(published)
    intent = replace(search.call.intent, published=ref)
    call = replace(search.call, intent=intent)
    return replace(search, call=call)


@contextmanager
def _github_harness(
    root: Path,
    scenario: ChangeRequestCase,
    *,
    published: PublishedGit | None = None,
) -> Generator[Harness]:
    tls = root / "tls"
    tls.mkdir(mode=0o700, exist_ok=True)
    authority = create_authority(tls)
    repo = published_git(root) if published is None else published
    state = GitHubState(repo)
    settings = LoggingSettings(component_levels={CONFORMANCE_COMPONENT: Level.DEBUG})
    with (
        github_host(state, tls / "server.pem") as host,
        captured(
            CONFORMANCE_COMPONENT, settings, "test-draft-dispatch", utc_now
        ) as log,
        ExitStack() as scopes,
    ):
        binding = host_configuration(host.origin, authority.bundle)
        configuration = vcs_configuration(root)
        remotes = configuration["remotes"]
        assert isinstance(remotes, dict)
        local_remote = remotes["local"]
        assert isinstance(local_remote, dict)
        configuration["remotes"] = {
            REPO_NAME: {**local_remote, "path": str(root / "remote.git")}
        }
        configuration["change_requests"] = binding
        provider = create_provider(configuration)
        context = context_for(log)

        def counts() -> ChangeRequestCounts:
            return ChangeRequestCounts(*state.cases[scenario].counts())

        def scope() -> SecretScope:
            registered = SecretScope(log.diagnostics)
            scopes.callback(registered.release)
            return registered

        case = exercise_for(
            context,
            GitHubConfiguration.model_validate(binding),
            repo.head,
            repo.base,
            scenario.value,
            counts,
            scope,
        )
        yield Harness(provider, context, case, state, repo, log)


async def _seed_approved(
    database: Database,
    published: PublishedGit,
    *,
    approval_status: str = "approved",
    wait_status: str = "resolved",
    node_status: str = "succeeded",
    run_status: str = "running",
    clear_current: bool = False,
    random_seed: int = 11,
) -> SeededApproval:
    clock = FakeClock(START)
    identifiers = IdentifierGenerator(clock.now, fixed_randomness(random_seed))
    ref = _published_ref(published)
    async with database.transaction() as writer:
        seed = Seeder(writer, clock, identifiers)
        namespace_id = await seed.namespace("default")
        graph_id = await seed.graph(namespace_id)
        version_id = await seed.graph_version(graph_id)
        run_id = await seed.run(
            namespace_id, graph_id, version_id, needs_scheduling=False
        )
        node_id = await seed.node(run_id, "approve_draft_pr", status="pending")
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
        await locks.acquire_run(run_id, wait=True)
        scope = GraphResourceScope(namespace_id, graph_id, version_id)
        expiry_context = ExpiryContext(
            writer, locks, scope, run_id, clock.now, identifiers, READ_LIMITS, 1_000_000
        )
        spec = BoundApprovalSpec(
            node_id=node_id,
            node_path="approve_draft_pr",
            context_artifact_version_id=artifact_id,
            bound_commit_sha=published.head,
            gate_digests={"checks": GATE_DIGEST},
            target_ref=ref,
            form=JsonObjectField({"version": 2, "question": "Open draft PR?"}),
            wake_at=START + timedelta(hours=1),
        )
        opened = await open_bound_approval(expiry_context, spec)
        await writer.execute(
            update(approval_request)
            .where(approval_request.c.id == opened.approval_id)
            .values(
                status=approval_status,
                approver=APPROVER if approval_status == "approved" else None,
                response=APPROVED_RESPONSE if approval_status == "approved" else None,
                updated_at=clock.now(),
            )
        )
        wait_values: dict[str, object] = {
            "status": wait_status,
            "updated_at": clock.now(),
        }
        if clear_current:
            cleared = PendingHeadObservation(
                current=None,
                bound_commit_sha=published.head,
                gate_digests={"checks": GATE_DIGEST},
                backoff=ObservationBackoff(),
            )
            wait_values["observation"] = cleared.model_dump(mode="json")
        await writer.execute(
            update(wait).where(wait.c.id == opened.wait_id).values(**wait_values)
        )
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == node_id)
            .values(status=node_status, updated_at=clock.now())
        )
        if run_status != "running":
            await writer.execute(
                update(run)
                .where(run.c.id == run_id)
                .values(
                    status=run_status, finished_at=clock.now(), updated_at=clock.now()
                )
            )
    return SeededApproval(
        scope=scope,
        run_id=run_id,
        node_id=node_id,
        wait_id=opened.wait_id,
        approval_id=opened.approval_id,
        bound_commit_sha=published.head,
        target_ref=ref,
        clock=clock,
        identifiers=identifiers,
    )


async def _observation(
    database: Database, seeded: SeededApproval
) -> PendingHeadObservation:
    async with database.read_transaction() as reader:
        raw = await reader.scalar(
            select(wait.c.observation).where(wait.c.id == seeded.wait_id)
        )
    return PendingHeadObservation.model_validate(raw)


def _draft_fact(
    repository_id: str,
    head: str,
    base: str,
    *,
    draft: bool = True,
    state: Literal["open", "closed", "merged"] = "open",
    number: int = NUMBER,
) -> ChangeRequestFact:
    return ChangeRequestFact(
        identity=ChangeRequestIdentity(repository_id, number),
        state=state,
        head=head,
        base=base,
        opener=PrincipalRef(
            provider_instance="github-fixture",
            stable_id=f"account:{BOT_ID}",
            kind="app",
            display_name=BOT_LOGIN,
        ),
        url=f"{WEB_RESOURCE}/pull/{number}",
        draft=draft,
    )


def _finished_events(capture: Capture) -> list[dict[str, object]]:
    return [
        record
        for record in capture.finish()
        if record.get("event") == "engine.draft_change_request.finished"
    ]


def _delete_remote_branch(root: Path, branch: str) -> None:
    git_cmd(
        root,
        f"--git-dir={root / 'remote.git'}",
        "update-ref",
        "-d",
        f"refs/heads/{branch}",
    )


class FakeHeadReader:
    def __init__(
        self,
        *,
        head: str | None = None,
        error: Exception | None = None,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
        database: Database | None = None,
        wait_id: str | None = None,
    ) -> None:
        self.head = head
        self.error = error
        self.started = started
        self.release = release
        self.database = database
        self.wait_id = wait_id
        self.calls = 0
        self.wrote_in_head_check = False

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        self.calls += 1
        if self.database is not None and self.wait_id is not None:
            async with self.database.transaction() as writer:
                await writer.execute(
                    update(wait)
                    .where(wait.c.id == self.wait_id)
                    .values(updated_at=START + timedelta(seconds=1))
                )
            self.wrote_in_head_check = True
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return ref.commit if self.head is None else self.head


class FakeChangeRequests:
    def __init__(
        self,
        *,
        create_result: ChangeRequestResult | None = None,
        create_error: Exception | None = None,
        lookup_result: ChangeRequestResult | None = None,
        lookup_error: Exception | None = None,
        create_started: asyncio.Event | None = None,
        create_release: asyncio.Event | None = None,
        database: Database | None = None,
        wait_id: str | None = None,
    ) -> None:
        self.create_result = create_result
        self.create_error = create_error
        self.lookup_result = lookup_result
        self.lookup_error = lookup_error
        self.create_started = create_started
        self.create_release = create_release
        self.database = database
        self.wait_id = wait_id
        self.create_calls: list[ChangeRequestDispatch] = []
        self.lookup_calls: list[ChangeRequestSearch] = []
        self.wrote_in_create = False

    async def lookup_change_request(
        self, request: ChangeRequestSearch, ctx: ProtocolContext
    ) -> ChangeRequestResult:
        self.lookup_calls.append(request)
        if self.lookup_error is not None:
            raise self.lookup_error
        if self.lookup_result is None:
            return ChangeRequestResult("absent")
        return self.lookup_result

    async def create_change_request(
        self, request: ChangeRequestDispatch, ctx: ProtocolContext
    ) -> ChangeRequestResult:
        self.create_calls.append(request)
        if self.database is not None and self.wait_id is not None:
            async with self.database.transaction() as writer:
                await writer.execute(
                    update(wait)
                    .where(wait.c.id == self.wait_id)
                    .values(updated_at=START + timedelta(seconds=2))
                )
            self.wrote_in_create = True
        if self.create_started is not None:
            self.create_started.set()
        if self.create_release is not None:
            await self.create_release.wait()
        if self.create_error is not None:
            raise self.create_error
        if self.create_result is None:
            return ChangeRequestResult("unresolved")
        return self.create_result


@pytest.mark.asyncio
async def test_dispatch_opens_draft_pr_with_verified_head_and_vcs_ref(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)
        recovery = _search_for(harness.recovery_search, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate,
            precreate_context=harness.precreate_context,
            recovery_search=recovery,
            recovery_context=harness.recovery_context,
        )

        assert outcome.status == "created"
        assert outcome.reason == "draft_created"
        assert outcome.acknowledged_create is True
        assert outcome.reconciled is False
        assert outcome.bound_commit_sha == harness.published.head
        assert outcome.observed_head_sha == harness.published.head
        assert outcome.identity == harness.case.expected.identity
        assert outcome.fact is not None
        assert outcome.fact.draft is True
        assert outcome.fact.head == harness.published.head
        assert outcome.fact.base == harness.published.base
        assert harness.server.cases[scenario].posted_drafts == [True]
        assert harness.server.cases[scenario].counts() == (1, 1)
        events = _finished_events(harness.capture)
        assert [
            (e.get("status"), e.get("reason"), e.get("draft_confirmed")) for e in events
        ] == [("created", "draft_created", True)]
        serialized = repr(outcome) + json.dumps(events)
        assert CREDENTIAL_MARKER not in serialized
        assert HOST_TEXT_MARKER not in serialized


@pytest.mark.asyncio
async def test_dispatch_refuses_preexisting_non_draft_without_post(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.PREEXISTING
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate,
            precreate_context=harness.precreate_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == "change_request_not_open"
        assert outcome.identity == harness.case.expected.identity
        assert harness.server.posts == 0
        assert harness.server.cases[scenario].counts() == (0, 1)


@pytest.mark.asyncio
async def test_dispatch_refuses_preexisting_open_non_draft_without_post(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        existing = harness.server.initial_state(scenario)
        existing.records.append(
            PullRequest(
                NUMBER,
                harness.published.head,
                harness.published.base,
                "open",
                different_opener=True,
                draft=False,
            )
        )
        harness.server.cases[scenario] = existing
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate,
            precreate_context=harness.precreate_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == "preexisting_not_draft"
        assert harness.server.posts == 0
        assert harness.server.cases[scenario].counts() == (0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("pr_state", ["closed", "merged"])
@pytest.mark.parametrize("phase", ["precreate", "recovery"])
async def test_dispatch_refuses_closed_or_merged_draft_pr(
    database: Database,
    tmp_path: Path,
    pr_state: Literal["closed", "merged"],
    phase: Literal["precreate", "recovery"],
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)
        recovery = _search_for(harness.recovery_search, harness.published)
        non_open_fact = _draft_fact(
            dispatch.call.intent.repository_id,
            harness.published.head,
            harness.published.base,
            draft=True,
            state=pr_state,
        )
        fake_reader = FakeHeadReader(head=harness.published.head)
        fake_crs = FakeChangeRequests(
            create_result=ChangeRequestResult("unresolved"),
            lookup_result=ChangeRequestResult(
                "observed", (non_open_fact.identity,), non_open_fact
            ),
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate if phase == "precreate" else None,
            precreate_context=(
                harness.precreate_context if phase == "precreate" else None
            ),
            recovery_search=recovery if phase == "recovery" else None,
            recovery_context=(
                harness.recovery_context if phase == "recovery" else None
            ),
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == "change_request_not_open"
        assert outcome.identity == non_open_fact.identity
        assert len(fake_crs.create_calls) == (0 if phase == "precreate" else 1)


@pytest.mark.asyncio
async def test_dispatch_observes_preexisting_matching_draft_without_post(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        existing = harness.server.initial_state(scenario)
        existing.records.append(
            PullRequest(NUMBER, harness.published.head, harness.published.base, "open")
        )
        harness.server.cases[scenario] = existing
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate,
            precreate_context=harness.precreate_context,
        )

        assert outcome.status == "observed"
        assert outcome.reason == "preexisting_draft"
        assert outcome.reconciled is True
        assert outcome.acknowledged_create is False
        assert outcome.fact is not None
        assert outcome.fact.draft is True
        assert harness.server.posts == 0
        assert harness.server.cases[scenario].counts() == (0, 1)


@pytest.mark.asyncio
async def test_dispatch_refuses_candidate_moved_without_github_post(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        harness.published.move_ref(
            HEAD_BRANCH, harness.published.alternate, harness.published.head
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.CANDIDATE_MOVED
        assert outcome.reason == "candidate_moved"
        assert outcome.bound_commit_sha == harness.published.head
        assert outcome.observed_head_sha == harness.published.alternate
        assert harness.server.posts == 0
        assert ChangeRequestCase.CREATE not in harness.server.cases


@pytest.mark.asyncio
async def test_dispatch_refuses_deleted_branch_without_github_post(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        _delete_remote_branch(tmp_path, HEAD_BRANCH)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == "vcs_ref_missing"
        assert harness.server.posts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("approval_status", "wait_status", "node_status", "run_status", "expected_reason"),
    [
        ("pending", "open", "waiting", "running", "approval_not_approved"),
        ("invalidated", "cancelled", "failed", "running", "approval_invalidated"),
        ("cancelled", "cancelled", "cancelled", "running", "approval_cancelled"),
        ("rejected", "resolved", "failed", "running", "approval_rejected"),
        ("expired", "expired", "failed", "running", "approval_expired"),
        ("approved", "cancelled", "succeeded", "running", "wait_cancelled"),
        ("approved", "resolved", "succeeded", "cancelled", "run_cancelled"),
        ("approved", "resolved", "succeeded", "failed", "run_failed"),
    ],
)
async def test_dispatch_refuses_non_approved_states_without_github_post(
    database: Database,
    tmp_path: Path,
    approval_status: str,
    wait_status: str,
    node_status: str,
    run_status: str,
    expected_reason: str,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(
            database,
            harness.published,
            approval_status=approval_status,
            wait_status=wait_status,
            node_status=node_status,
            run_status=run_status,
        )
        dispatch = _dispatch_for(harness.case, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.reason == expected_reason
        assert harness.server.posts == 0
        assert ChangeRequestCase.CREATE not in harness.server.cases


@pytest.mark.asyncio
async def test_dispatch_raises_conflict_for_missing_approval(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)

        with pytest.raises(DraftChangeRequestConflict):
            await dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                "01ARZ3NDEKTSV4RRFFQ69G5FAV",
                harness.provider,
                harness.provider,
                dispatch,
                harness.context,
                harness.create_context,
            )

        assert harness.server.posts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_draft", [False, 1, 0, "true", None])
async def test_dispatch_refuses_non_draft_request_before_db_or_network(
    database: Database, tmp_path: Path, bad_draft: object
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        invalid = replace(
            _dispatch_for(harness.case, harness.published),
            draft=cast("bool", bad_draft),
        )

        with pytest.raises(DraftChangeRequestInvalid):
            await dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                harness.provider,
                harness.provider,
                invalid,
                harness.context,
                harness.create_context,
            )

        assert harness.server.posts == 0
        assert ChangeRequestCase.CREATE not in harness.server.cases


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [ChangeRequestCase.DRAFT_IGNORED, ChangeRequestCase.DRAFT_MISSING],
)
async def test_dispatch_refuses_non_draft_or_missing_draft_server_response(
    database: Database, tmp_path: Path, scenario: ChangeRequestCase
) -> None:
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == "create_conflict"
        assert outcome.acknowledged_create is True
        assert outcome.identity == harness.case.expected.identity
        assert harness.server.cases[scenario].posted_drafts == [True]
        assert harness.server.cases[scenario].counts() == (1, 1)


@pytest.mark.asyncio
async def test_dispatch_refuses_created_result_with_draft_false(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        non_draft_fact = _draft_fact(
            dispatch.call.intent.repository_id,
            harness.published.head,
            harness.published.base,
            draft=False,
        )
        fake_reader = FakeHeadReader(head=harness.published.head)
        fake_crs = FakeChangeRequests(
            create_result=ChangeRequestResult(
                "created", (non_draft_fact.identity,), non_draft_fact, True
            )
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == "draft_not_confirmed"
        assert outcome.acknowledged_create is True
        assert outcome.identity == non_draft_fact.identity
        assert len(fake_crs.create_calls) == 1


@pytest.mark.asyncio
async def test_dispatch_response_loss_returns_unknown_without_recovery(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.RESPONSE_LOSS
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "unknown"
        assert outcome.reason == "create_outcome_unknown"
        assert outcome.acknowledged_create is False
        assert outcome.reconciled is False
        assert harness.server.cases[scenario].counts() == (1, 1)
        assert harness.server.cases[scenario].posted_drafts == [True]


@pytest.mark.asyncio
async def test_dispatch_response_loss_reconciles_without_double_post(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.RESPONSE_LOSS
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        recovery = _search_for(harness.recovery_search, harness.published)

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
            recovery_search=recovery,
            recovery_context=harness.recovery_context,
        )

        assert outcome.status == "observed"
        assert outcome.reason == "reconciled_after_unknown"
        assert outcome.reconciled is True
        assert outcome.identity == harness.case.expected.identity
        assert outcome.fact is not None
        assert outcome.fact.draft is True
        assert harness.server.cases[scenario].counts() == (1, 1)


@pytest.mark.asyncio
async def test_dispatch_create_timeout_returns_unknown_and_reconciles(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        recovery = _search_for(harness.recovery_search, harness.published)
        fact = _draft_fact(
            dispatch.call.intent.repository_id,
            harness.published.head,
            harness.published.base,
        )
        fake_reader = FakeHeadReader(head=harness.published.head)
        unreconciled = FakeChangeRequests(create_error=TimeoutError("timed out"))
        reconciled = FakeChangeRequests(
            create_error=TimeoutError("timed out"),
            lookup_result=ChangeRequestResult("observed", (fact.identity,), fact),
        )

        unknown_outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            unreconciled,
            dispatch,
            harness.context,
            harness.create_context,
        )
        observed_outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            reconciled,
            dispatch,
            harness.context,
            harness.create_context,
            recovery_search=recovery,
            recovery_context=harness.recovery_context,
        )

        assert unknown_outcome.status == "unknown"
        assert unknown_outcome.reason == "create_timeout"
        assert unknown_outcome.reconciled is False
        assert len(unreconciled.create_calls) == 1
        assert observed_outcome.status == "observed"
        assert observed_outcome.reason == "reconciled_after_unknown"
        assert observed_outcome.reconciled is True
        assert observed_outcome.identity == fact.identity
        assert reconciled.create_calls == []
        assert reconciled.lookup_calls == [recovery]


@pytest.mark.asyncio
async def test_dispatch_cancellation_before_remote_call_sends_zero_posts(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        started = asyncio.Event()
        release = asyncio.Event()
        fake_reader = FakeHeadReader(
            head=harness.published.head, started=started, release=release
        )
        fake_crs = FakeChangeRequests()

        task = asyncio.create_task(
            dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                fake_reader,
                fake_crs,
                dispatch,
                harness.context,
                harness.create_context,
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert fake_reader.calls == 1
        assert fake_crs.create_calls == []
        events = _finished_events(harness.capture)
        assert [
            (e.get("status"), e.get("reason"), e.get("draft_confirmed")) for e in events
        ] == [("refused", "cancelled_before_dispatch", False)]


@pytest.mark.asyncio
async def test_dispatch_cancellation_during_remote_call_emits_unknown(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        started = asyncio.Event()
        release = asyncio.Event()
        fake_reader = FakeHeadReader(head=harness.published.head)
        recovery = _search_for(harness.recovery_search, harness.published)
        fact = _draft_fact(
            dispatch.call.intent.repository_id,
            harness.published.head,
            harness.published.base,
        )
        fake_crs = FakeChangeRequests(
            create_started=started,
            create_release=release,
            lookup_result=ChangeRequestResult("observed", (fact.identity,), fact),
        )

        task = asyncio.create_task(
            dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                fake_reader,
                fake_crs,
                dispatch,
                harness.context,
                harness.create_context,
            )
        )
        await started.wait()
        during = await _observation(database, seeded)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        after = await _observation(database, seeded)
        recovered = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
            recovery_search=recovery,
            recovery_context=harness.recovery_context,
        )
        events = _finished_events(harness.capture)

        assert during.draft_action is not None
        assert during.draft_action.create_in_progress
        released = during.draft_action.model_copy(update={"create_in_progress": False})
        assert after == during.model_copy(update={"draft_action": released})
        assert during.draft_action.status == "unknown"
        assert during.draft_action.create_attempted is True
        assert len(fake_crs.create_calls) == 1
        assert fake_crs.lookup_calls == [recovery]
        assert recovered.status == "observed"
        assert recovered.reconciled
        assert [
            (e.get("status"), e.get("reason"), e.get("draft_confirmed")) for e in events
        ] == [
            ("unknown", "cancelled_during_dispatch", False),
            ("observed", "reconciled_after_unknown", True),
        ]


@pytest.mark.asyncio
async def test_dispatch_closes_db_transaction_before_remote_calls(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        fact = _draft_fact(
            dispatch.call.intent.repository_id,
            harness.published.head,
            harness.published.base,
        )
        fake_reader = FakeHeadReader(
            head=harness.published.head, database=database, wait_id=seeded.wait_id
        )
        fake_crs = FakeChangeRequests(
            create_result=ChangeRequestResult("created", (fact.identity,), fact, True),
            database=database,
            wait_id=seeded.wait_id,
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "created"
        assert fake_reader.wrote_in_head_check is True
        assert fake_crs.wrote_in_create is True


@pytest.mark.asyncio
async def test_dispatch_sanitizes_protocol_error_diagnostics(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        fake_reader = FakeHeadReader(head=harness.published.head)
        fake_crs = FakeChangeRequests(
            create_error=KoraProtocolError(
                "vcs_remote_unreachable",
                f"raw body {HOST_TEXT_MARKER}",
                True,
                {"token": CREDENTIAL_MARKER},
            )
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "unknown"
        assert outcome.reason == "vcs_remote_unreachable"
        events = _finished_events(harness.capture)
        serialized = repr(outcome) + json.dumps(events)
        assert CREDENTIAL_MARKER not in serialized
        assert HOST_TEXT_MARKER not in serialized


async def _legacy_v2_answer(writer: AsyncConnection, seeded: SeededApproval) -> None:
    record = await read_bound_approval(
        writer, seeded.scope.namespace_id, seeded.approval_id
    )
    assert record is not None
    item = record.item
    assert item.target_ref is None
    assert item.deadline is not None
    facts = item.model_dump(
        mode="json", exclude={"status", "observed_head_sha", "target_ref", "error"}
    )
    facts["deadline"] = item.deadline.isoformat()
    response = {
        "version": 2,
        "decision": "approve",
        "revision": sha256(canonical_bytes(facts)).hexdigest(),
    }
    await writer.execute(
        update(approval_request)
        .where(approval_request.c.id == seeded.approval_id)
        .values(response=response)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_legacy_approval_without_target_never_authorizes_create(
    database: Database, tmp_path: Path, version: int
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published, clear_current=True)
        dispatch = _dispatch_for(harness.case, harness.published)
        reader = FakeHeadReader()
        if version == 2:
            async with database.transaction() as writer:
                await _legacy_v2_answer(writer, seeded)
        await database.close()
        restored = Database(database.settings)

        try:
            outcome = await dispatch_draft_change_request(
                restored,
                seeded.scope.namespace_id,
                seeded.approval_id,
                reader,
                harness.provider,
                dispatch,
                harness.context,
                harness.create_context,
                recovery_search=_search_for(harness.recovery_search, harness.published),
                recovery_context=harness.recovery_context,
            )
            saved = await _observation(restored, seeded)
        finally:
            await restored.close()

        assert outcome.status == "refused"
        assert outcome.reason == "dispatch_ref_mismatch"
        assert saved.draft_action is None
        assert reader.calls == harness.server.posts == 0
        assert not harness.server.cases


@pytest.mark.asyncio
@pytest.mark.parametrize("spare", [510, 1_023, 1_024])
async def test_dispatch_reserves_space_for_the_result_before_a_post(
    database: Database, tmp_path: Path, spare: int
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        observation = await _observation(database, seeded)
        document = observation.model_dump(mode="json")
        ref = document["current"]["ref"]
        ref["diff_stat"] += "x" * (
            MAX_OBSERVATION_BYTES - len(observation.model_dump_json().encode()) - spare
        )
        intent = replace(dispatch.call.intent, published=VcsRef.model_validate(ref))
        request = replace(dispatch, call=replace(dispatch.call, intent=intent))
        async with database.transaction() as writer:
            await writer.execute(update(wait).values(observation=document))
        head = FakeHeadReader()

        result = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            head,
            harness.provider,
            request,
            harness.context,
            harness.create_context,
        )
        saved = await _observation(database, seeded)

        if spare == 1_024:
            assert result.status == "created"
            assert saved.draft_action is not None
            assert saved.draft_action.status == "created"
            assert len(saved.model_dump_json().encode()) <= MAX_OBSERVATION_BYTES
            assert head.calls == harness.server.posts == 1
        else:
            assert result.status == "refused"
            assert result.reason == "observation_too_large"
            assert saved.draft_action is None
            assert head.calls == harness.server.posts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_approver", [{}, [], "", False, None])
async def test_dispatch_refuses_degenerate_approver(
    database: Database, tmp_path: Path, bad_approver: object
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        async with database.transaction() as writer:
            await writer.execute(
                update(approval_request)
                .where(approval_request.c.id == seeded.approval_id)
                .values(approver=bad_approver)
            )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.reason == "approval_response_invalid"
        assert harness.server.posts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("evaluation_error", "response", "expected_reason"),
    [
        (
            {"error_class": "artifact_invalid"},
            APPROVED_RESPONSE,
            "approval_evaluation_error",
        ),
        (None, {"version": 1, "decision": "reject"}, "approval_response_invalid"),
        (
            None,
            {**APPROVED_RESPONSE, "revision": "a" * 64},
            "approval_response_invalid",
        ),
        (None, {"version": 2, "decision": "approve"}, "approval_response_invalid"),
        (None, {}, "approval_response_invalid"),
        (None, "approve", "approval_response_invalid"),
        (None, None, "approval_response_invalid"),
    ],
)
async def test_dispatch_refuses_evaluation_error_and_invalid_response(
    database: Database,
    tmp_path: Path,
    evaluation_error: object,
    response: object,
    expected_reason: str,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        async with database.transaction() as writer:
            await writer.execute(
                update(approval_request)
                .where(approval_request.c.id == seeded.approval_id)
                .values(evaluation_error=evaluation_error, response=response)
            )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.reason == expected_reason
        assert harness.server.posts == 0


@pytest.mark.asyncio
async def test_dispatch_refuses_expired_run_deadline(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        async with database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == seeded.run_id)
                .values(deadline_expired_at=START)
            )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.reason == "run_not_active"
        assert harness.server.posts == 0


@pytest.mark.asyncio
async def test_dispatch_refuses_published_commit_mismatch(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        base_dispatch = _dispatch_for(harness.case, harness.published)
        mismatched_ref = base_dispatch.call.intent.published.model_copy(
            update={"commit": harness.published.alternate}
        )
        mismatched_intent = replace(base_dispatch.call.intent, published=mismatched_ref)
        dispatch = replace(
            base_dispatch,
            call=replace(base_dispatch.call, intent=mismatched_intent),
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == "dispatch_commit_mismatch"
        assert harness.server.posts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("acknowledged", "identity_number", "expected_reason"),
    [
        (False, NUMBER, "create_not_acknowledged"),
        (True, NUMBER + 1, "identity_mismatch"),
    ],
)
async def test_dispatch_refuses_unacknowledged_and_mismatched_identity(
    database: Database,
    tmp_path: Path,
    acknowledged: bool,
    identity_number: int,
    expected_reason: str,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        fact = _draft_fact(
            dispatch.call.intent.repository_id,
            harness.published.head,
            harness.published.base,
        )
        wrong_identity = ChangeRequestIdentity(
            dispatch.call.intent.repository_id, identity_number
        )
        fake_reader = FakeHeadReader(head=harness.published.head)
        fake_crs = FakeChangeRequests(
            create_result=ChangeRequestResult(
                "created", (wrong_identity,), fact, acknowledged
            )
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is ErrorClass.ARTIFACT_INVALID
        assert outcome.reason == expected_reason
        assert len(fake_crs.create_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field_name", "expected_reason", "expected_class"),
    [
        ("head", "candidate_moved", ErrorClass.CANDIDATE_MOVED),
        ("base", "created_base_mismatch", ErrorClass.ARTIFACT_INVALID),
        ("repo", "created_repository_mismatch", ErrorClass.ARTIFACT_INVALID),
    ],
)
async def test_dispatch_refuses_created_fact_mismatches(
    database: Database,
    tmp_path: Path,
    field_name: str,
    expected_reason: str,
    expected_class: ErrorClass,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        repo_id = (
            "999999" if field_name == "repo" else dispatch.call.intent.repository_id
        )
        head = (
            harness.published.alternate
            if field_name == "head"
            else harness.published.head
        )
        base = (
            harness.published.alternate
            if field_name == "base"
            else harness.published.base
        )
        fact = _draft_fact(repo_id, head, base)
        fake_reader = FakeHeadReader(head=harness.published.head)
        fake_crs = FakeChangeRequests(
            create_result=ChangeRequestResult("created", (fact.identity,), fact, True)
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
        )

        assert outcome.status == "refused"
        assert outcome.error_class is expected_class
        assert outcome.reason == expected_reason
        assert len(fake_crs.create_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lookup_result", "lookup_error", "expected_status", "expected_reason"),
    [
        (ChangeRequestResult("conflict"), None, "refused", "precreate_conflict"),
        (ChangeRequestResult("unresolved"), None, "unknown", "precreate_unresolved"),
        (None, TimeoutError("timeout"), "unknown", "precreate_timeout"),
    ],
)
async def test_dispatch_handles_precreate_conflict_and_errors(
    database: Database,
    tmp_path: Path,
    lookup_result: ChangeRequestResult | None,
    lookup_error: Exception | None,
    expected_status: str,
    expected_reason: str,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)
        fake_reader = FakeHeadReader(head=harness.published.head)
        fake_crs = FakeChangeRequests(
            lookup_result=lookup_result, lookup_error=lookup_error
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate,
            precreate_context=harness.precreate_context,
        )

        assert outcome.status == expected_status
        assert outcome.reason == expected_reason
        assert fake_crs.create_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lookup_result", "lookup_error", "expected_status", "expected_reason"),
    [
        (ChangeRequestResult("conflict"), None, "refused", "reconcile_conflict"),
        (None, TimeoutError("timeout"), "unknown", "create_timeout"),
        (
            None,
            KoraProtocolError("vcs_remote_unreachable", "down", True, {}),
            "unknown",
            "create_timeout",
        ),
    ],
)
async def test_dispatch_handles_recovery_conflict_and_errors(
    database: Database,
    tmp_path: Path,
    lookup_result: ChangeRequestResult | None,
    lookup_error: Exception | None,
    expected_status: str,
    expected_reason: str,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        recovery = _search_for(harness.recovery_search, harness.published)
        fake_reader = FakeHeadReader(head=harness.published.head)
        fake_crs = FakeChangeRequests(
            create_error=TimeoutError("timeout"),
            lookup_result=lookup_result,
            lookup_error=lookup_error,
        )

        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            fake_reader,
            fake_crs,
            dispatch,
            harness.context,
            harness.create_context,
            recovery_search=recovery,
            recovery_context=harness.recovery_context,
        )

        assert outcome.status == expected_status
        assert outcome.reason == expected_reason
        assert len(fake_crs.create_calls) == 1
        assert len(fake_crs.lookup_calls) == 1


@pytest.mark.asyncio
async def test_concurrent_attempt_cannot_overwrite_or_repeat_a_create(
    database: Database,
    tmp_path: Path,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        fact = replace(
            _draft_fact(
                dispatch.call.intent.repository_id,
                harness.published.head,
                harness.published.base,
            ),
            url=f"https://github.com.evil.test/company/repo/pull/{NUMBER}?token={CREDENTIAL_MARKER}",
        )
        requests = FakeChangeRequests(
            create_result=ChangeRequestResult("created", (fact.identity,), fact, True)
        )
        started, release = asyncio.Event(), asyncio.Event()
        delayed = FakeHeadReader(started=started, release=release)
        reader = FakeHeadReader()

        async def issue(head: FakeHeadReader) -> DraftChangeRequestOutcome:
            return await dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                head,
                requests,
                dispatch,
                harness.context,
                harness.create_context,
            )

        stale = asyncio.create_task(issue(delayed))
        await started.wait()
        try:
            created = await issue(reader)
        finally:
            release.set()
        with pytest.raises(DraftChangeRequestConflict):
            await stale
        with pytest.raises(DraftChangeRequestConflict):
            await issue(reader)
        saved = await _observation(database, seeded)

        assert created.status == "created"
        assert requests.create_calls == [dispatch]
        assert reader.calls == 1
        assert saved.draft_action is not None
        assert saved.draft_action.status == "created"
        assert saved.draft_action.url is None
        assert CREDENTIAL_MARKER not in saved.model_dump_json()
        assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_unknown_retry_requires_original_intent_and_never_repeats_create(
    database: Database,
    tmp_path: Path,
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        changed = replace(dispatch.call.intent, base_branch="different")
        other = replace(dispatch, call=replace(dispatch.call, intent=changed))
        requests = FakeChangeRequests(create_error=TimeoutError())
        reader = FakeHeadReader()

        async def issue(request: ChangeRequestDispatch) -> DraftChangeRequestOutcome:
            return await dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                reader,
                requests,
                request,
                harness.context,
                harness.create_context,
            )

        lost = await issue(dispatch)
        with pytest.raises(DraftChangeRequestConflict):
            await issue(other)
        retry = await issue(dispatch)
        saved = await _observation(database, seeded)

        assert lost.status == retry.status == "unknown"
        assert requests.create_calls == [dispatch]
        assert requests.lookup_calls == []
        assert reader.calls == 1
        assert saved.draft_action is not None
        assert saved.draft_action.status == "unknown"
        assert saved.draft_action.reason == "create_timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("older_open", [False, True])
async def test_retry_cannot_settle_outstanding_create_from_an_older_pr(
    database: Database, tmp_path: Path, older_open: bool
) -> None:
    scenario = ChangeRequestCase.PREEXISTING
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        recovery = _search_for(harness.recovery_search, harness.published)
        existing = harness.server.initial_state(scenario)
        if older_open:
            existing.records[0] = PullRequest(
                NUMBER, harness.published.head, harness.published.base
            )
        harness.server.cases[scenario] = existing
        started, release = asyncio.Event(), asyncio.Event()

        class PausedCreate(FakeChangeRequests):
            async def create_change_request(
                self, request: ChangeRequestDispatch, ctx: ProtocolContext
            ) -> ChangeRequestResult:
                started.set()
                await release.wait()
                return await harness.provider.create_change_request(request, ctx)

        creator = asyncio.create_task(
            dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                harness.provider,
                PausedCreate(),
                dispatch,
                harness.context,
                harness.create_context,
            )
        )
        try:
            await started.wait()
            units = database.units_in_flight()
            marker = await _observation(database, seeded)
            retry = await dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                harness.provider,
                harness.provider,
                dispatch,
                harness.context,
                harness.create_context,
                recovery_search=recovery,
                recovery_context=harness.recovery_context,
            )
            during = await _observation(database, seeded)
        finally:
            release.set()
            created = await creator
        saved = await _observation(database, seeded)

        assert units == 0
        assert retry.status == "unknown"
        assert marker == during
        assert marker.draft_action is not None
        assert marker.draft_action.create_in_progress
        assert created.status == "created"
        assert created.acknowledged_create
        assert saved.draft_action is not None
        assert saved.draft_action.status == "created"
        assert saved.draft_action.number == NUMBER + 1
        assert not saved.draft_action.create_in_progress
        assert existing.counts() == (1, 2)
        assert existing.list_reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["stopped", "damaged", "legacy", "legacy_v2"])
async def test_recovery_after_restart_requires_consistent_create_evidence(
    database: Database, tmp_path: Path, state: str
) -> None:
    scenario = ChangeRequestCase.RESPONSE_LOSS
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        recovery = _search_for(harness.recovery_search, harness.published)
        lost = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            harness.provider,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
        )
        observation = await _observation(database, seeded)
        async with database.transaction() as writer:
            await writer.execute(select(1))
            await TransitionLocks(writer).acquire_run(seeded.run_id)
            if state != "stopped":
                document = observation.model_dump(mode="json")
                if state == "damaged":
                    document["draft_action"]["create_attempted"] = False
                else:
                    document["current"] = None
                await writer.execute(
                    update(wait)
                    .where(wait.c.id == seeded.wait_id)
                    .values(observation=document)
                )
                if state == "legacy_v2":
                    await _legacy_v2_answer(writer, seeded)
            else:
                await writer.execute(
                    update(run)
                    .where(run.c.id == seeded.run_id)
                    .values(
                        status="failed",
                        finished_at=seeded.clock.now(),
                        updated_at=seeded.clock.now(),
                    )
                )
        await database.close()
        restored = Database(database.settings)
        head = FakeHeadReader()

        try:
            retry = await dispatch_draft_change_request(
                restored,
                seeded.scope.namespace_id,
                seeded.approval_id,
                head,
                harness.provider,
                dispatch,
                harness.context,
                harness.create_context,
                recovery_search=recovery,
                recovery_context=harness.recovery_context,
            )
            saved = None if state == "damaged" else await _observation(restored, seeded)
            if state in ("legacy", "legacy_v2"):
                replay = await _retry_from_history(restored, seeded, harness)
                assert replay.status == "refused"
        finally:
            await restored.close()

        assert lost.status == "unknown"
        assert observation.draft_action is not None
        assert observation.draft_action.reason == "create_outcome_unknown"
        assert observation.draft_action.create_attempted
        assert head.calls == 0
        assert harness.server.cases[scenario].counts() == (1, 1)
        if state == "damaged":
            assert retry.status == "refused"
            assert retry.reason == "observation_invalid"
            assert harness.server.cases[scenario].list_reads == 0
        else:
            assert retry.status == "observed"
            assert retry.reconciled
            assert harness.server.cases[scenario].list_reads == 1
            assert saved is not None
            assert saved.draft_action is not None
            assert saved.draft_action.status == "reconciled"
            assert saved.draft_action.number == NUMBER


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", ["read", "wrong_scope"])
async def test_local_grant_refusal_allows_one_verified_create_after_restart(
    database: Database, tmp_path: Path, grant: str
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)
        invalid = (
            replace(dispatch, call=precreate.call) if grant == "read" else dispatch
        )
        head = ObservingReader(harness.provider, database)

        async def issue(
            reader: ObservingReader,
            request: ChangeRequestDispatch,
            ctx: ProtocolContext,
        ) -> DraftChangeRequestOutcome:
            return await dispatch_draft_change_request(
                reader.database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                reader,
                harness.provider,
                request,
                harness.context,
                ctx,
                precreate_search=precreate,
                precreate_context=harness.precreate_context,
                recovery_search=_search_for(harness.recovery_search, harness.published),
                recovery_context=harness.recovery_context,
            )

        denied = await issue(head, invalid, harness.precreate_context)
        posts = harness.server.posts
        await database.close()
        restored = Database(database.settings)
        retried_head = ObservingReader(harness.provider, restored)
        try:
            before = await _observation(restored, seeded)
            created = await issue(retried_head, dispatch, harness.create_context)
            with pytest.raises(DraftChangeRequestConflict):
                await issue(retried_head, dispatch, harness.create_context)
            after = await _observation(restored, seeded)
        finally:
            await restored.close()

        assert denied.status == "refused"
        assert denied.reason == "vcs_binding_mismatch"
        assert denied.error_class == ErrorClass.CONFIG_ERROR
        assert before.draft_action is not None
        assert before.draft_action.status == "refused"
        assert before.draft_action.reason == "precreate_unresolved"
        assert before.draft_action.error_class == ErrorClass.CONFIG_ERROR
        assert not before.draft_action.create_attempted
        assert posts == 0
        assert created.status == "created"
        assert after.draft_action is not None
        assert after.draft_action.status == "created"
        assert after.draft_action.intent_digest == before.draft_action.intent_digest
        assert head.in_flight_during_call == retried_head.in_flight_during_call == [0]
        assert harness.server.cases[scenario].counts() == (1, 1)
        assert "recovery" not in harness.server.cases[scenario].repository_reads


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_ambiguous_grant_error_or_old_refusal_cannot_repeat_creation(
    database: Database, tmp_path: Path, legacy: bool
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        requests = FakeChangeRequests(
            create_error=KoraProtocolError("vcs_binding_mismatch", "invalid", False, {})
        )
        outcome = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            FakeHeadReader(),
            requests,
            dispatch,
            harness.context,
            harness.create_context,
        )
        observation = await _observation(database, seeded)
        if legacy:
            document = observation.model_dump(mode="json")
            document["draft_action"].update(
                status="refused", error_class="config_error", create_attempted=False
            )
            async with database.transaction() as writer:
                await writer.execute(update(wait).values(observation=document))
        await database.close()
        restored = Database(database.settings)

        try:
            if legacy:
                with pytest.raises(DraftChangeRequestConflict):
                    await _retry_from_history(restored, seeded, harness)
            else:
                retry = await _retry_from_history(restored, seeded, harness)
                assert retry.status == "unknown"
        finally:
            await restored.close()

        assert outcome.status == "unknown"
        assert outcome.reason == "vcs_error"
        assert observation.draft_action is not None
        assert observation.draft_action.create_attempted
        assert requests.create_calls == [dispatch]
        assert harness.server.posts == 0
        if legacy:
            assert not harness.server.cases
        else:
            assert harness.server.cases[ChangeRequestCase.CREATE].repository_reads == [
                "recovery"
            ]


@pytest.mark.asyncio
async def test_precreate_timeout_allows_retry_after_fresh_checks(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        precreate = _search_for(harness.precreate_search, harness.published)
        head = FakeHeadReader()
        timed_out = FakeChangeRequests(lookup_error=TimeoutError())

        first = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            head,
            timed_out,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate,
            precreate_context=harness.precreate_context,
        )
        before = await _observation(database, seeded)
        second = await dispatch_draft_change_request(
            database,
            seeded.scope.namespace_id,
            seeded.approval_id,
            head,
            harness.provider,
            dispatch,
            harness.context,
            harness.create_context,
            precreate_search=precreate,
            precreate_context=harness.precreate_context,
        )
        after = await _observation(database, seeded)

        assert first.status == "unknown"
        assert before.draft_action is not None
        assert before.draft_action.reason == "precreate_timeout"
        assert not before.draft_action.create_attempted
        assert timed_out.lookup_calls == [precreate]
        assert timed_out.create_calls == []
        assert head.calls == 2
        assert second.status == "created"
        assert after.draft_action is not None
        assert after.draft_action.status == "created"
        assert harness.server.cases[scenario].counts() == (1, 1)
        assert harness.server.cases[scenario].list_reads == 1


async def _retry_from_history(
    database: Database, seeded: SeededApproval, harness: Harness
) -> DraftChangeRequestOutcome:
    return await dispatch_draft_change_request(
        database,
        seeded.scope.namespace_id,
        seeded.approval_id,
        harness.provider,
        harness.provider,
        _dispatch_for(harness.case, harness.published),
        harness.context,
        harness.create_context,
        recovery_search=_search_for(harness.recovery_search, harness.published),
        recovery_context=harness.recovery_context,
    )


@pytest.mark.asyncio
async def test_cancellation_at_marker_commit_releases_only_the_saved_marker(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        engine = database.writer_engine.sync_engine
        marker_writer: Connection | None = None
        commits = 0

        def record_update(
            connection: Connection, cursor: object, statement: str, *args: object
        ) -> None:
            nonlocal marker_writer
            if statement.startswith("UPDATE wait SET") and "observation=" in statement:
                marker_writer = connection

        def cancel_at_commit(connection: Connection) -> None:
            nonlocal commits
            if connection is marker_writer:
                commits += 1
                if commits == 1:
                    creator.cancel("marker commit")

        event.listen(engine, "after_cursor_execute", record_update)
        event.listen(engine, "commit", cancel_at_commit)

        try:
            creator = asyncio.create_task(
                dispatch_draft_change_request(
                    database,
                    seeded.scope.namespace_id,
                    seeded.approval_id,
                    harness.provider,
                    harness.provider,
                    dispatch,
                    harness.context,
                    harness.create_context,
                )
            )
            with pytest.raises(asyncio.CancelledError, match="marker commit"):
                await creator
        finally:
            event.remove(engine, "after_cursor_execute", record_update)
            event.remove(engine, "commit", cancel_at_commit)
        units = database.units_in_flight()
        await database.close()
        restored = Database(database.settings)
        try:
            before = await _observation(restored, seeded)
            first = await _retry_from_history(restored, seeded, harness)
            second = await _retry_from_history(restored, seeded, harness)
            after = await _observation(restored, seeded)
        finally:
            await restored.close()

        assert commits == 2
        assert units == 0
        assert before.draft_action is not None
        assert before.draft_action.status == "unknown"
        assert before.draft_action.create_attempted
        assert not before.draft_action.create_in_progress
        assert first.status == second.status == "unknown"
        assert before == after
        assert harness.server.posts == 0
        assert harness.server.cases[scenario].list_reads == 2


@pytest.mark.asyncio
async def test_cancellation_waits_for_final_save_after_provider_acknowledgement(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _github_harness(tmp_path, scenario) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        acknowledged = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()

        class PausedResponse(FakeChangeRequests):
            async def create_change_request(
                self, request: ChangeRequestDispatch, ctx: ProtocolContext
            ) -> ChangeRequestResult:
                result = await harness.provider.create_change_request(request, ctx)
                acknowledged.set()
                await release.wait()
                return result

        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            creator = tasks.create_task(
                dispatch_draft_change_request(
                    database,
                    seeded.scope.namespace_id,
                    seeded.approval_id,
                    harness.provider,
                    PausedResponse(),
                    dispatch,
                    harness.context,
                    harness.create_context,
                )
            )
            await acknowledged.wait()
            async with database.transaction() as writer:
                await writer.execute(select(1))
                await TransitionLocks(writer).acquire_run(seeded.run_id)
                release.set()
                await until(lambda: database.units_in_flight() == 2)
                creator.cancel("final save")
                asyncio.get_running_loop().call_soon(cancelled.set)
                await cancelled.wait()
                still_saving = not creator.done()
                creator.cancel("repeated cancellation")
            with pytest.raises(asyncio.CancelledError, match="final save"):
                await creator
        units = database.units_in_flight()
        await database.close()
        restored = Database(database.settings)
        try:
            saved = await _observation(restored, seeded)
            with pytest.raises(DraftChangeRequestConflict, match="already settled"):
                await _retry_from_history(restored, seeded, harness)
            after = await _observation(restored, seeded)
        finally:
            await restored.close()

        assert still_saving
        assert units == 0
        assert saved.draft_action is not None
        assert not saved.draft_action.create_in_progress
        assert saved.draft_action.status == "created"
        assert saved.draft_action.acknowledged_create
        assert saved.draft_action.number == NUMBER
        assert saved == after
        assert harness.server.cases[scenario].counts() == (1, 1)
        assert harness.server.cases[scenario].list_reads == 0


@pytest.mark.asyncio
async def test_cancelled_contender_cannot_release_an_identical_live_marker(
    database: Database, tmp_path: Path
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        context = replace(harness.context, clock=AuthorityClock())
        reading, resume_head = asyncio.Event(), asyncio.Event()
        creating, resume_create = asyncio.Event(), asyncio.Event()
        stale = FakeHeadReader(started=reading, release=resume_head)
        fact = _draft_fact(
            dispatch.call.intent.repository_id,
            harness.published.head,
            harness.published.base,
        )
        requests = FakeChangeRequests(
            create_started=creating,
            create_release=resume_create,
            create_result=ChangeRequestResult("created", (fact.identity,), fact, True),
        )

        async def issue(reader: FakeHeadReader) -> DraftChangeRequestOutcome:
            return await dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                reader,
                requests,
                dispatch,
                context,
                harness.create_context,
            )

        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            contender = tasks.create_task(issue(stale))
            await reading.wait()
            creator = tasks.create_task(issue(FakeHeadReader()))
            await creating.wait()
            owned = await _observation(database, seeded)
            async with database.transaction() as writer:
                await writer.execute(select(1))
                await TransitionLocks(writer).acquire_run(seeded.run_id)
                resume_head.set()
                await until(lambda: database.units_in_flight() == 2)
                contender.cancel("contender")
            with pytest.raises(asyncio.CancelledError, match="contender"):
                await contender
            during = await _observation(database, seeded)
            resume_create.set()
            result = await creator
        saved = await _observation(database, seeded)

        assert owned.draft_action is not None
        assert owned.draft_action.create_in_progress
        assert owned == during
        assert result.status == "created"
        assert saved.draft_action is not None
        assert saved.draft_action.status == "created"
        assert requests.create_calls == [dispatch]
        assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["form", "gates", "target", "during_check", "during_legacy_check", "during_target"],
)
async def test_dispatch_rechecks_the_reviewed_facts_before_creating_a_draft(
    database: Database, tmp_path: Path, change: str
) -> None:
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        seeded = await _seed_approved(database, harness.published)
        dispatch = _dispatch_for(harness.case, harness.published)
        selector = approval_request.c.id == seeded.approval_id
        while_checking = change.startswith("during_")
        async with database.transaction() as writer:
            record = await read_bound_approval(
                writer, seeded.scope.namespace_id, seeded.approval_id
            )
            assert record is not None
            response = {
                "version": 2,
                "decision": "approve",
                "revision": record.revision,
            }
            if change in ("gates", "during_legacy_check"):
                response = APPROVED_RESPONSE
            if change == "gates":
                await writer.execute(
                    update(approval_request)
                    .where(selector)
                    .values(bound_digests={"checks": "b" * 64})
                )
            await writer.execute(
                update(approval_request).where(selector).values(response=response)
            )

        async def edit_evidence() -> None:
            async with database.transaction() as writer:
                if change in ("target", "during_target"):
                    observation = PendingHeadObservation.model_validate(
                        await writer.scalar(select(wait.c.observation))
                    ).model_dump(mode="json")
                    observation["current"]["ref"]["branch"] = "other"
                    await writer.execute(update(wait).values(observation=observation))
                    return
                await writer.execute(
                    update(approval_request)
                    .where(selector)
                    .values(form={"question": "Different action"})
                )

        class Reader(FakeHeadReader):
            async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
                if while_checking:
                    await edit_evidence()
                return await super().head_sha(ref, ctx)

        head = Reader()
        if change in ("form", "target"):
            await edit_evidence()

        async def issue() -> DraftChangeRequestOutcome:
            return await dispatch_draft_change_request(
                database,
                seeded.scope.namespace_id,
                seeded.approval_id,
                head,
                harness.provider,
                dispatch,
                harness.context,
                harness.create_context,
            )

        if while_checking:
            with pytest.raises(DraftChangeRequestConflict):
                await issue()
        else:
            result = await issue()
            assert result.status == "refused"
            if change == "target":
                assert result.reason == "approval_response_invalid"
        saved = await _observation(database, seeded)

        assert head.calls == (1 if while_checking else 0)
        assert harness.server.posts == 0
        assert saved.draft_action is None


@pytest.mark.asyncio
async def test_telegram_cannot_answer_bound_inbox_or_publish(
    database: Database, tmp_path: Path
) -> None:
    case = await waiting(database)
    with _github_harness(tmp_path, ChangeRequestCase.CREATE) as harness:
        async with database.transaction() as writer:
            context = await expiry_context(writer, case.run, False)
            seed = Seeder(writer)
            node = await seed.node(case.run.run_id, "approve_draft_pr")
            artifact = seed.new_id()
            await writer.execute(
                artifact_version.insert().values(
                    id=artifact,
                    run_id=case.run.run_id,
                    node_instance_id=node,
                    output_name="patch",
                    type_name="VcsRef",
                    contract_digest=DIGEST,
                    validation_result={"outcome": "valid"},
                    digest_selection=[""],
                    digest=DIGEST,
                    size=16,
                    inline={},
                    payload_digest=DIGEST,
                    status="published",
                    payload_state="present",
                    **seed.stamps(),
                )
            )
            approval = await open_bound_approval(
                context,
                BoundApprovalSpec(
                    node_id=node,
                    node_path="approve_draft_pr",
                    context_artifact_version_id=artifact,
                    bound_commit_sha=harness.published.head,
                    gate_digests={"checks": DIGEST},
                    target_ref=_published_ref(harness.published),
                    form=JsonObjectField({"version": 2, "question": "Approve?"}),
                    wake_at=START + timedelta(hours=1),
                ),
            )
        message = case.delivery.model_copy(
            update={"payload": JsonObjectField({"answer": "approve"})}
        )

        accepted = await case.send(database, message)
        async with database.transaction() as writer:
            attempted = await activate_wait_event(
                await expiry_context(writer, case.run, False), approval.wait_id
            )
        outcome = await dispatch_draft_change_request(
            database,
            case.run.scope.namespace_id,
            approval.approval_id,
            harness.provider,
            harness.provider,
            _dispatch_for(harness.case, harness.published),
            harness.context,
            harness.create_context,
        )
        async with database.read_transaction() as reader:
            inbox = (await reader.execute(select(approval_request))).one()
            timer = (
                await reader.execute(select(wait).where(wait.c.id == approval.wait_id))
            ).one()

        assert accepted
        assert not attempted
        assert timer.kind == WAIT_KIND_APPROVAL
        assert timer.status == "open"
        assert inbox.status == "pending"
        assert inbox.response is None
        assert inbox.approver is None
        assert outcome.status == "refused"
        assert outcome.reason == "approval_not_approved"
        assert harness.server.posts == 0

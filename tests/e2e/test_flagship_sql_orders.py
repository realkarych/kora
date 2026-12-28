import json
import subprocess
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal, cast

import jsonschema
import pytest
from httpx import ASGITransport, AsyncClient
from mcp import types
from mcp.server import ServerRequestContext
from sqlalchemy import select

from examples.sql_orders.compare import Query
from kora.api.action_status import RunActionsRoute
from kora.api.application import create_application
from kora.api.bound_inbox import BoundInboxRoutes
from kora.api.exchange import ApiExchange
from kora.api.installed_worker import installed_worker_profile
from kora.client import ApiError, KoraClient
from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, context_for, utc_now
from kora.conformance.github import (
    ChangeRequestCounts,
    ChangeRequestExercise,
    call_context,
)
from kora.conformance.vcs import (
    Kept,
    VcsBinding,
    authorization,
    grant,
    pinned,
)
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.pending_head_discovery import PendingHeadSweep
from kora.db.tables import (
    api_token,
    approval_request,
    artifact_version,
    node_instance,
    run,
    wait,
)
from kora.engine.bound_approval import (
    BoundApprovalSpec,
    HeadReader,
    OpenedBoundApproval,
    PendingHeadObservation,
    open_bound_approval,
    read_bound_approval,
)
from kora.engine.draft_change_request import (
    DraftChangeRequestOutcome,
    dispatch_draft_change_request,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import TransitionLocks
from kora.executor.authorization import TrustedBinding
from kora.executor.entry import CheckoutResult, PublishPermit
from kora.executor.launcher import ProcessLauncher
from kora.executor.steps import Areas
from kora.graph import CompiledGraph, compile_graph
from kora.ir import PrincipalRef
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObjectField
from kora.ir.vcs_ref import VcsRef
from kora.mcp.operating import OperatingTools
from kora.models.action_status import ExternalActionItem
from kora.models.inbox import BoundInboxPage, BoundInboxReceipt, BoundInboxReview
from kora.observability import Level, LoggingSettings
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.runtime.local.publication import (
    COMPONENT as PUBLICATION_COMPONENT,
)
from kora.plugins.runtime.local.publication import (
    LocalPublication,
    PublicationServices,
    PublicationState,
)
from kora.plugins.vcs.git import GitVcs, create_provider
from kora.plugins.vcs.git.github_model import GitHubConfiguration
from kora.protocols.common import ProtocolContext
from kora.protocols.inbox import BoundInboxAnswer
from kora.protocols.secret_value import SecretScope
from kora.protocols.vcs import (
    ChangeRequestDispatch,
    ChangeRequestSearch,
    CheckoutRequest,
    PublishRequest,
    WorkspaceRef,
)
from kora.scheduler.pending_head import ObservationCreditPool, PendingHeadObserver
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.api.support import RequestIds, lifespan
from tests.db.seed import DIGEST, START, FakeClock, Seeder, fixed_randomness
from tests.engine.promotion_support import READ_LIMITS
from tests.fixtures.provider_tooling.src.kora_tooling_fixture.github_exercises import (
    exercise_for,
)
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.vcs.git_support import (
    COMMIT_MESSAGE,
    ManualClock,
    git,
    write,
)
from tests.support.configured_conformance import vcs_configuration
from tests.support.github_host import (
    ALT_BRANCH,
    BASE_BRANCH,
    CREDENTIAL_MARKER,
    HEAD_BRANCH,
    HOST_TEXT_MARKER,
    NUMBER,
    REPOSITORY_ID,
    WEB_RESOURCE,
    ChangeRequestCase,
    GitHubState,
    PublishedGit,
    PullRequest,
    github_host,
    host_configuration,
)
from tests.support.https_fixture import create_authority

ROOT = Path(__file__).resolve().parents[2]
GRAPH_PATH = ROOT / "examples/sql_orders/graph.py"
COMPARE_SCRIPT = ROOT / "examples/sql_orders/compare.py"
IR_SCHEMA = ROOT / "knowledge/specs/ir.schema.json"
SQL_FILE = "orders.sql"
REPO_NAME = "fixture-code-host"
JOIN_BRANCH = "kora/sql-orders/cand-join"
BASE_URL = "http://127.0.0.1"
REVIEWER_CREDENTIAL = "kora_e2e_reviewer_" + "r" * 24

SINGLE_SQL_JSON = """
import runpy
import sys

report_json = runpy.run_path(sys.argv[1])["report_json"]
with open(sys.argv[2], "rb") as sql_file:
    raise SystemExit(report_json(sql_file.read(4096)))
"""


class _TrackingHeadReader:
    def __init__(self, inner: HeadReader, database: Database) -> None:
        self.inner = inner
        self.database = database
        self.calls = 0
        self.in_flight_db: list[int] = []

    async def head_sha(self, ref: VcsRef, ctx: ProtocolContext) -> str:
        self.calls += 1
        self.in_flight_db.append(self.database.units_in_flight())
        return await self.inner.head_sha(ref, ctx)


@dataclass(frozen=True, slots=True)
class _CandidatePublication:
    name: str
    ref: VcsRef
    publication: LocalPublication
    areas: Areas
    report_bytes: bytes
    report_code: int
    report_data: dict[str, object]


@dataclass(frozen=True, slots=True)
class _FlagshipEnv:
    root: Path
    home: Path
    remote: Path
    seed: Path
    base: str
    alternate: str
    binding: dict[str, object]
    provider: GitVcs
    capture: Capture
    context: ProtocolContext
    clock: ManualClock
    host_state: GitHubState
    scenario: ChangeRequestCase
    scopes: ExitStack

    def exercise(self, head_commit: str) -> ChangeRequestExercise:
        def counts() -> ChangeRequestCounts:
            return ChangeRequestCounts(*self.host_state.cases[self.scenario].counts())

        def scope() -> SecretScope:
            registered = SecretScope(self.capture.diagnostics)
            self.scopes.callback(registered.release)
            return registered

        return exercise_for(
            self.context,
            GitHubConfiguration.model_validate(self.binding),
            head_commit,
            self.base,
            self.scenario.value,
            counts,
            scope,
        )

    def precreate_for(
        self, case: ChangeRequestExercise, ref: VcsRef
    ) -> tuple[ChangeRequestSearch, ProtocolContext]:
        search = ChangeRequestSearch(case.precreate, "precreate")
        intent = replace(search.call.intent, published=ref)
        call = replace(search.call, intent=intent)
        return replace(search, call=call), call_context(self.context, case.precreate)

    def dispatch_for(
        self, case: ChangeRequestExercise, ref: VcsRef
    ) -> tuple[ChangeRequestDispatch, ProtocolContext]:
        intent = replace(case.dispatch.call.intent, published=ref)
        call = replace(case.dispatch.call, intent=intent)
        return replace(case.dispatch, call=call, draft=True), call_context(
            self.context, case.dispatch.call
        )

    def recovery_for(
        self, case: ChangeRequestExercise, ref: VcsRef
    ) -> tuple[ChangeRequestSearch, ProtocolContext]:
        search = ChangeRequestSearch(case.recovery, "historical")
        intent = replace(search.call.intent, published=ref)
        call = replace(search.call, intent=intent)
        return replace(search, call=call), call_context(self.context, case.recovery)


@dataclass(frozen=True, slots=True)
class _ApprovalCase:
    scope: GraphResourceScope
    run_id: str
    node_id: str
    wait_id: str
    approval_id: str
    bound_commit_sha: str
    gate_digests: dict[str, str]
    clock: FakeClock
    identifiers: IdentifierGenerator
    opened: OpenedBoundApproval


@dataclass(frozen=True, slots=True)
class _ApiBundle:
    app: ApiExchange
    clock: AuthorityClock
    reader: _TrackingHeadReader


def _seed_sql_remote(root: Path) -> tuple[Path, Path, Path, str, str]:
    home = root / "home"
    home.mkdir(mode=0o700)
    remote = root / "remote.git"
    seed = root / "seed"
    git(home, "init", "-q", "--bare", str(remote))
    git(home, "init", "-q", str(seed))
    write(seed, {SQL_FILE: Query.ORIGINAL.value})
    git(home, "add", SQL_FILE, cwd=seed)
    git(home, "commit", "-q", "-m", "baseline orders query", cwd=seed)
    git(home, "push", "-q", str(remote), f"HEAD:refs/heads/{BASE_BRANCH}", cwd=seed)
    base = git(home, "rev-parse", "HEAD", cwd=seed)
    write(seed, {SQL_FILE: Query.ORIGINAL.value + "\n"})
    git(home, "add", SQL_FILE, cwd=seed)
    git(home, "commit", "-q", "-m", "alternate head", cwd=seed)
    git(home, "push", "-q", str(remote), f"HEAD:refs/heads/{ALT_BRANCH}", cwd=seed)
    alternate = git(home, "rev-parse", "HEAD", cwd=seed)
    git(home, "reset", "-q", "--hard", base, cwd=seed)
    return home, remote, seed, base, alternate


@contextmanager
def _flagship_env(root: Path, scenario: ChangeRequestCase) -> Generator[_FlagshipEnv]:
    resolved = root.resolve()
    home, remote, seed, base, alternate = _seed_sql_remote(resolved)
    tls = resolved / "tls"
    tls.mkdir(mode=0o700)
    authority = create_authority(tls)
    published = PublishedGit(resolved, base, base, alternate)
    host_state = GitHubState(published)
    settings = LoggingSettings(component_levels={CONFORMANCE_COMPONENT: Level.DEBUG})
    with (
        github_host(host_state, tls / "server.pem") as host,
        captured(
            CONFORMANCE_COMPONENT, settings, "flagship-sql-orders-e2e", utc_now
        ) as capture,
        ExitStack() as scopes,
    ):
        binding = host_configuration(host.origin, authority.bundle)
        configuration = vcs_configuration(resolved)
        remotes = configuration["remotes"]
        assert isinstance(remotes, dict)
        local_remote = remotes["local"]
        assert isinstance(local_remote, dict)
        configuration["remotes"] = {REPO_NAME: {**local_remote, "path": str(remote)}}
        configuration["change_requests"] = binding
        provider = create_provider(configuration)
        context = context_for(capture)
        yield _FlagshipEnv(
            root=resolved,
            home=home,
            remote=remote,
            seed=seed,
            base=base,
            alternate=alternate,
            binding=dict(binding),
            provider=provider,
            capture=capture,
            context=context,
            clock=ManualClock(),
            host_state=host_state,
            scenario=scenario,
            scopes=scopes,
        )


def _areas_for(root: Path, name: str) -> Areas:
    base = root / "work" / name
    for part in ("control", "publication"):
        (base / part).mkdir(parents=True)
    return Areas(base / "candidate", base / "control", base / "publication")


def _binding_for(env: _FlagshipEnv) -> VcsBinding:
    remote = env.provider.remotes[REPO_NAME]
    return VcsBinding(
        TrustedBinding(
            binding="fixture-binding",
            binding_revision=1,
            credential_mode="local_credential_free",
            principal=remote.principal,
        )
    )


def _make_workspace(attempt_id: str, root: str, result: CheckoutResult) -> WorkspaceRef:
    return WorkspaceRef(
        attempt_id=attempt_id,
        root=root,
        repo=REPO_NAME,
        commit=result.commit,
        base_commit=result.base_commit,
        branch=result.branch,
    )


def _run_compare_json(
    cwd: Path, sql_path: Path | None = None
) -> tuple[int, bytes, dict[str, object]]:
    command = (
        [sys.executable, "-I", "-Werror", str(COMPARE_SCRIPT), "--json"]
        if sql_path is None
        else [
            sys.executable,
            "-I",
            "-Werror",
            "-c",
            SINGLE_SQL_JSON,
            str(COMPARE_SCRIPT),
            str(sql_path),
        ]
    )
    completed = subprocess.run(
        command,
        cwd=cwd,
        env={},
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert completed.stderr == b""
    parsed: object = json.loads(completed.stdout.decode("utf-8"))
    assert isinstance(parsed, dict)
    return completed.returncode, completed.stdout, cast("dict[str, object]", parsed)


def _run_select_cli(
    cwd: Path, candidates: list[object]
) -> tuple[int, bytes, dict[str, object]]:
    completed = subprocess.run(
        [sys.executable, "-I", "-Werror", str(COMPARE_SCRIPT), "--select"],
        cwd=cwd,
        env={},
        input=json.dumps(candidates).encode("utf-8"),
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert completed.stderr == b""
    parsed: object = json.loads(completed.stdout.decode("utf-8"))
    assert isinstance(parsed, dict)
    return completed.returncode, completed.stdout, cast("dict[str, object]", parsed)


async def _publish_candidate(
    env: _FlagshipEnv,
    *,
    name: str,
    branch: str,
    sql: str,
) -> _CandidatePublication:
    areas = _areas_for(env.root, name)
    assert areas.candidate is not None
    assert areas.publication is not None
    services = PublicationServices(
        tools=env.provider.tools,
        destinations=env.provider,
        sources=env.provider,
        heads=env.provider,
    )
    launcher = ProcessLauncher()
    executor = services.executor(launcher)
    publication = LocalPublication(
        services,
        launcher,
        env.clock,
        env.capture.diagnostics.logger(PUBLICATION_COMPONENT),
    )
    attempt_id = f"attempt-{name}"
    checkout_req = CheckoutRequest(
        repo=REPO_NAME,
        rev=env.base,
        root=str(areas.candidate),
        attempt_id=attempt_id,
        branch=f"work-{name}",
    )
    checkout_plan = await env.provider.checkout_plan(checkout_req, env.context)
    checked_out = await executor.prepare_workspace(
        checkout_plan, checkout_req, areas, (), True, env.context
    )
    sql_path = areas.candidate / SQL_FILE
    sql_path.write_text(sql, encoding="utf-8")
    code, raw_report, report_data = _run_compare_json(env.root, sql_path)
    plan_req = PublishRequest(
        repo=REPO_NAME,
        root=str(areas.candidate),
        attempt_id=attempt_id,
        branch=branch,
        commit_message=COMMIT_MESSAGE,
    )
    plan = await env.provider.publish_plan(plan_req, env.context)
    workspace = _make_workspace(attempt_id, str(areas.candidate), checked_out)
    pin = pinned(_binding_for(env)).model_copy(update={"attempt_id": attempt_id})
    prepared = await publication.prepare(
        plan, workspace, pin, areas, Kept(), env.context
    )
    outcome = await publication.publish(
        prepared,
        plan,
        authorization(prepared),
        grant(),
        PublishPermit(prepared.publication.operation_id),
        env.context,
    )
    assert outcome.state == "pushed"
    assert outcome.ref is not None
    cleaned = await publication.cleanup()
    assert cleaned is True
    assert list(areas.publication.iterdir()) == []
    assert publication.state is PublicationState.PUBLISHED
    return _CandidatePublication(
        name=name,
        ref=outcome.ref,
        publication=publication,
        areas=areas,
        report_bytes=raw_report,
        report_code=code,
        report_data=report_data,
    )


def _single_candidate(report_data: dict[str, object]) -> dict[str, object]:
    candidates = report_data["candidates"]
    assert isinstance(candidates, list)
    items = cast("list[object]", candidates)
    assert len(items) == 1
    candidate = items[0]
    assert isinstance(candidate, dict)
    return cast("dict[str, object]", candidate)


async def _publish_and_select(
    env: _FlagshipEnv,
) -> tuple[
    _CandidatePublication,
    _CandidatePublication,
    bytes,
    dict[str, object],
    dict[str, str],
]:
    joined = await _publish_candidate(
        env,
        name="cand_join",
        branch=JOIN_BRANCH,
        sql=Query.NEW_JOIN.value,
    )
    filtered = await _publish_candidate(
        env,
        name="cand_filter",
        branch=HEAD_BRANCH,
        sql=Query.EARLIER_FILTER.value,
    )
    join_record = _single_candidate(joined.report_data)
    filter_record = _single_candidate(filtered.report_data)
    forward_code, forward_bytes, forward_data = _run_select_cli(
        env.root, [join_record, filter_record]
    )
    reverse_code, reverse_bytes, reverse_data = _run_select_cli(
        env.root, [filter_record, join_record]
    )
    assert forward_code == reverse_code == 0
    assert forward_data["winner"] == reverse_data["winner"]
    assert len(forward_bytes) > 0
    assert len(reverse_bytes) > 0
    gate_digests = {
        "bench_join": sha256(joined.report_bytes).hexdigest(),
        "bench_filter": sha256(filtered.report_bytes).hexdigest(),
        "select_winner": sha256(forward_bytes).hexdigest(),
    }
    return joined, filtered, forward_bytes, forward_data, gate_digests


async def _seed_and_open_approval(
    database: Database,
    winner_ref: VcsRef,
    gate_digests: dict[str, str],
    *,
    random_seed: int = 23,
) -> _ApprovalCase:
    clock = FakeClock(START)
    identifiers = IdentifierGenerator(clock.now, fixed_randomness(random_seed))
    async with database.transaction() as writer:
        seed = Seeder(writer, clock, identifiers)
        namespace_id = await seed.namespace("default")
        graph_id = await seed.graph(namespace_id)
        version_id = await seed.graph_version(graph_id)
        run_id = await seed.run(
            namespace_id, graph_id, version_id, needs_scheduling=False
        )
        node_id = await seed.node(run_id, "approve", status="pending")
        artifact_id = seed.new_id()
        await writer.execute(
            artifact_version.insert().values(
                id=artifact_id,
                run_id=run_id,
                node_instance_id=node_id,
                attempt_id=None,
                output_name="change",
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
            api_token.insert().values(
                id=seed.new_id(),
                kind="user",
                digest=sha256(REVIEWER_CREDENTIAL.encode("utf-8")).hexdigest(),
                owner="reviewer",
                namespaces=[{"namespace_id": namespace_id, "transcripts": True}],
                approve=True,
                platform=False,
                runtime=None,
                expires_at=None,
                **seed.stamps(),
            )
        )
        locks = TransitionLocks(writer)
        await locks.acquire_run(run_id, wait=True)
        scope = GraphResourceScope(namespace_id, graph_id, version_id)
        expiry_context = ExpiryContext(
            writer,
            locks,
            scope,
            run_id,
            clock.now,
            identifiers,
            READ_LIMITS,
            1_000_000,
        )
        spec = BoundApprovalSpec(
            node_id=node_id,
            node_path="approve",
            context_artifact_version_id=artifact_id,
            bound_commit_sha=winner_ref.commit,
            gate_digests=gate_digests,
            target_ref=winner_ref,
            form=JsonObjectField(
                {"version": 2, "question": "Approve winning SQL patch?"}
            ),
            channel="vcs",
            wake_at=START + timedelta(hours=1),
        )
        opened = await open_bound_approval(expiry_context, spec)
    return _ApprovalCase(
        scope=scope,
        run_id=run_id,
        node_id=node_id,
        wait_id=opened.wait_id,
        approval_id=opened.approval_id,
        bound_commit_sha=winner_ref.commit,
        gate_digests=gate_digests,
        clock=clock,
        identifiers=identifiers,
        opened=opened,
    )


def _build_api(
    database: Database,
    approval: _ApprovalCase,
    env: _FlagshipEnv,
) -> _ApiBundle:
    clock = AuthorityClock(approval.clock.moment)
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    tracker = _TrackingHeadReader(env.provider, database)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        env.capture.diagnostics,
        clock,
        RequestIds(),
        run_actions=RunActionsRoute(database, clock),
        bound_inbox=BoundInboxRoutes(
            database=database,
            clock=clock,
            identifiers=approval.identifiers,
            limits=profile.limits,
            vcs=tracker,
            vcs_context=lambda: env.context,
        ),
    )
    return _ApiBundle(app=app, clock=clock, reader=tracker)


async def _read_action(
    database: Database, approval: _ApprovalCase, env: _FlagshipEnv
) -> ExternalActionItem:
    api = _build_api(database, approval, env)
    async with (
        lifespan(api.app),
        KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=api.app) as client,
    ):
        page = await client.list_run_actions("default", "run_" + approval.run_id)
        detail = await client.get_bound_inbox_item("default", approval.approval_id)
    assert BoundInboxReview.model_validate(detail.document).item.status == "approved"
    assert "intent_digest" not in str(page.document)
    assert CREDENTIAL_MARKER not in str(page.document)
    assert HOST_TEXT_MARKER not in str(page.document)
    (item,) = page.response.items
    assert isinstance(item, ExternalActionItem)
    return item


def _github_dispatch_ref(published: VcsRef) -> VcsRef:
    assert published.pushed_by.kind == "local_service"
    return published.model_copy(
        update={
            "pushed_by": PrincipalRef(
                provider_instance=published.pushed_by.provider_instance,
                stable_id=published.pushed_by.stable_id,
                kind="user",
                display_name=published.pushed_by.display_name,
            )
        }
    )


def _move_remote_head(env: _FlagshipEnv, expected_commit: str) -> str:
    write(env.seed, {SQL_FILE: Query.EARLIER_FILTER.value + "\n"})
    git(env.home, "add", SQL_FILE, cwd=env.seed)
    git(env.home, "commit", "-q", "-m", "late competing change", cwd=env.seed)
    moved_sha = git(env.home, "rev-parse", "HEAD", cwd=env.seed)
    git(
        env.home,
        "push",
        "-q",
        "-f",
        str(env.remote),
        f"{moved_sha}:refs/heads/{HEAD_BRANCH}",
        cwd=env.seed,
    )
    assert moved_sha != expected_commit
    return moved_sha


def _finished_events(capture: Capture) -> list[dict[str, object]]:
    return [
        event
        for event in capture.finish()
        if event.get("event") == "engine.draft_change_request.finished"
    ]


def test_flagship_sql_orders_graph_compiles_and_validates_schema() -> None:
    schema = json.loads(IR_SCHEMA.read_text(encoding="utf-8"))
    compiled = compile_graph(GRAPH_PATH)
    assert isinstance(compiled, CompiledGraph)
    document = GraphDocument.model_validate(compiled.document)

    jsonschema.validate(compiled.document, schema)
    disabled = check_deployment_document(
        document,
        DeploymentSelection("claude", UNENFORCED, reads_heads=False),
        DEFAULT_POLICY,
    )
    enabled = check_deployment_document(
        document,
        DeploymentSelection("claude", UNENFORCED, reads_heads=True),
        DEFAULT_POLICY,
    )

    disabled_binds = (
        "IR028",
        ("graph", "nodes", "approve", "config", "binds"),
    )
    disabled_findings = {
        (error.code, error.path) for error in disabled.diagnostics.errors
    }
    enabled_findings = {
        (error.code, error.path) for error in enabled.diagnostics.errors
    }
    assert disabled_binds in disabled_findings
    assert disabled_binds not in enabled_findings
    assert not disabled.deployable
    assert not enabled.deployable
    assert (
        "IR028",
        ("graph", "nodes", "approve", "config", "channel"),
    ) in enabled_findings


@pytest.mark.asyncio
async def test_flagship_sql_orders_happy_path_publish_select_approve_and_draft_pr(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _flagship_env(tmp_path, scenario) as env:
        full_code, _, full_report = _run_compare_json(env.root)
        joined, filtered, _, selected_data, gate_digests = await _publish_and_select(
            env
        )
        github_ref = _github_dispatch_ref(filtered.ref)
        approval = await _seed_and_open_approval(
            database, github_ref, gate_digests, random_seed=31
        )
        api = _build_api(database, approval, env)
        headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}
        mcp_ctx = cast("ServerRequestContext[object]", object())
        dispatch_reader = _TrackingHeadReader(env.provider, database)
        case = env.exercise(github_ref.commit)
        dispatch, create_context = env.dispatch_for(case, github_ref)
        precreate, precreate_context = env.precreate_for(case, github_ref)
        recovery, recovery_context = env.recovery_for(case, github_ref)

        async with (
            lifespan(api.app),
            AsyncClient(
                transport=ASGITransport(app=api.app),
                base_url=BASE_URL,
                trust_env=False,
            ) as http,
            KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=api.app) as client,
        ):
            tools = OperatingTools(client, env.capture.diagnostics)
            list_http = await http.get(
                "/api/v1/namespaces/default/inbox/bound", headers=headers
            )
            list_client = await client.list_bound_inbox("default")
            list_mcp = await tools.call_tool(
                mcp_ctx,
                types.CallToolRequestParams(
                    name="kora_bound_inbox", arguments={"namespace": "default"}
                ),
            )
            detail_http = await http.get(
                f"/api/v1/namespaces/default/inbox/bound/{approval.approval_id}",
                headers=headers,
            )
            detail_client = await client.get_bound_inbox_item(
                "default", approval.approval_id
            )
            review = BoundInboxReview.model_validate_json(detail_http.content)
            stale_mcp = await tools.call_tool(
                mcp_ctx,
                types.CallToolRequestParams(
                    name="kora_bound_respond",
                    arguments={
                        "namespace": "default",
                        "item": approval.approval_id,
                        "revision": "0" * 64,
                        "decision": "approve",
                    },
                ),
            )
            approve_mcp = await tools.call_tool(
                mcp_ctx,
                types.CallToolRequestParams(
                    name="kora_bound_respond",
                    arguments={
                        "namespace": "default",
                        "item": approval.approval_id,
                        "revision": review.revision,
                        "decision": "approve",
                        "comments": "Verified winning SQL benchmark",
                    },
                ),
            )
            pending = await client.list_run_actions("default", "run_" + approval.run_id)
        outcome = await dispatch_draft_change_request(
            database,
            approval.scope.namespace_id,
            approval.approval_id,
            dispatch_reader,
            env.provider,
            dispatch,
            env.context,
            create_context,
            precreate_search=precreate,
            precreate_context=precreate_context,
            recovery_search=recovery,
            recovery_context=recovery_context,
        )
        created = await _read_action(database, approval, env)
        events = _finished_events(env.capture)

        baseline = full_report["baseline"]
        assert isinstance(baseline, dict)
        full_candidates = full_report["candidates"]
        assert isinstance(full_candidates, list)
        full_items = cast("list[object]", full_candidates)
        assert full_code == 0
        assert baseline["bytes_read"] == 100
        assert [c["bytes_read"] for c in full_items if isinstance(c, dict)] == [
            54,
            72,
        ]
        assert joined.report_code == 1
        assert filtered.report_code == 0
        winner = selected_data["winner"]
        assert isinstance(winner, dict)
        assert winner["query"] == "EARLIER_FILTER"
        assert winner["bytes_read"] == 72
        assert winner["missing"] == 0
        assert winner["extra"] == 0
        assert winner["qualifies"] is True
        assert joined.ref.branch == JOIN_BRANCH
        assert filtered.ref.branch == HEAD_BRANCH
        assert filtered.ref.base_commit == env.base
        assert joined.ref.commit != filtered.ref.commit
        assert list_http.status_code == 200
        assert BoundInboxPage.model_validate_json(list_http.content).items[0].id == (
            approval.approval_id
        )
        assert list_client.document == list_http.json()
        assert list_mcp.structured_content == list_http.json()
        assert detail_http.status_code == 200
        assert detail_client.document == detail_http.json()
        assert stale_mcp.is_error is True
        assert stale_mcp.structured_content is not None
        assert stale_mcp.structured_content["error"]["code"] == "API006"
        assert approve_mcp.is_error is not True
        assert approve_mcp.structured_content is not None
        receipt = BoundInboxReceipt.model_validate(approve_mcp.structured_content)
        assert receipt == BoundInboxReceipt(
            id=approval.approval_id,
            decision="approve",
            status="approved",
            node_status="succeeded",
            bound_commit_sha=filtered.ref.commit,
            observed_head_sha=filtered.ref.commit,
        )
        assert api.reader.calls == 1
        assert api.reader.in_flight_db == [0]
        assert dispatch_reader.calls == 1
        assert dispatch_reader.in_flight_db == [0]
        (action,) = pending.response.items
        assert action.status == "pending_dispatch"
        assert action.approval_id == approval.approval_id
        assert action.node_instance_id == "node_" + approval.node_id
        assert action.step == "approve"
        assert action.bound_commit_sha == filtered.ref.commit
        assert action.confirmed_draft is None
        assert created.status == "created"
        assert created.confirmed_draft is True
        assert (
            created.observed_head_sha == created.bound_commit_sha == filtered.ref.commit
        )
        assert created.external_id == str(REPOSITORY_ID)
        assert created.number == NUMBER
        assert created.url == f"{WEB_RESOURCE}/pull/{NUMBER}"
        assert outcome.status == "created"
        assert outcome.reason == "draft_created"
        assert outcome.acknowledged_create is True
        assert outcome.reconciled is False
        assert outcome.bound_commit_sha == filtered.ref.commit
        assert outcome.observed_head_sha == filtered.ref.commit
        assert outcome.fact is not None
        assert outcome.fact.state == "open"
        assert outcome.fact.draft is True
        assert outcome.fact.head == filtered.ref.commit
        assert outcome.fact.base == env.base
        assert outcome.fact.identity.repository_id == str(REPOSITORY_ID)
        assert env.host_state.cases[scenario].posted_drafts == [True]
        assert env.host_state.cases[scenario].counts() == (1, 1)
        assert [
            (e.get("status"), e.get("reason"), e.get("draft_confirmed")) for e in events
        ] == [("created", "draft_created", True)]
        serialized = repr(outcome) + json.dumps(events)
        assert CREDENTIAL_MARKER not in serialized
        assert HOST_TEXT_MARKER not in serialized


@pytest.mark.asyncio
async def test_flagship_sql_orders_moved_candidate_respond_invalidates_and_blocks_pr(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _flagship_env(tmp_path, scenario) as env:
        _, filtered, _, _, gate_digests = await _publish_and_select(env)
        approval = await _seed_and_open_approval(
            database, filtered.ref, gate_digests, random_seed=37
        )
        api = _build_api(database, approval, env)
        headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}
        case = env.exercise(filtered.ref.commit)
        dispatch, create_context = env.dispatch_for(case, filtered.ref)
        moved_sha = _move_remote_head(env, filtered.ref.commit)

        async with (
            lifespan(api.app),
            AsyncClient(
                transport=ASGITransport(app=api.app),
                base_url=BASE_URL,
                trust_env=False,
            ) as http,
        ):
            detail = await http.get(
                f"/api/v1/namespaces/default/inbox/bound/{approval.approval_id}",
                headers=headers,
            )
            review = BoundInboxReview.model_validate_json(detail.content)
            answer = BoundInboxAnswer(revision=review.revision, decision="approve")
            respond = await http.post(
                f"/api/v1/namespaces/default/inbox/bound/{approval.approval_id}/respond",
                headers={**headers, "content-type": "application/json"},
                content=answer.model_dump_json(),
            )
        outcome = await dispatch_draft_change_request(
            database,
            approval.scope.namespace_id,
            approval.approval_id,
            env.provider,
            env.provider,
            dispatch,
            env.context,
            create_context,
        )
        async with database.read_transaction() as reader:
            req_row = (
                await reader.execute(
                    select(
                        approval_request.c.status,
                        approval_request.c.observed_head_sha,
                        approval_request.c.evaluation_error,
                    ).where(approval_request.c.id == approval.approval_id)
                )
            ).one()
            wait_status = await reader.scalar(
                select(wait.c.status).where(wait.c.id == approval.wait_id)
            )
            node_status = await reader.scalar(
                select(node_instance.c.status).where(
                    node_instance.c.id == approval.node_id
                )
            )
            needs_scheduling = await reader.scalar(
                select(run.c.needs_scheduling).where(run.c.id == approval.run_id)
            )

        assert respond.status_code == 409
        assert respond.json()["error"]["code"] == "API006"
        assert api.reader.calls == 1
        assert api.reader.in_flight_db == [0]
        assert req_row.status == "invalidated"
        assert req_row.observed_head_sha == moved_sha
        assert req_row.evaluation_error == {
            "error_class": "candidate_moved",
            "reason": "candidate_moved",
        }
        assert wait_status == "cancelled"
        assert node_status == "failed"
        assert needs_scheduling is True
        assert outcome.status == "refused"
        assert outcome.reason == "approval_invalidated"
        assert env.host_state.posts == 0
        assert scenario not in env.host_state.cases


@pytest.mark.asyncio
async def test_flagship_sql_orders_moved_candidate_scheduler_invalidates_and_blocks_pr(
    database: Database, tmp_path: Path
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _flagship_env(tmp_path, scenario) as env:
        _, filtered, _, _, gate_digests = await _publish_and_select(env)
        approval = await _seed_and_open_approval(
            database, filtered.ref, gate_digests, random_seed=41
        )
        reader = _TrackingHeadReader(env.provider, database)
        pool = ObservationCreditPool(capacity=1)
        observer = PendingHeadObserver(
            database,
            reader,
            lambda: env.context,
            approval.clock.now,
            approval.identifiers,
            pool=pool,
        )
        sweep = PendingHeadSweep(page_size=10)
        case = env.exercise(filtered.ref.commit)
        dispatch, create_context = env.dispatch_for(case, filtered.ref)
        moved_sha = _move_remote_head(env, filtered.ref.commit)

        async with database.read_transaction() as conn:
            page = await sweep.next_page(conn)
        result = await observer.process_page(page, lambda: False)
        outcome = await dispatch_draft_change_request(
            database,
            approval.scope.namespace_id,
            approval.approval_id,
            env.provider,
            env.provider,
            dispatch,
            env.context,
            create_context,
        )
        async with database.read_transaction() as conn:
            req_row = (
                await conn.execute(
                    select(
                        approval_request.c.status,
                        approval_request.c.observed_head_sha,
                        approval_request.c.evaluation_error,
                    ).where(approval_request.c.id == approval.approval_id)
                )
            ).one()
            wait_row = (
                await conn.execute(
                    select(wait.c.status, wait.c.reason).where(
                        wait.c.id == approval.wait_id
                    )
                )
            ).one()
            node_status = await conn.scalar(
                select(node_instance.c.status).where(
                    node_instance.c.id == approval.node_id
                )
            )

        assert result.changed is True
        assert result.deferred is False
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
        assert outcome.status == "refused"
        assert outcome.reason == "approval_invalidated"
        assert env.host_state.posts == 0
        assert scenario not in env.host_state.cases


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_flagship_sql_orders_response_loss_reconciles_single_draft_pr(
    database: Database, tmp_path: Path, restart: bool
) -> None:
    scenario = ChangeRequestCase.RESPONSE_LOSS
    with _flagship_env(tmp_path, scenario) as env:
        _, filtered, _, _, gate_digests = await _publish_and_select(env)
        github_ref = _github_dispatch_ref(filtered.ref)
        approval = await _seed_and_open_approval(
            database, github_ref, gate_digests, random_seed=43
        )
        api = _build_api(database, approval, env)
        case = env.exercise(github_ref.commit)
        dispatch, create_context = env.dispatch_for(case, github_ref)
        precreate, precreate_context = env.precreate_for(case, github_ref)
        recovery, recovery_context = env.recovery_for(case, github_ref)

        async with (
            lifespan(api.app),
            KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=api.app) as client,
        ):
            detail = await client.get_bound_inbox_item("default", approval.approval_id)
            review = BoundInboxReview.model_validate(detail.document)
            receipt = await client.respond_bound_inbox(
                "default",
                approval.approval_id,
                BoundInboxAnswer(revision=review.revision, decision="approve"),
            )
        initial = await dispatch_draft_change_request(
            database,
            approval.scope.namespace_id,
            approval.approval_id,
            env.provider,
            env.provider,
            dispatch,
            env.context,
            create_context,
            precreate_search=precreate,
            precreate_context=precreate_context,
            recovery_search=None if restart else recovery,
            recovery_context=None if restart else recovery_context,
        )
        unknown = None
        if restart:
            await database.close()
            restored = Database(database.settings)
            try:
                unknown = await _read_action(restored, approval, env)
                outcome = await dispatch_draft_change_request(
                    restored,
                    approval.scope.namespace_id,
                    approval.approval_id,
                    env.provider,
                    env.provider,
                    dispatch,
                    env.context,
                    create_context,
                    precreate_search=precreate,
                    precreate_context=precreate_context,
                    recovery_search=recovery,
                    recovery_context=recovery_context,
                )
            finally:
                await restored.close()
            reopened = Database(database.settings)
            try:
                action = await _read_action(reopened, approval, env)
            finally:
                await reopened.close()
        else:
            outcome = initial
            action = await _read_action(database, approval, env)
        events = _finished_events(env.capture)

        if restart:
            assert initial.status == "unknown"
            assert unknown is not None
            assert unknown.status == "unknown"
            assert unknown.confirmed_draft is None
            assert unknown.url is None
        assert action.status == "reconciled"
        assert action.confirmed_draft is True
        assert action.reason == "reconciled_after_unknown"
        assert action.url == f"{WEB_RESOURCE}/pull/{NUMBER}"
        assert action.number == NUMBER
        assert (
            action.bound_commit_sha == action.observed_head_sha == filtered.ref.commit
        )
        assert receipt.response.status == "approved"
        assert api.reader.calls == 1
        assert api.reader.in_flight_db == [0]
        assert outcome.status == "observed"
        assert outcome.reason == "reconciled_after_unknown"
        assert outcome.reconciled is True
        assert outcome.bound_commit_sha == filtered.ref.commit
        assert outcome.observed_head_sha == filtered.ref.commit
        assert outcome.fact is not None
        assert outcome.fact.state == "open"
        assert outcome.fact.draft is True
        assert outcome.fact.head == filtered.ref.commit
        assert outcome.fact.base == env.base
        assert outcome.fact.identity.repository_id == str(REPOSITORY_ID)
        assert env.host_state.cases[scenario].posted_drafts == [True]
        assert env.host_state.cases[scenario].counts() == (1, 1)
        assert [
            (e.get("status"), e.get("reason"), e.get("draft_confirmed")) for e in events
        ] == ([("unknown", "create_outcome_unknown", False)] if restart else []) + [
            ("observed", "reconciled_after_unknown", True)
        ]
        serialized = repr(outcome) + json.dumps(events)
        assert CREDENTIAL_MARKER not in serialized
        assert HOST_TEXT_MARKER not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "initial_bytes", "restart"),
    [
        ("approve", 65_530, False),
        ("reject", 65_530, False),
        ("approve", 65_530, True),
        ("reject", 65_530, True),
        ("approve", 65_473, True),
        ("reject", 65_474, True),
        ("reject", 65_536, True),
    ],
)
async def test_legacy_pending_review_at_capacity_survives_restart(
    database: Database,
    tmp_path: Path,
    decision: Literal["approve", "reject"],
    initial_bytes: int,
    restart: bool,
) -> None:
    with _flagship_env(tmp_path, ChangeRequestCase.CREATE) as env:
        _, filtered, _, _, gate_digests = await _publish_and_select(env)
        ref = _github_dispatch_ref(filtered.ref)
        approval = await _seed_and_open_approval(database, ref, gate_digests)
        original = approval.opened.observation
        document = original.model_dump(mode="json")
        extra = initial_bytes - len(original.model_dump_json().encode())
        document["current"]["ref"]["diff_stat"] += "é" * (extra // 2) + "x" * (
            extra % 2
        )
        target = VcsRef.model_validate(document["current"]["ref"])
        async with database.transaction() as writer:
            await writer.execute(
                wait.update()
                .where(wait.c.id == approval.wait_id)
                .values(observation=document)
            )
        api = _build_api(database, approval, env)
        async with (
            lifespan(api.app),
            KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=api.app) as client,
        ):
            prior = await client.get_bound_inbox_item("default", approval.approval_id)
        old_item = prior.response.item.model_copy(update={"target_ref": None})
        stale = BoundInboxAnswer(revision=old_item.revision(), decision=decision)
        restored = database
        if restart:
            await database.close()
            restored = Database(database.settings)
        api = _build_api(restored, approval, env)
        api.clock.moment = START + timedelta(seconds=15)

        try:
            async with (
                lifespan(api.app),
                KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=api.app) as client,
            ):
                review = await client.get_bound_inbox_item(
                    "default", approval.approval_id
                )
                with pytest.raises(ApiError) as refused:
                    await client.respond_bound_inbox(
                        "default", approval.approval_id, stale
                    )
                answer = BoundInboxAnswer(
                    revision=review.response.revision, decision=decision
                )
                receipt = await client.respond_bound_inbox(
                    "default", approval.approval_id, answer
                )
                after = await client.get_bound_inbox_item(
                    "default", approval.approval_id
                )
        finally:
            await restored.close()
        reopened = Database(database.settings)
        try:
            async with reopened.read_transaction() as reader:
                record = await read_bound_approval(
                    reader, approval.scope.namespace_id, approval.approval_id
                )
                answered_at = await reader.scalar(
                    select(approval_request.c.updated_at).where(
                        approval_request.c.id == approval.approval_id
                    )
                )
                saved = PendingHeadObservation.model_validate(
                    await reader.scalar(
                        select(wait.c.observation).where(wait.c.id == approval.wait_id)
                    )
                )
            dispatch, context = env.dispatch_for(env.exercise(target.commit), target)
            head = _TrackingHeadReader(env.provider, reopened)
            outcome = await dispatch_draft_change_request(
                reopened,
                approval.scope.namespace_id,
                approval.approval_id,
                head,
                env.provider,
                dispatch,
                env.context,
                context,
            )
        finally:
            await reopened.close()

        assert prior.response == review.response
        assert review.response.item.observed_head_sha is None
        assert review.response.item.target_ref == target
        assert (refused.value.status, refused.value.code) == (409, "API006")
        assert api.reader.calls == 1
        assert receipt.response.status == (
            "approved" if decision == "approve" else "rejected"
        )
        assert receipt.response.observed_head_sha == target.commit
        assert record is not None
        assert record.wait_status == "resolved"
        assert record.item == after.response.item
        assert record.item.status == receipt.response.status
        assert record.item.observed_head_sha == target.commit
        assert answered_at == api.clock.now()
        assert record.item.target_ref == target
        assert record.revision == after.response.revision == answer.revision
        assert saved.current is not None
        assert saved.current.ref == target
        assert saved.gate_digests == gate_digests
        assert saved.draft_action is None
        if initial_bytes == 65_473:
            assert saved.last_observed_at == answered_at
            assert saved.last_observed_head_sha == target.commit
            assert len(saved.model_dump_json().encode()) == 65_536
        else:
            assert saved.model_dump(mode="json") == document
            assert len(saved.model_dump_json().encode()) == initial_bytes
        assert outcome.status == "refused"
        assert outcome.reason == (
            "observation_too_large" if decision == "approve" else "approval_rejected"
        )
        assert head.calls == env.host_state.posts == 0


@pytest.mark.asyncio
async def test_reviewed_git_target_survives_restart_and_cannot_be_redirected(
    database: Database, tmp_path: Path
) -> None:
    with _flagship_env(tmp_path, ChangeRequestCase.CREATE) as env:
        _, filtered, _, _, gate_digests = await _publish_and_select(env)
        ref = _github_dispatch_ref(filtered.ref)
        approval = await _seed_and_open_approval(database, ref, gate_digests)
        api = _build_api(database, approval, env)
        case = env.exercise(ref.commit)
        async with (
            lifespan(api.app),
            KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=api.app) as client,
        ):
            detail = await client.get_bound_inbox_item("default", approval.approval_id)
            answer = BoundInboxAnswer(
                revision=detail.response.revision, decision="approve"
            )
            await client.respond_bound_inbox("default", approval.approval_id, answer)
        git(
            env.home,
            f"--git-dir={env.remote}",
            "update-ref",
            "refs/heads/other",
            ref.commit,
        )
        await database.close()
        restored = Database(database.settings)
        reader = _TrackingHeadReader(env.provider, restored)
        reopened_api = _build_api(restored, approval, env)

        async def issue(target: VcsRef) -> DraftChangeRequestOutcome:
            dispatch, context = env.dispatch_for(case, target)
            return await dispatch_draft_change_request(
                restored,
                approval.scope.namespace_id,
                approval.approval_id,
                reader,
                env.provider,
                dispatch,
                env.context,
                context,
            )

        try:
            async with (
                lifespan(reopened_api.app),
                KoraClient(
                    BASE_URL, REVIEWER_CREDENTIAL, asgi_app=reopened_api.app
                ) as client,
            ):
                saved = await client.get_bound_inbox_item(
                    "default", approval.approval_id
                )
            redirected = [
                await issue(ref.model_copy(update=change))
                for change in (
                    {"branch": "other"},
                    {"repo": "other"},
                    {"base_commit": env.alternate},
                    {"diff_stat": "changed evidence"},
                )
            ]
            before = (reader.calls, env.host_state.posts)
            created = await issue(ref)
        finally:
            await restored.close()

        assert saved.response.item.target_ref == ref
        assert saved.response.revision == answer.revision
        assert all(
            outcome.status == "refused" and outcome.reason == "dispatch_ref_mismatch"
            for outcome in redirected
        )
        assert before == (0, 0)
        assert created.status == "created"
        assert reader.calls == env.host_state.posts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [False, True])
async def test_flagship_draft_outcome_without_creation(
    database: Database, tmp_path: Path, moved: bool
) -> None:
    scenario = ChangeRequestCase.CREATE
    with _flagship_env(tmp_path, scenario) as env:
        _, filtered, _, _, gate_digests = await _publish_and_select(env)
        ref = _github_dispatch_ref(filtered.ref)
        approval = await _seed_and_open_approval(database, ref, gate_digests)
        api = _build_api(database, approval, env)
        case = env.exercise(ref.commit)
        dispatch, create_context = env.dispatch_for(case, ref)
        precreate, precreate_context = env.precreate_for(case, ref)
        async with (
            lifespan(api.app),
            KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=api.app) as client,
        ):
            detail = await client.get_bound_inbox_item("default", approval.approval_id)
            review = BoundInboxReview.model_validate(detail.document)
            await client.respond_bound_inbox(
                "default",
                approval.approval_id,
                BoundInboxAnswer(revision=review.revision, decision="approve"),
            )
        if moved:
            head = _move_remote_head(env, ref.commit)
        else:
            head = ref.commit
            existing = env.host_state.initial_state(scenario)
            existing.records.append(
                PullRequest(NUMBER, ref.commit, ref.base_commit, "open")
            )
            env.host_state.cases[scenario] = existing

        outcome = await dispatch_draft_change_request(
            database,
            approval.scope.namespace_id,
            approval.approval_id,
            env.provider,
            env.provider,
            dispatch,
            env.context,
            create_context,
            precreate_search=precreate,
            precreate_context=precreate_context,
        )
        item = await _read_action(database, approval, env)

        assert env.host_state.posts == 0
        assert item.bound_commit_sha == filtered.ref.commit
        assert item.observed_head_sha == head
        assert item.status == outcome.status
        if moved:
            assert item.status == "refused"
            assert item.reason == item.error_class == "candidate_moved"
            assert item.confirmed_draft is False
            assert item.url is None
        else:
            assert item.status == "observed"
            assert item.reason == "preexisting_draft"
            assert item.confirmed_draft is True
            assert item.url == f"{WEB_RESOURCE}/pull/{NUMBER}"

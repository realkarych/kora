from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest
import typer
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp import types
from mcp.server import ServerRequestContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.application import create_application
from kora.api.bound_inbox import BoundInboxRoutes
from kora.api.exchange import ApiExchange
from kora.api.installed_worker import installed_worker_profile
from kora.cli.inbox import bound_inbox_command
from kora.client import ApiError, KoraClient
from kora.conformance.capture import Capture, captured
from kora.conformance.common import CONFORMANCE_COMPONENT, utc_now
from kora.db.connection import Database
from kora.db.tables import (
    api_token,
    approval_request,
    node_instance,
    run,
    run_account,
    wait,
)
from kora.engine.bound_approval import (
    HeadReader,
    PendingHeadObservation,
    read_bound_approval,
)
from kora.engine.graph_accounts import GraphAccounts
from kora.ir.json import parse_json_object
from kora.ir.vcs_ref import VcsRef
from kora.mcp.operating import OperatingTools
from kora.models.inbox import BoundInboxPage, BoundInboxReceipt, BoundInboxReview
from kora.observability import LoggingSettings
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.common import ProtocolContext
from kora.protocols.inbox import BoundInboxAnswer
from tests.api.support import RequestIds, lifespan
from tests.db.seed import START, Seeder
from tests.engine.test_bound_approval import (
    MAX_INITIAL_SHA1_BYTES,
    BoundCase,
    delete_branch,
    make_spec,
    open_case_approval,
    push_new_commit,
    seed_bound_case,
    sized_approval,
)
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.vcs.git_support import GONE_REPO, make_world
from tests.support.parity import schema_operations, uncovered_operations

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src"
BASE_URL = "http://127.0.0.1"
REVIEWER_CREDENTIAL = "kora_test_reviewer_" + "a" * 24
NO_APPROVE_CREDENTIAL = "kora_test_viewer_" + "b" * 24
NO_TRANSCRIPTS_CREDENTIAL = "kora_test_approver_" + "c" * 24
OTHER_NS_CREDENTIAL = "kora_test_outsider_" + "d" * 24


@pytest.fixture
def kora_capture() -> Generator[Capture]:
    with captured(
        CONFORMANCE_COMPONENT, LoggingSettings(), "bound-inbox-api", utc_now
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


async def pin_graph_account(writer: AsyncConnection, case: BoundCase) -> None:
    scope = case.scope
    now = case.clock.now()
    revision = await GraphAccounts().set_enabled(
        writer, scope.namespace_id, scope.graph_id, True, now
    )
    await writer.execute(
        run_account.insert().values(
            run_id=case.run_id,
            graph_id=scope.graph_id,
            revision=revision,
            created_at=now,
            updated_at=now,
        )
    )


async def _seed_tokens(database: Database, case: BoundCase) -> str:
    async with database.transaction() as writer:
        seed = Seeder(writer, case.clock, case.identifiers)
        other_ns = await seed.namespace("other")
        for token, owner, namespaces, approve in (
            (
                REVIEWER_CREDENTIAL,
                "reviewer",
                [{"namespace_id": case.scope.namespace_id, "transcripts": True}],
                True,
            ),
            (
                NO_APPROVE_CREDENTIAL,
                "viewer",
                [{"namespace_id": case.scope.namespace_id, "transcripts": True}],
                False,
            ),
            (
                NO_TRANSCRIPTS_CREDENTIAL,
                "approver",
                [{"namespace_id": case.scope.namespace_id, "transcripts": False}],
                True,
            ),
            (
                OTHER_NS_CREDENTIAL,
                "outsider",
                [{"namespace_id": other_ns, "transcripts": True}],
                True,
            ),
        ):
            await writer.execute(
                api_token.insert().values(
                    id=seed.new_id(),
                    kind="user",
                    digest=sha256(token.encode("utf-8")).hexdigest(),
                    owner=owner,
                    namespaces=namespaces,
                    approve=approve,
                    platform=False,
                    runtime=None,
                    expires_at=None,
                    **seed.stamps(),
                )
            )
    return other_ns


@dataclass(frozen=True, slots=True)
class _BoundApiFixture:
    app: ApiExchange
    clock: AuthorityClock
    reader: _TrackingReader | None


def _build_app(
    database: Database,
    case: BoundCase,
    capture: Capture,
    vcs: HeadReader | None,
    vcs_context: Callable[[], ProtocolContext] | None = None,
) -> _BoundApiFixture:
    clock = AuthorityClock(case.clock.moment)
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    tracker = None if vcs is None else _TrackingReader(vcs, database)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        capture.diagnostics,
        clock,
        RequestIds(),
        bound_inbox=BoundInboxRoutes(
            database=database,
            clock=clock,
            identifiers=case.identifiers,
            limits=profile.limits,
            vcs=tracker,
            vcs_context=vcs_context,
        ),
    )
    return _BoundApiFixture(app, clock, tracker)


@pytest.mark.asyncio
async def test_bound_inbox_openapi_parity_with_cli_and_mcp(
    database: Database, kora_capture: Capture
) -> None:
    case = await seed_bound_case(database)
    fixture = _build_app(database, case, kora_capture, None)
    framework = fixture.app.application
    assert isinstance(framework, FastAPI)

    schema = parse_json_object(framework.openapi())

    paths = schema["paths"]
    assert isinstance(paths, dict)
    ops = schema_operations(paths)
    assert ("GET", "/api/v1/namespaces/{}/inbox/bound") in ops
    assert ("GET", "/api/v1/namespaces/{}/inbox/bound/{}") in ops
    assert ("POST", "/api/v1/namespaces/{}/inbox/bound/{}/respond") in ops
    assert uncovered_operations(paths, SOURCE_ROOT) == []


@pytest.mark.asyncio
async def test_bound_inbox_approve_reject_and_client_mcp_parity(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    opened = await open_case_approval(database, case, make_spec(case, world))
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}
    ctx = cast("ServerRequestContext[object]", object())

    async with (
        lifespan(fixture.app),
        AsyncClient(
            transport=ASGITransport(app=fixture.app),
            base_url=BASE_URL,
            trust_env=False,
        ) as http,
        KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=fixture.app) as client,
    ):
        tools = OperatingTools(client, kora_capture.diagnostics)
        list_http = await http.get(
            "/api/v1/namespaces/default/inbox/bound", headers=headers
        )
        list_client = await client.list_bound_inbox("default")
        list_mcp = await tools.call_tool(
            ctx,
            types.CallToolRequestParams(
                name="kora_bound_inbox", arguments={"namespace": "default"}
            ),
        )
        detail_http = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}",
            headers=headers,
        )
        detail_client = await client.get_bound_inbox_item("default", opened.approval_id)
        detail_mcp = await tools.call_tool(
            ctx,
            types.CallToolRequestParams(
                name="kora_bound_inbox",
                arguments={"namespace": "default", "item": opened.approval_id},
            ),
        )
        review = BoundInboxReview.model_validate_json(detail_http.content)
        stale_mcp = await tools.call_tool(
            ctx,
            types.CallToolRequestParams(
                name="kora_bound_respond",
                arguments={
                    "namespace": "default",
                    "item": opened.approval_id,
                    "revision": "0" * 64,
                    "decision": "approve",
                },
            ),
        )
        receipt_client = await client.respond_bound_inbox(
            "default",
            opened.approval_id,
            BoundInboxAnswer(
                revision=review.revision,
                decision="approve",
                comments="Verified commit",
            ),
        )
        with pytest.raises(ApiError) as repeated_error:
            await client.respond_bound_inbox(
                "default",
                opened.approval_id,
                BoundInboxAnswer(revision=review.revision, decision="approve"),
            )
    async with database.read_transaction() as reader:
        req_row = (
            await reader.execute(
                select(
                    approval_request.c.status,
                    approval_request.c.observed_head_sha,
                ).where(approval_request.c.id == opened.approval_id)
            )
        ).one()
        node_status = await reader.scalar(
            select(node_instance.c.status).where(node_instance.c.id == case.node_id)
        )
        wait_status = await reader.scalar(
            select(wait.c.status).where(wait.c.id == opened.wait_id)
        )
        needs_scheduling = await reader.scalar(
            select(run.c.needs_scheduling).where(run.c.id == case.run_id)
        )

    assert list_http.status_code == 200
    assert list_http.headers.get("cache-control") == "no-store"
    assert BoundInboxPage.model_validate_json(list_http.content).items[0].id == (
        opened.approval_id
    )
    assert list_client.document == list_http.json()
    assert list_mcp.structured_content == list_http.json()
    assert detail_http.status_code == 200
    assert detail_client.document == detail_http.json()
    assert detail_mcp.structured_content == detail_http.json()
    assert stale_mcp.is_error is True
    assert stale_mcp.structured_content is not None
    assert stale_mcp.structured_content["error"]["code"] == "API006"
    assert receipt_client.response == BoundInboxReceipt(
        id=opened.approval_id,
        decision="approve",
        status="approved",
        node_status="succeeded",
        bound_commit_sha=world.base,
        observed_head_sha=world.base,
    )
    assert repeated_error.value.code == "API006"
    assert fixture.reader is not None
    assert fixture.reader.calls == 1
    assert fixture.reader.in_flight_db == [0]
    assert req_row.status == "approved"
    assert req_row.observed_head_sha == world.base
    assert node_status == "succeeded"
    assert wait_status == "resolved"
    assert needs_scheduling is True


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_bound_inbox_size_boundary_allows_decision_before_first_poll(
    database: Database, tmp_path: Path, kora_capture: Capture, decision: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    spec = sized_approval(make_spec(case, world), MAX_INITIAL_SHA1_BYTES)
    opened = await open_case_approval(database, case, spec)
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    path = f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}"
    headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}
    async with (
        lifespan(fixture.app),
        AsyncClient(
            transport=ASGITransport(app=fixture.app), base_url=BASE_URL, trust_env=False
        ) as http,
    ):
        detail = await http.get(path, headers=headers)
        review = BoundInboxReview.model_validate_json(detail.content)

        response = await http.post(
            path + "/respond",
            headers=headers,
            json={"revision": review.revision, "decision": decision},
        )
        async with database.read_transaction() as reader:
            saved = PendingHeadObservation.model_validate(
                await reader.scalar(select(wait.c.observation))
            )

    assert review.item.observed_head_sha is None
    assert response.status_code == 200
    assert response.json()["status"] == (
        "approved" if decision == "approve" else "rejected"
    )
    assert saved.current == opened.observation.current
    assert saved.last_observed_at == case.clock.now()
    assert saved.last_observed_head_sha == world.base
    assert len(saved.model_dump_json().encode()) == 65_536 - 1_024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("damage", "status"),
    [("missing_target", 409), ("missing_head", 409), ("oversized", 422)],
)
async def test_legacy_pending_review_requires_intact_evidence(
    database: Database, tmp_path: Path, kora_capture: Capture, damage: str, status: int
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    spec = make_spec(case, world)
    opened = await open_case_approval(database, case, spec)
    async with database.read_transaction() as reader:
        record = await read_bound_approval(
            reader, case.scope.namespace_id, opened.approval_id
        )
    assert record is not None
    target = (
        None if damage == "missing_target" else sized_approval(spec, 65_474).target_ref
    )
    revision = record.item.model_copy(update={"target_ref": target}).revision()
    document = opened.observation.model_dump(mode="json")
    if target is None:
        document["current"] = None
    else:
        document["current"]["ref"] = target.model_dump(mode="json")
    if damage == "oversized":
        document["last_observed_at"] = START
        document["last_observed_head_sha"] = world.base
        oversized = PendingHeadObservation.model_validate(document)
        assert len(oversized.model_dump_json().encode()) == 65_537
        document = oversized.model_dump(mode="json")
    async with database.transaction() as writer:
        await writer.execute(
            wait.update()
            .where(wait.c.id == opened.wait_id)
            .values(observation=document)
        )
        if target is not None:
            await writer.execute(
                approval_request.update()
                .where(approval_request.c.id == opened.approval_id)
                .values(observed_head_sha=world.base)
            )
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    path = f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}"
    headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}

    async with (
        lifespan(fixture.app),
        AsyncClient(
            transport=ASGITransport(app=fixture.app), base_url=BASE_URL, trust_env=False
        ) as http,
    ):
        detail = await http.get(path, headers=headers)
        reply = await http.post(
            path + "/respond",
            headers=headers,
            json={"revision": revision, "decision": "approve"},
        )
    async with database.read_transaction() as reader:
        state = (
            await reader.execute(
                select(approval_request.c.status, approval_request.c.response)
            )
        ).one()

    assert detail.status_code == reply.status_code == status
    assert fixture.reader is not None
    assert fixture.reader.calls == 0
    assert state == ("pending", None)


@pytest.mark.asyncio
async def test_bound_inbox_reject_moves_node_to_failed(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    opened = await open_case_approval(database, case, make_spec(case, world))
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}

    async with (
        lifespan(fixture.app),
        AsyncClient(
            transport=ASGITransport(app=fixture.app),
            base_url=BASE_URL,
            trust_env=False,
        ) as http,
    ):
        detail = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}",
            headers=headers,
        )
        review = BoundInboxReview.model_validate_json(detail.content)
        response = await http.post(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}/respond",
            headers=headers,
            json={"revision": review.revision, "decision": "reject"},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert response.json()["node_status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected_reason", "expected_class"),
    [
        ("moved", "candidate_moved", "candidate_moved"),
        ("missing", "vcs_ref_missing", "artifact_invalid"),
    ],
)
async def test_bound_inbox_respond_durably_invalidates_moved_or_missing_head(
    database: Database,
    tmp_path: Path,
    kora_capture: Capture,
    scenario: str,
    expected_reason: str,
    expected_class: str,
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    spec = sized_approval(make_spec(case, world), MAX_INITIAL_SHA1_BYTES)
    opened = await open_case_approval(database, case, spec)
    if scenario == "moved":
        moved_sha = push_new_commit(world, "moved before respond")
    else:
        moved_sha = None
        delete_branch(world)
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}

    async with (
        lifespan(fixture.app),
        AsyncClient(
            transport=ASGITransport(app=fixture.app),
            base_url=BASE_URL,
            trust_env=False,
        ) as http,
    ):
        detail = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}",
            headers=headers,
        )
        review = BoundInboxReview.model_validate_json(detail.content)
        respond = await http.post(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}/respond",
            headers=headers,
            json={"revision": review.revision, "decision": "approve"},
        )
        invalidated_list = await http.get(
            "/api/v1/namespaces/default/inbox/bound?status=invalidated",
            headers=headers,
        )
        invalidated_detail = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}",
            headers=headers,
        )
    async with database.read_transaction() as reader:
        req_row = (
            await reader.execute(
                select(
                    approval_request.c.status,
                    approval_request.c.observed_head_sha,
                    approval_request.c.evaluation_error,
                ).where(approval_request.c.id == opened.approval_id)
            )
        ).one()

    assert respond.status_code == 409
    assert respond.json()["error"]["code"] == "API006"
    assert invalidated_list.status_code == 200
    assert len(BoundInboxPage.model_validate_json(invalidated_list.content).items) == 1
    assert invalidated_detail.status_code == 200
    post_review = BoundInboxReview.model_validate_json(invalidated_detail.content)
    assert post_review.item.status == "invalidated"
    assert post_review.item.error is not None
    assert post_review.item.error.error_class.value == expected_class
    assert post_review.item.error.reason == expected_reason
    assert fixture.reader is not None
    assert fixture.reader.in_flight_db == [0]
    assert req_row.status == "invalidated"
    assert req_row.observed_head_sha == moved_sha
    assert req_row.evaluation_error == {
        "error_class": expected_class,
        "reason": expected_reason,
    }


@pytest.mark.asyncio
async def test_bound_inbox_returns_503_on_unreachable_vcs_and_keeps_pending(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    opened = await open_case_approval(
        database, case, make_spec(case, world, repo=GONE_REPO)
    )
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}

    async with (
        lifespan(fixture.app),
        AsyncClient(
            transport=ASGITransport(app=fixture.app),
            base_url=BASE_URL,
            trust_env=False,
        ) as http,
    ):
        detail = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}",
            headers=headers,
        )
        review = BoundInboxReview.model_validate_json(detail.content)
        respond = await http.post(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}/respond",
            headers=headers,
            json={"revision": review.revision, "decision": "approve"},
        )
    async with database.read_transaction() as reader:
        status = await reader.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )

    assert respond.status_code == 503
    assert respond.json()["error"]["code"] == "API011"
    assert status == "pending"


@pytest.mark.asyncio
async def test_bound_inbox_expires_past_deadline_and_enforces_authorization(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    spec = sized_approval(make_spec(case, world), MAX_INITIAL_SHA1_BYTES)
    opened = await open_case_approval(database, case, spec)
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)

    async with (
        lifespan(fixture.app),
        AsyncClient(
            transport=ASGITransport(app=fixture.app),
            base_url=BASE_URL,
            trust_env=False,
        ) as http,
    ):
        unauth = await http.get("/api/v1/namespaces/default/inbox/bound")
        no_approve = await http.get(
            "/api/v1/namespaces/default/inbox/bound",
            headers={"authorization": f"Bearer {NO_APPROVE_CREDENTIAL}"},
        )
        no_transcripts = await http.get(
            "/api/v1/namespaces/default/inbox/bound",
            headers={"authorization": f"Bearer {NO_TRANSCRIPTS_CREDENTIAL}"},
        )
        wrong_ns = await http.get(
            "/api/v1/namespaces/default/inbox/bound",
            headers={"authorization": f"Bearer {OTHER_NS_CREDENTIAL}"},
        )
        missing = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{case.identifiers.new()}",
            headers={"authorization": f"Bearer {REVIEWER_CREDENTIAL}"},
        )
        bad_status = await http.get(
            "/api/v1/namespaces/default/inbox/bound?status=bogus",
            headers={"authorization": f"Bearer {REVIEWER_CREDENTIAL}"},
        )
        detail = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}",
            headers={"authorization": f"Bearer {REVIEWER_CREDENTIAL}"},
        )
        review = BoundInboxReview.model_validate_json(detail.content)
        fixture.clock.moment = START + timedelta(hours=2)
        expired = await http.post(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}/respond",
            headers={"authorization": f"Bearer {REVIEWER_CREDENTIAL}"},
            json={"revision": review.revision, "decision": "approve"},
        )
    async with database.read_transaction() as reader:
        status = await reader.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )

    assert unauth.status_code == 401
    assert no_approve.status_code == 403
    assert no_transcripts.status_code == 403
    assert wrong_ns.status_code == 403
    assert missing.status_code == 404
    assert bad_status.status_code == 422
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "API006"
    assert status == "expired"


def test_bound_inbox_cli_rejects_invalid_flag_combinations(
    kora_capture: Capture,
) -> None:
    env: dict[str, str] = {}

    with pytest.raises(typer.Exit) as cursor_with_item:
        bound_inbox_command(
            env,
            kora_capture.diagnostics,
            "default",
            "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            None,
            True,
        )
    with pytest.raises(typer.Exit) as bad_status:
        bound_inbox_command(
            env, kora_capture.diagnostics, "default", None, None, "invalid", True
        )
    with pytest.raises(typer.Exit) as reply_without_item:
        bound_inbox_command(
            env,
            kora_capture.diagnostics,
            "default",
            None,
            None,
            None,
            True,
            ("0" * 64, "approve", ""),
        )

    assert cursor_with_item.value.exit_code == 2
    assert bad_status.value.exit_code == 2
    assert reply_without_item.value.exit_code == 2


@pytest.mark.asyncio
async def test_bound_inbox_non_team_deadline_crossing_before_commit_refuses(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    opened = await open_case_approval(database, case, make_spec(case, world))
    from datetime import datetime

    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None

    class _BeforeCommitClock(AuthorityClock):
        def __init__(self, initial: datetime) -> None:
            super().__init__(initial)
            self.armed = False
            self.calls = 0

        def now(self) -> datetime:
            if self.armed:
                self.calls += 1
                if self.calls >= 4:
                    return START + timedelta(hours=2)
            return super().now()

    ticking_clock = _BeforeCommitClock(case.clock.moment)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        kora_capture.diagnostics,
        ticking_clock,
        RequestIds(),
        bound_inbox=BoundInboxRoutes(
            database=database,
            clock=ticking_clock,
            identifiers=case.identifiers,
            limits=profile.limits,
            vcs=world.provider,
            vcs_context=world.context,
        ),
    )
    headers = {"authorization": f"Bearer {REVIEWER_CREDENTIAL}"}

    async with (
        lifespan(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url=BASE_URL,
            trust_env=False,
        ) as http,
    ):
        detail = await http.get(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}",
            headers=headers,
        )
        review = BoundInboxReview.model_validate_json(detail.content)
        ticking_clock.armed = True
        respond = await http.post(
            f"/api/v1/namespaces/default/inbox/bound/{opened.approval_id}/respond",
            headers=headers,
            json={"revision": review.revision, "decision": "approve"},
        )
    async with database.read_transaction() as reader:
        status = await reader.scalar(
            select(approval_request.c.status).where(
                approval_request.c.id == opened.approval_id
            )
        )

    assert respond.status_code == 409
    assert respond.json()["error"]["code"] == "API006"
    assert status == "pending"


@pytest.mark.asyncio
async def test_bound_inbox_mcp_respond_happy_path(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    opened = await open_case_approval(database, case, make_spec(case, world))
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    ctx = cast("ServerRequestContext[object]", object())

    async with (
        lifespan(fixture.app),
        KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=fixture.app) as client,
    ):
        tools = OperatingTools(client, kora_capture.diagnostics)
        review = await client.get_bound_inbox_item("default", opened.approval_id)
        mcp_result = await tools.call_tool(
            ctx,
            types.CallToolRequestParams(
                name="kora_bound_respond",
                arguments={
                    "namespace": "default",
                    "item": opened.approval_id,
                    "revision": review.response.revision,
                    "decision": "approve",
                    "comments": "Looks good",
                },
            ),
        )

    assert mcp_result.is_error is not True
    assert mcp_result.structured_content is not None
    assert mcp_result.structured_content["status"] == "approved"
    assert mcp_result.structured_content["node_status"] == "succeeded"
    assert mcp_result.structured_content["bound_commit_sha"] == world.base
    assert mcp_result.structured_content["observed_head_sha"] == world.base


@pytest.mark.asyncio
async def test_bound_inbox_team_grant_authorizes_and_revokes(
    database: Database, tmp_path: Path, kora_capture: Capture
) -> None:
    from sqlalchemy import update

    from kora.db.tables import team_identity, team_membership, team_token
    from kora.ir.json import JsonObject
    from kora.protocols.authentication import (
        AuthenticationCapabilities,
        AuthenticationContext,
        Principal,
        RequestInfo,
        TeamNamespaceGrant,
    )
    from kora.protocols.errors import KoraProtocolError

    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await open_case_approval(database, case, make_spec(case, world))
    owner_id = case.identifiers.new()
    token_id = case.identifiers.new()
    credential = "kora_test_team_reviewer_" + "t" * 24
    digest = sha256(credential.encode("utf-8")).hexdigest()
    clock = AuthorityClock(case.clock.moment)
    expires_at = clock.moment + timedelta(hours=1)
    async with database.transaction() as writer:
        await pin_graph_account(writer, case)
        await writer.execute(
            team_identity.insert().values(
                id=owner_id,
                issuer="https://idp.example.invalid",
                subject="team-reviewer",
                enabled=True,
                created_at=clock.moment,
                updated_at=clock.moment,
            )
        )
        await writer.execute(
            team_membership.insert().values(
                owner_id=owner_id,
                namespace_id=case.scope.namespace_id,
                viewer=True,
                operator=False,
                editor=False,
                admin=False,
                transcripts=True,
                approve=True,
                created_at=clock.moment,
                updated_at=clock.moment,
            )
        )
        await writer.execute(
            team_token.insert().values(
                id=token_id,
                owner_id=owner_id,
                purpose="cli",
                digest=digest,
                created_at=clock.moment,
                updated_at=clock.moment,
                expires_at=expires_at,
                revoked_at=None,
            )
        )

    principal = Principal(
        kind="user",
        owner=owner_id,
        token_id=token_id,
        namespaces=(),
        approve=False,
        platform=False,
        runtime=None,
        team_grants=(
            TeamNamespaceGrant(
                namespace_id=case.scope.namespace_id,
                viewer=True,
                operator=False,
                editor=False,
                admin=False,
                transcripts=True,
                approve=True,
            ),
        ),
    )

    class _TeamAuth:
        name = "test_team"
        config_schema: JsonObject = {}

        def capabilities(self) -> AuthenticationCapabilities:
            return AuthenticationCapabilities()

        async def authenticate(
            self, request: RequestInfo, ctx: AuthenticationContext
        ) -> Principal:
            if request.authorization == f"Bearer {credential}":
                return principal
            raise KoraProtocolError("invalid_token", "invalid token", False, {})

        async def revoke(self, token_id: str, ctx: AuthenticationContext) -> None:
            return None

    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    app = create_application(
        _TeamAuth(),
        kora_capture.diagnostics,
        clock,
        RequestIds(),
        bound_inbox=BoundInboxRoutes(
            database=database,
            clock=clock,
            identifiers=case.identifiers,
            limits=profile.limits,
            vcs=world.provider,
            vcs_context=world.context,
        ),
    )
    headers = {"authorization": f"Bearer {credential}"}

    async with (
        lifespan(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url=BASE_URL,
            trust_env=False,
        ) as http,
    ):
        allowed = await http.get(
            "/api/v1/namespaces/default/inbox/bound", headers=headers
        )
        async with database.transaction() as writer:
            await writer.execute(
                update(team_membership)
                .where(team_membership.c.owner_id == owner_id)
                .values(approve=False)
            )
        revoked = await http.get(
            "/api/v1/namespaces/default/inbox/bound", headers=headers
        )

    assert allowed.status_code == 200
    assert len(BoundInboxPage.model_validate_json(allowed.content).items) == 1
    assert revoked.status_code == 403


@pytest.mark.asyncio
async def test_bound_inbox_rejected_with_private_registration(
    database: Database, kora_capture: Capture
) -> None:
    from kora.api.private_registration import PrivateRegistration
    from kora.api.worker_registration_route import WorkerRegistrationRoute
    from kora.models.workers import WorkerRegistration
    from kora.protocols.identity_records import ProcessIdentity

    case = await seed_bound_case(database)
    clock = AuthorityClock(case.clock.moment)
    profile = installed_worker_profile("2000", heartbeat=True)
    assert profile is not None
    expected = WorkerRegistration(
        name="worker-a",
        incarnation_id="incarnation-" + "a" * 64,
        runtime="local",
        execution_domain_id="domain-" + "a" * 64,
        version="0.1.0",
        capacity=1,
        process=ProcessIdentity(
            host_id="host",
            boot_id="boot",
            pid_namespace="namespace",
            pid=1234,
            start_time=500,
            leads_group=True,
        ),
    )

    async def no_authority(conn: object, digest: str) -> None:
        return None

    async def no_observe(ordinal: int, stage: str, deadline: float) -> bool:
        return False

    async def no_phase(name: str) -> None:
        return None

    private = PrivateRegistration(
        expected=expected,
        token_id=case.identifiers.new(),
        digest=lambda _info: None,
        read_authority=no_authority,
        observe=no_observe,
        phase=no_phase,
        originals_live=lambda: True,
    )
    route = WorkerRegistrationRoute(
        database, {}, clock, kora_capture.diagnostics, private=private
    )
    bound_inbox = BoundInboxRoutes(
        database=database,
        clock=clock,
        identifiers=case.identifiers,
        limits=profile.limits,
    )

    with pytest.raises(
        ValueError, match="private registration requires a separate application"
    ):
        create_application(
            StaticTokenAuthenticator({}, database),
            kora_capture.diagnostics,
            clock,
            RequestIds(),
            worker_registration=route,
            bound_inbox=bound_inbox,
        )

    assert private.fenced is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["gates", "repo", "branch", "base_commit", "diff_stat"]
)
async def test_bound_inbox_refuses_evidence_drift_with_the_same_commit(
    database: Database, tmp_path: Path, kora_capture: Capture, change: str
) -> None:
    world = make_world(tmp_path, kora_capture)
    case = await seed_bound_case(database)
    await _seed_tokens(database, case)
    opened = await open_case_approval(database, case, make_spec(case, world))
    fixture = _build_app(database, case, kora_capture, world.provider, world.context)
    async with (
        lifespan(fixture.app),
        KoraClient(BASE_URL, REVIEWER_CREDENTIAL, asgi_app=fixture.app) as client,
    ):
        review = await client.get_bound_inbox_item("default", opened.approval_id)
        answer = BoundInboxAnswer(revision=review.response.revision, decision="approve")
        changed = opened.observation.model_dump(mode="json")
        if change == "gates":
            changed["gate_digests"]["checks"] = "c" * 64
            changed["current"]["gate_digests"]["checks"] = "c" * 64
        else:
            changed["current"]["ref"][change] = "c" * 40
        async with database.transaction() as writer:
            await writer.execute(
                wait.update()
                .where(wait.c.id == opened.wait_id)
                .values(observation=changed)
            )

        if change != "gates":
            refreshed = await client.get_bound_inbox_item("default", opened.approval_id)
            assert refreshed.response.revision != review.response.revision
        with pytest.raises(ApiError) as failure:
            await client.respond_bound_inbox("default", opened.approval_id, answer)
        async with database.read_transaction() as reader:
            state = (
                await reader.execute(
                    select(
                        approval_request.c.status, approval_request.c.response
                    ).where(approval_request.c.id == opened.approval_id)
                )
            ).one()

    assert (failure.value.status, failure.value.code) == (409, "API006")
    assert fixture.reader is not None
    assert fixture.reader.calls == 0
    assert state == ("pending", None)

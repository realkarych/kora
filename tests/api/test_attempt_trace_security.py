import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256

import httpx
import pytest
from sqlalchemy import select, update
from starlette.types import Message

from kora.api.application import create_application
from kora.api.attempt_trace import AttemptTraceRoute
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.routes import RouteName
from kora.api.run_event_route import RunEventRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import api_token, attempt, run
from kora.db.tokens import REVOKED
from kora.ir.json import JsonObject
from kora.models.console import LOGIN_LINK_PATH
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.storage.content_files import content_path
from kora.protocols.authentication import AuthenticationContext, Principal, RequestInfo
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import SystemClock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from kora.standalone.console import InstalledConsole
from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)
from tests.api.run_read_support import authorization, token
from tests.api.support import HttpCall, RequestIds, client_for
from tests.api.test_attempt_trace_api import AGENT, CANARY, trace_path
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]
VIEWS = ("outline", "validation", "prompt", "raw_output", "turns")


async def unreadable(
    namespace: str, run_id: str, attempt_id: str, descriptor: ClaimRequestDescriptor
) -> JsonObject:
    pytest.fail("A denied or uncaptured attempt must not reach storage.")


@pytest.mark.asyncio
async def test_every_view_checks_the_full_scope_before_access(
    database: Database,
    api_capture: Capture,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        other = await seed.namespace("other")
        graph = await seed.graph(namespace)
        version = await seed.graph_version(graph)
        identity = await seed.run(namespace, graph, version)
        work = await seed.attempt(await seed.node(identity, "step"), status="created")
        unrelated = await seed.run(namespace, graph, version)
        foreign = await seed.attempt(await seed.node(unrelated, "step"))
    await token(database, namespace)
    auth = LocalTeamAuthenticator(database)
    route = AttemptTraceRoute(database, unreadable)
    app = create_application(
        auth,
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        attempt_trace=route,
    )
    path = RouteName.ATTEMPT_TRACE.format(
        ns="default", run="run_" + identity, attempt="att_" + work
    )
    headers = authorization()
    viewer = membership(namespace, viewer=True)
    allowed = membership(namespace, viewer=True, transcripts=True)
    elsewhere = membership(other, viewer=True, transcripts=True)

    async with client_for(app) as client:
        anonymous = await client.get(path)
        auth.memberships["saved-actor"] = (viewer, elsewhere)
        denied = [
            await client.get(path + "?view=" + view, headers=headers) for view in VIEWS
        ]
        auth.memberships["saved-actor"] = (elsewhere,)
        hidden = await client.get(path, headers=headers)
        auth.memberships["saved-actor"] = (allowed, elsewhere)
        outside = await client.get(path.replace("default", "other"), headers=headers)
        mismatched = await client.get(path.replace(work, foreign), headers=headers)
        visible = await client.get(path, headers=headers)
        invalid = [
            await client.get(path + "?" + query, headers=headers)
            for query in (
                "raw=1",
                "view=bad",
                "view=prompt&view=prompt",
                "view=validation&cursor=x",
                "limit=1",
                "view=turns&limit=0",
                "view=turns&limit=51",
                "max_bytes=1023",
                "max_bytes=262145",
                "max_bytes=1e4",
                "view=turns&cursor=bad",
                "view=raw_output&cursor=bad",
            )
        ]
        blind: list[httpx.Response] = []
        for arm in ("A", "B"):
            async with database.transaction() as writer:
                await writer.execute(
                    update(run)
                    .where(run.c.id == identity)
                    .values(idempotency_key="experiment " + arm)
                )
            blind.extend(
                [
                    await client.get(path + "?view=" + view, headers=headers)
                    for view in VIEWS
                ]
            )

    assert anonymous.status_code == 401
    assert all(
        response.status_code == 403 and response.json()["error"]["code"] == "API005"
        for response in denied
    )
    assert all(
        response.status_code == 404
        and response.json()["error"]["code"] == "API001"
        and response.json()["error"]["details"] == {}
        for response in (hidden, outside, mismatched, *blind)
    )
    assert visible.status_code == 200
    assert visible.json()["status"] == "queued"
    assert visible.json()["spans"][0]["duration_ms"] is None
    assert visible.json()["sections"]["prompt"]["availability"] == "unavailable"
    assert all(
        response.status_code == 422 and response.json()["error"]["code"] == "API003"
        for response in invalid
    )
    assert all(
        response.headers["cache-control"] == "no-store"
        for response in (anonymous, hidden, visible, *invalid, *denied, *blind)
    )
    assert database.units_in_flight() == 0


@dataclass
class PausedReader:
    records: AgentRecords
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    reads: int = 0
    ranges: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])

    async def read(
        self,
        namespace: str,
        run_id: str,
        attempt_id: str,
        descriptor: ClaimRequestDescriptor,
    ) -> JsonObject:
        self.reads += 1
        document = await self.records.trace_request(
            namespace, run_id, attempt_id, descriptor
        )
        await self.pause()
        return document

    async def read_range(
        self,
        namespace: str,
        run_id: str,
        attempt_id: str,
        content: ContentRef,
        offset: int,
        length: int,
    ) -> bytes:
        self.reads += 1
        self.ranges.append((offset, length))
        block = await self.records.trace_range(
            namespace, run_id, attempt_id, content, offset, length
        )
        await self.pause()
        return block

    async def pause(self) -> None:
        self.entered.set()
        try:
            await self.resume.wait()
        finally:
            self.released.set()


def reader_for(flow: Scenario) -> PausedReader:
    database = flow.database
    clock = SystemClock()
    storage = AgentArtifacts(database.settings.sqlite_path.parent / "artifacts")
    return PausedReader(
        AgentRecords(database, storage, clock, IdentifierGenerator(clock.now))
    )


@pytest.mark.asyncio
async def test_cursor_is_bound_to_reader_and_attempt(
    scenario: Scenario, api_capture: Capture
) -> None:
    data = CANARY * 140
    await scenario.execute(AGENT, {"input": data}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    async with scenario.database.read_transaction() as connection:
        namespace = await connection.scalar(
            select(run.c.namespace_id).where(run.c.id == scenario.run_id[4:])
        )
    assert isinstance(namespace, str)
    await token(scenario.database, namespace, transcripts=True)
    await scenario.execute(AGENT, {"input": data}, {"triage": {"groups": []}})
    second = await trace_path(scenario, "triage")
    headers = authorization(scenario.credential)
    query = "?view=prompt&max_bytes=1024"
    database = scenario.database
    reader = reader_for(scenario)
    reader.resume.set()
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        SystemClock(),
        RequestIds(),
        attempt_trace=AttemptTraceRoute(database, reader.read),
    )
    identity = path.split("/attempts/att_")[1].split("/")[0]
    async with database.read_transaction() as connection:
        record = ClaimRequestDescriptor.model_validate(
            await connection.scalar(
                select(attempt.c.execution_request).where(attempt.c.id == identity)
            )
        )
    content = (database.settings.sqlite_path.parent / "artifacts").joinpath(
        *content_path(record.storage_ref.address)
    )
    async with client_for(app) as client:
        initial = await client.get(path + query, headers=headers)
        other = await client.get(path + query, headers=authorization())
        cursor = initial.json()["next_cursor"]
        next_page = query + "&cursor=" + cursor
        tampered = next_page[:-1] + ("0" if cursor[-1] != "0" else "1")
        content.write_bytes(CANARY.encode())
        reads = reader.reads

        invalid = [
            await client.get(path + next_page, headers=authorization()),
            await client.get(second + next_page, headers=headers),
            await client.get(path + "?view=turns&cursor=" + cursor, headers=headers),
            await client.get(path + query + "&cursor=bad", headers=headers),
            await client.get(path + tampered, headers=headers),
        ]
        invalid_reads = reader.reads - reads
        corrupt = await client.get(path + next_page, headers=headers)

    assert initial.status_code == other.status_code == 200
    assert initial.json()["prompt_chunk"] == other.json()["prompt_chunk"]
    assert cursor != other.json()["next_cursor"]
    assert ([reply.status_code for reply in invalid], invalid_reads) == ([422] * 5, 0)
    assert reader.reads == reads + 1
    assert corrupt.status_code == 503
    assert corrupt.json()["error"]["code"] == "API011"
    assert CANARY not in corrupt.text
    for refused in invalid:
        assert refused.status_code == 422
        assert refused.json()["error"]["code"] == "API003"
        assert CANARY not in refused.text
        assert cursor not in refused.text
    assert all(
        reply.headers["cache-control"] == "no-store" for reply in [*invalid, corrupt]
    )


@pytest.mark.asyncio
async def test_zero_day_retention_starts_during_final_authentication(
    scenario: Scenario, api_capture: Capture
) -> None:
    await scenario.execute(AGENT, {"input": CANARY}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    database = scenario.database
    clock = AuthorityClock(SystemClock().now())
    reader = reader_for(scenario)
    reader.resume.set()
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == scenario.run_id[4:])
            .values(
                status="running",
                finished_at=None,
                retention_version=1,
                retention={"transcripts": "0d", "artifact_payloads": "forever"},
            )
        )

    class FinishDuringRefresh(StaticTokenAuthenticator):
        async def authenticate(
            self, request: RequestInfo, ctx: AuthenticationContext
        ) -> Principal:
            principal = await super().authenticate(request, ctx)
            if reader.released.is_set():
                async with database.transaction() as writer:
                    await writer.execute(
                        update(run)
                        .where(run.c.id == scenario.run_id[4:])
                        .values(status="succeeded", finished_at=clock.now())
                    )
            return principal

    app = create_application(
        FinishDuringRefresh({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        attempt_trace=AttemptTraceRoute(database, reader.read),
    )
    headers = authorization(scenario.credential)

    async with client_for(app) as client:
        response = await client.get(path + "?view=prompt", headers=headers)

    assert reader.reads == 1
    assert reader.released.is_set()
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == "API001"
    assert response.json()["error"]["details"] == {"reason": "trace_expired"}
    assert CANARY not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("expired", "trace_expired"),
        ("expiring", "trace_expired"),
        ("missing", "trace_unavailable"),
        ("cutoff", "trace_expired"),
    ],
)
async def test_continuation_reports_unavailable_evidence_only_for_its_reader(
    scenario: Scenario, state: str, reason: str
) -> None:
    await scenario.execute(AGENT, {"input": CANARY * 140}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    identity = path.split("/attempts/att_")[1].split("/")[0]
    database = scenario.database
    async with database.read_transaction() as connection:
        namespace = await connection.scalar(
            select(run.c.namespace_id).where(run.c.id == scenario.run_id[4:])
        )
        record = ClaimRequestDescriptor.model_validate(
            await connection.scalar(
                select(attempt.c.execution_request).where(attempt.c.id == identity)
            )
        )
    assert isinstance(namespace, str)
    await token(database, namespace, transcripts=True)
    headers = authorization(scenario.credential)
    url = path + "?view=prompt&max_bytes=1024"
    async with client_for(scenario.application) as client:
        first = await client.get(url, headers=headers)
        cursor = first.json()["next_cursor"]
        continuation = url + "&cursor=" + cursor
        async with database.transaction() as writer:
            if state == "cutoff":
                await writer.execute(
                    update(run)
                    .where(run.c.id == scenario.run_id[4:])
                    .values(
                        retention_version=1,
                        retention={"transcripts": "0d", "artifact_payloads": "forever"},
                    )
                )
            else:
                await writer.execute(
                    update(attempt)
                    .where(attempt.c.id == identity)
                    .values(
                        execution_request={
                            **record.model_dump(mode="json"),
                            "payload_state": state,
                        }
                    )
                )

        gone = await client.get(continuation, headers=headers)
        invalid = [
            await client.get(continuation, headers=authorization()),
            await client.get(path + "?view=turns&cursor=" + cursor, headers=headers),
            await client.get(url + "&cursor=bad", headers=headers),
            await client.get(
                continuation[:-1] + ("0" if cursor[-1] != "0" else "1"), headers=headers
            ),
        ]

    assert first.status_code == 200
    assert gone.status_code == 404
    assert gone.json()["error"]["code"] == "API001"
    assert gone.json()["error"]["details"] == {"reason": reason}
    assert all(response.status_code == 422 for response in invalid)
    assert all(response.json()["error"]["code"] == "API003" for response in invalid)
    for response in (gone, *invalid):
        assert response.headers["cache-control"] == "no-store"
        assert CANARY not in response.text
        assert cursor not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", [True, False])
@pytest.mark.parametrize("view", ["prompt", "raw_output", "turns"])
async def test_reauthenticate_reader_after_storage(
    scenario: Scenario,
    api_capture: Capture,
    browser: bool,
    view: str,
) -> None:
    await scenario.execute(
        AGENT,
        {"input": CANARY * 140},
        {"triage": {"groups": [{"topic": "billing"} for _ in range(75)]}},
    )
    path = await trace_path(scenario, "triage")
    reader = reader_for(scenario)
    database = scenario.database
    clock = SystemClock()
    auth = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {})).routes(
        database, clock, auth
    )
    app = create_application(
        auth,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        attempt_trace=AttemptTraceRoute(database, reader.read, reader.read_range),
        console=console,
    )
    bearer = authorization(scenario.credential)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
    ) as client:
        schema = await client.get(RouteName.SCHEMA.value, headers=bearer)
        headers = bearer
        if browser:
            path = "/console" + path
            link = await client.post(
                LOGIN_LINK_PATH,
                json={"namespace": "default", "run_id": scenario.run_id},
                headers=bearer,
            )
            await client.get(link.json()["url"], headers=REDEMPTION)
            headers = SAME_ORIGIN
        url = path + f"?view={view}&max_bytes=1024"
        reader.resume.set()
        first = await client.get(url, headers=headers)
        reader.resume.clear()
        reader.entered.clear()
        reader.released.clear()

        mixed = await client.get(
            "/console" + path.removeprefix("/console"),
            headers={**SAME_ORIGIN, **bearer},
        )
        cross = await client.get(
            "/console" + path.removeprefix("/console"),
            headers={"sec-fetch-site": "cross-site"},
        )
        async with asyncio.timeout(10):
            pending = asyncio.create_task(
                client.get(
                    url + "&cursor=" + first.json()["next_cursor"], headers=headers
                )
            )
            await reader.entered.wait()
            if browser:
                console.sessions.sessions.clear()
            else:
                async with database.transaction() as writer:
                    await writer.execute(
                        update(api_token)
                        .where(
                            api_token.c.digest
                            == sha256(scenario.credential.encode()).hexdigest()
                        )
                        .values(expires_at=REVOKED)
                    )
            reader.resume.set()
            denied = await pending

    assert first.status_code == 200
    assert RouteName.ATTEMPT_TRACE in schema.json()["paths"]
    assert RouteName.CONSOLE_ATTEMPT_TRACE not in schema.json()["paths"]
    assert mixed.status_code == cross.status_code == 403
    assert reader.reads == 2
    assert reader.released.is_set()
    assert denied.status_code == 401
    assert denied.headers["cache-control"] == "no-store"
    assert CANARY not in denied.text


def assert_cutoff_sections(
    outline: httpx.Response,
    sections: dict[str, httpx.Response],
    *,
    diagnosis: bool,
) -> None:
    expected = {
        "prompt": "expired",
        "validation": "expired" if diagnosis else "unavailable",
        "raw_output": "expired",
        "turns": "expired",
    }
    assert outline.status_code == 200
    assert outline.json()["validation_diagnosis"] is None
    assert {
        name: section["availability"]
        for name, section in outline.json()["sections"].items()
    } == expected
    assert sections.keys() == expected.keys()
    for view, availability in expected.items():
        response = sections[view]
        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["error"]["code"] == "API001"
        assert response.json()["error"]["details"] == {
            "reason": "trace_" + availability
        }
        assert CANARY not in response.text


@pytest.mark.asyncio
async def test_cutoff_only_expires_captured_sections_of_a_successful_attempt(
    scenario: Scenario,
) -> None:
    await scenario.execute(AGENT, {"input": CANARY}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    headers = authorization(scenario.credential)
    async with scenario.database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == scenario.run_id[4:])
            .values(
                retention_version=1,
                retention={"transcripts": "0d", "artifact_payloads": "forever"},
            )
        )

    async with client_for(scenario.application) as client:
        outline = await client.get(path, headers=headers)
        sections = {
            view: await client.get(path + "?view=" + view, headers=headers)
            for view in VIEWS[1:]
        }

    assert outline.json()["status"] == "succeeded"
    assert_cutoff_sections(outline, sections, diagnosis=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("shorter", "status"),
    [("transcripts", "failed"), ("artifact_payloads", "cancelled")],
)
@pytest.mark.parametrize("view", ["prompt", "raw_output", "turns"])
async def test_mixed_evidence_expires_exactly_at_earliest_cutoff_without_session(
    scenario: Scenario,
    api_capture: Capture,
    shorter: str,
    status: str,
    view: str,
) -> None:
    await scenario.execute(
        AGENT, {"input": CANARY}, {"triage": {"groups": [{}]}}, fails=True
    )
    path = await trace_path(scenario, "triage")
    database = scenario.database
    reader = reader_for(scenario)
    clock = AuthorityClock(SystemClock().now())
    policy = {"transcripts": "forever", "artifact_payloads": "forever", shorter: "1d"}
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == scenario.run_id[4:])
            .values(
                retention_version=1,
                retention=policy,
                finished_at=None,
                status="running",
            )
        )
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        attempt_trace=AttemptTraceRoute(database, reader.read, reader.read_range),
    )
    headers = authorization(scenario.credential)

    async with client_for(app) as client, asyncio.timeout(10):
        pending = asyncio.create_task(
            client.get(path + "?view=" + view, headers=headers)
        )
        await reader.entered.wait()
        async with database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == scenario.run_id[4:])
                .values(status=status, finished_at=clock.now() - timedelta(days=1))
            )
        reader.resume.set()
        crossed = await pending
        outline = await client.get(path, headers=headers)
        sections = {
            view: await client.get(path + "?view=" + view, headers=headers)
            for view in VIEWS[1:]
        }
        clock.moment -= timedelta(microseconds=1)
        live = await client.get(path + "?view=validation", headers=headers)

    assert crossed.status_code == 404
    assert crossed.json()["error"]["code"] == "API001"
    assert crossed.json()["error"]["details"] == {"reason": "trace_expired"}
    assert_cutoff_sections(outline, sections, diagnosis=True)
    assert live.status_code == 200
    assert live.json()["diagnosis"]["rule"] == "required"
    assert reader.reads == 2


@pytest.mark.asyncio
async def test_missing_descriptor_and_corrupt_present_bytes_are_distinct(
    scenario: Scenario,
    api_capture: Capture,
) -> None:
    await scenario.execute(AGENT, {"input": CANARY}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    identity = path.split("/attempts/att_")[1].split("/")[0]
    headers = authorization(scenario.credential)
    database = scenario.database
    async with database.read_transaction() as connection:
        record = ClaimRequestDescriptor.model_validate(
            await connection.scalar(
                select(attempt.c.execution_request).where(attempt.c.id == identity)
            )
        )
    content = (database.settings.sqlite_path.parent / "artifacts").joinpath(
        *content_path(record.storage_ref.address)
    )
    content.write_bytes(CANARY.encode())

    async with client_for(scenario.application) as client:
        corrupt = await client.get(path + "?view=prompt", headers=headers)
        async with database.transaction() as writer:
            await writer.execute(
                update(attempt)
                .where(attempt.c.id == identity)
                .values(
                    execution_request={
                        **record.model_dump(mode="json"),
                        "payload_state": "missing",
                    }
                )
            )
        missing = await client.get(path + "?view=prompt", headers=headers)
        outline = await client.get(path, headers=headers)

    assert corrupt.status_code == 503
    assert corrupt.json()["error"]["code"] == "API011"
    assert missing.status_code == 404
    assert missing.json()["error"]["details"] == {"reason": "trace_unavailable"}
    assert outline.json()["sections"]["prompt"]["availability"] == "missing"
    assert CANARY not in corrupt.text + missing.text + outline.text
    assert CANARY.encode() not in api_capture.reader.data


@dataclass
class Disconnect(HttpCall):
    dropped: asyncio.Event = field(default_factory=asyncio.Event)

    async def receive(self) -> Message:
        if not self.receives:
            self.receives += 1
            return {"type": "http.request", "body": b""}
        await self.dropped.wait()
        return {"type": "http.disconnect"}


@pytest.mark.asyncio
async def test_disconnect_cancels_pending_blob_read(
    scenario: Scenario,
    api_capture: Capture,
) -> None:
    await scenario.execute(AGENT, {"input": CANARY}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    reader = reader_for(scenario)
    app = create_application(
        StaticTokenAuthenticator({}, scenario.database),
        api_capture.diagnostics,
        SystemClock(),
        RequestIds(),
        attempt_trace=AttemptTraceRoute(scenario.database, reader.read),
    )
    call = Disconnect(
        path=path,
        headers=[(b"authorization", ("Bearer " + scenario.credential).encode())],
    )

    async with asyncio.timeout(10):
        pending = asyncio.create_task(call.run(app))
        await reader.entered.wait()
        call.dropped.set()
        await pending

    assert call.status == 503
    assert reader.released.is_set()
    assert CANARY.encode() not in call.body


@pytest.mark.asyncio
async def test_legacy_and_forever_retention_and_invalid_snapshot(
    scenario: Scenario, api_capture: Capture
) -> None:
    await scenario.execute(AGENT, {"input": CANARY}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage") + "?view=prompt"
    headers = authorization(scenario.credential)
    reader = reader_for(scenario)
    reader.resume.set()
    clock = AuthorityClock(SystemClock().now() + timedelta(days=366))
    app = create_application(
        StaticTokenAuthenticator({}, scenario.database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        attempt_trace=AttemptTraceRoute(scenario.database, reader.read),
    )
    forever = {"transcripts": "forever", "artifact_payloads": "forever"}
    snapshots: list[tuple[int | None, dict[str, str]]] = [
        (None, {}),
        (1, forever),
        (1, {**forever, "artifact_payloads": "0d"}),
        (1, {"transcripts": "forever"}),
    ]
    replies: list[httpx.Response] = []

    async with client_for(app) as client:
        for version, policy in snapshots:
            async with scenario.database.transaction() as writer:
                await writer.execute(
                    update(run)
                    .where(run.c.id == scenario.run_id[4:])
                    .values(retention_version=version, retention=policy)
                )
            replies.append(await client.get(path, headers=headers))

    assert [response.status_code for response in replies] == [200, 200, 404, 503]
    assert replies[2].json()["error"]["details"]["reason"] == "trace_expired"
    assert replies[3].json()["error"]["code"] == "API011"
    assert CANARY not in replies[2].text + replies[3].text
    assert reader.reads == 2

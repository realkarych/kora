import json

import httpx
import pytest

from kora.api.application import create_application
from kora.api.run_event_route import RunEventRoute
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.json import JsonObject
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import RequestIds, api_capture
from tests.api.test_console_session_page import change_token, grants
from tests.api.test_console_sessions import CURRENT_SESSION
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture"]


@pytest.mark.asyncio
async def test_session_discovery_and_continuation_without_a_namespace(
    database: Database, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        keys = [await seed.namespace(f"ns_{i}") for i in range(101)]
    owner = await token(database, keys[0])
    other = await token(database, keys[0], "different")
    await token(database, keys[0], "worker", "service")
    for identity in (owner, other):
        await change_token(database, identity, namespaces=grants(keys))
    clock = AuthorityClock()
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
    )

    async with (
        running_app(app) as origin,
        KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as client,
        httpx.AsyncClient(base_url=origin, trust_env=False) as http,
    ):
        env = {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL}
        page = await client.get_current_session()
        cursor = page.response.next_cursor
        if cursor is None:
            raise AssertionError("Expected a second session page.")
        continuation = await client.get_current_session(cursor=cursor)
        human = await kora(["session"], env)
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        outcomes: list[tuple[int, JsonObject, JsonObject]] = []
        try:
            for position in (None, cursor, "invalid"):
                arguments: JsonObject = {} if position is None else {"cursor": position}
                flags = [] if position is None else ["--cursor", position]
                cli = await kora(["session", "--json", *flags], env)
                reply = await session.request(
                    "tools/call", {"name": "kora_session", "arguments": arguments}
                )
                outcomes.append(
                    (cli.code, json.loads(cli.stdout), child(reply, "result"))
                )
        finally:
            code, stderr = await session.close()
        denied = await http.get(CURRENT_SESSION, headers=authorization("worker"))
        foreign = await http.get(
            CURRENT_SESSION,
            headers=authorization("different"),
            params={"cursor": cursor},
        )
        await change_token(database, owner, namespaces=[])
        empty = await client.get_current_session()

    assert code == human.code == 0
    assert b"ns_0  transcripts=yes" in human.stdout
    assert cursor.encode() in human.stdout
    assert len(page.response.items) == 100
    assert continuation.document["items"] == [{"name": "ns_100", "transcripts": True}]
    for (exit_code, document, result), expected in zip(
        outcomes[:2], (page, continuation), strict=True
    ):
        assert exit_code == 0
        assert result.get("isError") is not True
        assert result["structuredContent"] == document == expected.document
    failed, error, refused = outcomes[2]
    assert failed == 1
    assert refused["isError"] is True
    assert (
        child(error, "error")["code"]
        == child(refused, "structuredContent", "error")["code"]
        == "API003"
    )
    assert denied.status_code == 403
    assert foreign.status_code == 422
    assert empty.response.items == ()
    assert VIEWER_CREDENTIAL not in str(outcomes) + str(api_capture.finish())
    assert VIEWER_CREDENTIAL.encode() not in stderr + human.stdout + human.stderr

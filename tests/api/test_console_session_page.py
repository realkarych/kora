import asyncio
import base64
import os
import ssl
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Connection, select, update
from sqlalchemy import event as sql_events
from sqlalchemy.util import await_
from starlette.types import Message, Receive, Scope, Send

from kora.api.console_routes import CSRF, SESSION
from kora.api.console_session_page import RAW_QUERY_BYTES, take_session_query
from kora.api.console_sessions import SESSION_LIFETIME
from kora.api.exchange import COMPONENT
from kora.conformance.capture import Capture
from kora.db.connection import Database, DatabaseSettings
from kora.db.migrations import upgrade_database
from kora.db.tables import api_token, namespace
from kora.db.tokens import REVOKED
from kora.ir.json import parse_json_object
from kora.models.console import CurrentSessionPage, SessionNamespace
from kora.models.errors import ApiErrorEnvelope
from kora.models.run_events import CURSOR_BYTES, PAGE_BYTES
from kora.observability import Level, LoggingSettings, configure_process
from tests.api.console_browser_fixture import (
    PrivateChannels,
    browser_failure_reason,
    installed_listener,
    installed_session_page,
    seed_data,
)
from tests.api.support import api_capture
from tests.api.test_console_sessions import (
    AUTHORIZATION,
    CURRENT_SESSION,
    LOGOUT,
    ORIGIN,
    SAME_ORIGIN,
    VIEWER_CREDENTIAL,
    ConsoleExercise,
    console,
    console_exercise,
)
from tests.api.test_packaging import serving_installation
from tests.client.support import write_tls_material
from tests.db.closing import ConnectionLedger, WriterCutoffLoop, until
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.support.databases import copy_sqlite_template, encoded_sqlite_settings

__all__ = ["api_capture", "console", "serving_installation"]


@pytest.mark.asyncio
async def test_installed_session_page_requires_fresh_login_after_restart(
    serving_installation: Path, tmp_path: Path, sqlite_template: Path
) -> None:
    settings = copy_sqlite_template(sqlite_template, tmp_path / "session.sqlite")
    database = Database(settings)
    try:
        data = await seed_data(database)
    finally:
        await database.close()
    material = write_tls_material(tmp_path)
    context = ssl.create_default_context(cafile=str(material.authority))
    channels = PrivateChannels({data.first_credential.encode()}, [])
    async with (
        installed_listener(
            serving_installation, tmp_path, settings, material, channels
        ) as (origin, _),
        httpx.AsyncClient(base_url=origin, verify=context, trust_env=False) as client,
    ):
        session = await installed_session_page(client, data, channels)

    async with (
        installed_listener(
            serving_installation, tmp_path, settings, material, channels
        ) as (restarted, _),
        httpx.AsyncClient(
            base_url=restarted, verify=context, trust_env=False
        ) as client,
    ):
        stale = await client.get(
            CURRENT_SESSION, headers={**SAME_ORIGIN, "cookie": f"{SESSION}={session}"}
        )

    assert code(stale) == "API009"
    assert not any(
        marker in stream for marker in channels.markers for stream in channels.captured
    )


async def login(active: ConsoleExercise) -> None:
    assert (await active.redeem(await active.issue())).status_code == 303


async def current(active: ConsoleExercise, **params: str) -> httpx.Response:
    return await active.client.get(CURRENT_SESSION, headers=SAME_ORIGIN, params=params)


async def change_token(database: Database, token: str, **values: object) -> None:
    async with database.transaction() as writer:
        await writer.execute(
            update(api_token).where(api_token.c.id == token).values(values)
        )


def grants(keys: list[str]) -> list[dict[str, object]]:
    return [
        {"namespace_id": key, "transcripts": index % 2 == 0}
        for index, key in enumerate(keys)
    ]


def code(response: httpx.Response) -> str:
    return ApiErrorEnvelope.model_validate_json(response.content).error.code.value


@pytest.mark.asyncio
async def test_current_session_page_matches_openapi_and_releases_before_send(
    console: ConsoleExercise, database: Database, api_capture: Capture
) -> None:
    await login(console)
    operation = parse_json_object(
        parse_json_object(console.catalog[CURRENT_SESSION])["get"]
    )
    responses = parse_json_object(operation["responses"])
    success = parse_json_object(responses["200"])
    ledger = ConnectionLedger(database)
    outstanding: list[int] = []

    async def observe(scope: Scope, receive: Receive, send: Send) -> None:
        async def submit(message: Message) -> None:
            if message["type"] == "http.response.start":
                outstanding.append(ledger.outstanding)
            await send(message)

        await console.app(scope, receive, submit)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=observe),
        base_url=ORIGIN,
        trust_env=False,
        cookies=console.client.cookies,
    ) as client:
        page = await client.get(CURRENT_SESSION, headers=SAME_ORIGIN)
        public = await client.get(console.canonical_path)
    records = api_capture.finish()

    assert success["content"] == {
        "application/json": {
            "schema": {"$ref": "#/components/schemas/CurrentSessionPage"}
        }
    }
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert set(page.json()) == {
        "owner",
        "approve",
        "platform",
        "items",
        "next_cursor",
        "observed_at",
    }
    model = CurrentSessionPage.model_validate_json(page.content)
    assert (model.owner, model.approve, model.platform) == ("person", True, False)
    assert model.observed_at == console.clock.now()
    assert model.next_cursor is None
    assert page.json()["items"] == [{"name": "default", "transcripts": False}]
    assert code(public) == "API009"
    assert outstanding == [0, 0]
    [outcome] = [
        row for row in records if row.get("event") == "api.current_session.finished"
    ]
    assert (outcome["request_id"], outcome["rows"], outcome["bytes"]) == (
        page.headers["x-request-id"],
        1,
        len(page.content),
    )


def test_browser_failure_reasons_exclude_private_details() -> None:
    failures = (
        asyncio.CancelledError("private"),
        TimeoutError("private"),
        httpx.ReadTimeout("private"),
        AssertionError("private"),
        httpx.ReadError("private"),
        OSError("private"),
        ValueError("private"),
    )

    reasons = [browser_failure_reason(error) for error in failures]

    assert reasons == [
        "interrupted",
        "deadline",
        "deadline",
        "invalid-evidence",
        "http",
        "system",
        "operation-failed",
    ]


def test_session_maximum_wire_fields_fit_one_metadata_page() -> None:
    page = CurrentSessionPage(
        owner='"' * 256,
        approve=False,
        platform=False,
        items=tuple(
            SessionNamespace(name=f"s{index:063}", transcripts=False)
            for index in range(100)
        ),
        next_cursor="a" * CURSOR_BYTES,
        observed_at=AuthorityClock().now(),
    )

    content = page.model_dump_json().encode()

    assert len(content) <= 19 * 1024 < PAGE_BYTES


@pytest.mark.asyncio
async def test_current_session_pages_follow_grants_only(
    console: ConsoleExercise, database: Database, api_capture: Capture
) -> None:
    names = [f"space_{index:03d}".ljust(64, "x") for index in reversed(range(101))]
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ids = [await seed.namespace(name) for name in names]
        other = await seed.token(sha256(b"other-view").hexdigest())
        hidden = [await seed.namespace(f"hidden_{index}") for index in range(110)]
        hole = seed.new_id()
    await change_token(database, other, namespaces=grants(hidden))
    await change_token(database, console.token_id, namespaces=grants([hole, *ids]))
    await login(console)
    statements: list[str] = []
    engine = database.reader_engine.sync_engine

    def observe(
        _connection: Connection, _cursor: object, statement: str, *_unused: object
    ) -> None:
        if "FROM namespace" in statement:
            statements.append(statement)

    sql_events.listen(engine, "before_cursor_execute", observe)
    try:
        first = await current(console)
        page = CurrentSessionPage.model_validate_json(first.content)
        assert page.next_cursor is not None
        last = await current(console, cursor=page.next_cursor)
        denied = await current(console, hidden_0="selector_canary")
        records = api_capture.finish()
    finally:
        sql_events.remove(engine, "before_cursor_execute", observe)

    assert [item.name for item in page.items] == names[:100]
    assert [item.transcripts for item in page.items] == [i % 2 == 1 for i in range(100)]
    assert last.json()["items"] == [{"name": names[-1], "transcripts": False}]
    assert last.json()["next_cursor"] is None
    assert len(statements) == 3
    assert all(
        "namespace.id IN" in sql and "namespace.policy" not in sql for sql in statements
    )
    assert code(denied) == "API003"
    assert len(first.content) <= PAGE_BYTES
    cursor = base64.urlsafe_b64decode(page.next_cursor + "===")
    for marker in (
        VIEWER_CREDENTIAL,
        console.client.cookies[SESSION],
        console.client.cookies[CSRF],
        console.token_id,
        "hidden_",
        "selector_canary",
        "foreign",
        sha256(VIEWER_CREDENTIAL.encode()).hexdigest(),
    ):
        assert (
            marker.encode()
            not in first.content
            + last.content
            + denied.content
            + cursor
            + api_capture.reader.data
        )
    for marker in ("space_", "person", page.next_cursor, "transcripts"):
        assert marker.encode() not in cursor + api_capture.reader.data
    assert [
        rec["rows"] for rec in records if rec["event"] == "api.current_session.finished"
    ] == [100, 1, 0]


@pytest.mark.asyncio
async def test_current_session_continuation_rechecks_authority_and_order(
    console: ConsoleExercise, database: Database
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        a, b, c, d = [
            await seed.namespace(name) for name in ("alpha", "beta", "gamma", "delta")
        ]
    await change_token(database, console.token_id, namespaces=grants([a, b, c]))
    await login(console)
    first = await current(console, limit="1")
    cursor = first.json()["next_cursor"]
    assert first.json()["items"] == [{"name": "alpha", "transcripts": True}]

    await change_token(
        database,
        console.token_id,
        namespaces=grants([a, c, d]),
        approve=False,
        platform=True,
    )
    changed = await current(console, limit="1", cursor=cursor)
    refused: list[httpx.Response] = []
    for keys in ([c, d], [a, b], [c, a], [d, c, a]):
        await change_token(database, console.token_id, namespaces=grants(keys))
        refused.append(await current(console, limit="1", cursor=cursor))
    await change_token(database, console.token_id, namespaces=[])
    empty = await current(console)

    assert changed.json()["items"] == [{"name": "gamma", "transcripts": False}]
    assert changed.json()["next_cursor"] is None
    assert changed.json()["approve"] is False
    assert changed.json()["platform"] is True
    assert [code(item) for item in refused] == ["API003"] * 4
    assert empty.json()["items"] == []
    assert empty.json()["next_cursor"] is None


@pytest.mark.parametrize("extra", [0, 1])
def test_session_raw_query_is_removed_before_framework_parsing(extra: int) -> None:
    raw = b"&" * (RAW_QUERY_BYTES + extra)
    scope: Scope = {"query_string": raw}

    captured = take_session_query(scope)

    assert scope["query_string"] == b""
    assert captured == (None if extra else raw)


@pytest.mark.asyncio
async def test_current_session_selectors_cannot_authorize(
    console: ConsoleExercise, database: Database
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        keys = [await seed.namespace(name) for name in ("one", "two")]
    await change_token(database, console.token_id, namespaces=grants(keys))
    excessive = "x=" + "&" * RAW_QUERY_BYTES
    missing = await console.client.get(
        CURRENT_SESSION + "?" + excessive, headers={**SAME_ORIGIN, **AUTHORIZATION}
    )
    await login(console)
    cursor = (await current(console, limit="1")).json()["next_cursor"]
    invalid = [
        excessive,
        "limit=01",
        "limit=0",
        "limit=101",
        "limit=1&limit=1",
        "limit=",
        "cursor=",
        "cursor=bad",
        "cursor=a&cursor=b",
        "cursor=" + "a" * (CURSOR_BYTES + 1),
        "limit=2&cursor=" + cursor,
        "q=other",
        "limit=1&cursor=" + cursor + "=",
        "limit=1&cursor=" + cursor.replace(cursor[:1], "!", 1),
    ]

    rejected = [
        await console.client.get(CURRENT_SESSION + "?" + query, headers=SAME_ORIGIN)
        for query in invalid
    ]
    body = await console.client.request(
        "GET", CURRENT_SESSION, headers=SAME_ORIGIN, content=b"x"
    )
    await login(console)
    stale = await current(console, limit="1", cursor=cursor)

    assert code(missing) == "API009"
    assert all(code(item) == "API003" for item in [*rejected, body, stale])


@pytest.mark.asyncio
async def test_current_session_requires_the_exact_browser_ingress(
    console: ConsoleExercise,
) -> None:
    await login(console)
    session = console.client.cookies[SESSION]
    denied = [
        {},
        {"sec-fetch-site": "same-site"},
        {**SAME_ORIGIN, "origin": ORIGIN + "0"},
        {**SAME_ORIGIN, "host": "127.0.0.1:8481"},
    ]

    foreign = [
        await console.client.get(CURRENT_SESSION, headers=headers) for headers in denied
    ]
    duplicate = await console.client.get(
        CURRENT_SESSION,
        headers={**SAME_ORIGIN, "cookie": f"{SESSION}={session}; {SESSION}={session}"},
    )
    canonical = await console.client.get(
        CURRENT_SESSION, headers={**SAME_ORIGIN, "origin": ORIGIN}
    )
    alias = await console.client.get(
        CURRENT_SESSION.replace("current", "%63urrent"), headers=SAME_ORIGIN
    )
    console.clock.moment += SESSION_LIFETIME
    expired = await current(console)

    assert all(code(item) == "API005" for item in foreign)
    assert code(duplicate) == code(expired) == "API009"
    assert canonical.status_code == 200
    assert alias.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("owner", "API009"),
        ("id", "API009"),
        ("expiry", "API009"),
        ("revocation", "API009"),
        ("service", "API005"),
        ("failed", "API010"),
        ("unavailable", "API011"),
    ],
)
async def test_session_page_refuses_changed_identity_before_selectors(
    console: ConsoleExercise, database: Database, change: str, expected: str
) -> None:
    await login(console)
    assert (await current(console)).status_code == 200
    changes: dict[str, dict[str, object]] = {
        "owner": {"owner": "changed"},
        "id": {"id": "0" * 26},
        "expiry": {"expires_at": console.clock.now()},
        "revocation": {"expires_at": REVOKED},
        "service": {"kind": "service", "runtime": "local", "approve": False},
        "failed": {"namespaces": [{}]},
    }
    if change == "unavailable":
        await database.close()
    else:
        await change_token(database, console.token_id, **changes[change])

    refused = await current(console, cursor="invalid")

    assert code(refused) == expected
    assert b"changed" not in refused.content


@pytest.mark.asyncio
async def test_session_page_ignores_invalid_names_beyond_lookahead(
    console: ConsoleExercise, database: Database
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ids = [
            await seed.namespace(name) for name in ("once", "twice", "invalid_name!")
        ]
    await change_token(database, console.token_id, namespaces=grants(ids))
    await login(console)

    first = await current(console, limit="1")
    second = await current(console, limit="1", cursor=first.json()["next_cursor"])

    assert first.json()["items"][0]["name"] == "once"
    assert code(second) == "API010"
    assert b"invalid_name" not in second.content


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
async def test_sqlite_session_name_checks_complete_stored_text(
    tmp_path: Path, encoding: str, api_capture: Capture
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "session.db", encoding)
    await upgrade_database(settings)
    database = Database(settings)
    try:
        async with console_exercise(database, api_capture.diagnostics) as active:
            await login(active)
            async with database.transaction() as writer:
                key = await writer.scalar(
                    select(namespace.c.id).where(namespace.c.name == "default")
                )
            valid = await current(active)
            refused: list[httpx.Response] = []
            for invalid in ("valid\x00suffix", b"blob", "x" * 65536):
                async with database.transaction() as writer:
                    await writer.exec_driver_sql(
                        "UPDATE namespace SET name=? WHERE id=?", (invalid, key)
                    )
                refused.append(await current(active))
    finally:
        await database.close()

    assert valid.json()["items"] == [{"name": "default", "transcripts": False}]
    assert [code(item) for item in refused] == ["API010"] * 3


@pytest.mark.asyncio
async def test_session_page_stops_when_cursor_anchors_exceed_budget(
    console: ConsoleExercise, database: Database
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        ids = [await seed.namespace(name) for name in ("one", "two")]
    await change_token(database, console.token_id, namespaces=grants(ids))
    await login(console)
    cursor = (await current(console, limit="1")).json()["next_cursor"]
    await change_token(
        database,
        console.token_id,
        namespaces=grants([ids[0], *(f"{i:026}" for i in range(99999)), ids[1]]),
    )

    refused = await current(console, limit="1", cursor=cursor)

    assert code(refused) == "API002"
    assert refused.json()["error"]["details"] == {"reason": "read_budget_exceeded"}
    assert refused.json()["error"]["retryable"] is False
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_cancelled_session_page_settles_before_propagating(
    console: ConsoleExercise, database: Database, api_capture: Capture
) -> None:
    await login(console)
    entered, release = asyncio.Event(), asyncio.Event()
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)

    def hold(
        _connection: Connection, _cursor: object, statement: str, *_unused: object
    ) -> None:
        if "FROM namespace" in statement:
            entered.set()
            await_(release.wait())

    sql_events.listen(engine, "before_cursor_execute", hold)
    reading = asyncio.create_task(current(console))
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reading
            outstanding = ledger.outstanding
    finally:
        release.set()
        await asyncio.gather(reading, return_exceptions=True)
        sql_events.remove(engine, "before_cursor_execute", hold)

    assert outstanding == 0
    assert database.units_in_flight() == 0
    assert [
        row["code"]
        for row in api_capture.finish()
        if row["event"] == "api.current_session.finished"
    ] == ["interrupted"]


@pytest.mark.asyncio
async def test_logout_while_rechecking_session_releases_authorization(
    console: ConsoleExercise, database: Database
) -> None:
    await login(console)
    headers = {"origin": ORIGIN, "x-csrf-token": console.client.cookies[CSRF]}
    entered, release = asyncio.Event(), asyncio.Event()
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)

    def hold(
        _connection: Connection, _cursor: object, statement: str, *_unused: object
    ) -> None:
        if "FROM api_token" in statement:
            entered.set()
            await_(release.wait())

    sql_events.listen(engine, "before_cursor_execute", hold)
    reading = asyncio.create_task(current(console))
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            signed_out = await console.client.delete(LOGOUT, headers=headers)
            release.set()
            result = await reading
    finally:
        release.set()
        await asyncio.gather(reading, return_exceptions=True)
        sql_events.remove(engine, "before_cursor_execute", hold)

    assert signed_out.status_code == 204
    assert code(result) == "API009"
    assert ledger.outstanding == 0


def test_session_snapshot_timeout_releases_checkout(
    database_settings: DatabaseSettings, api_capture: Capture
) -> None:
    loop = WriterCutoffLoop()

    async def exercise() -> None:
        database = Database(database_settings)
        engine = database.reader_engine.sync_engine
        ledger = ConnectionLedger(database)

        def advance(
            _connection: Connection, _cursor: object, statement: str, *_unused: object
        ) -> None:
            if "FROM namespace" in statement:
                loop.advance_to(loop.time() + 6)

        try:
            async with console_exercise(database, api_capture.diagnostics) as active:
                await login(active)
                sql_events.listen(engine, "before_cursor_execute", advance)
                try:
                    refused = await current(active)
                finally:
                    sql_events.remove(engine, "before_cursor_execute", advance)
                assert code(refused) == "API002"
                assert refused.json()["error"]["details"] == {
                    "reason": "read_budget_exceeded"
                }
                assert ledger.outstanding == 0
        finally:
            await database.close()

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(exercise())


@pytest.mark.asyncio
async def test_session_page_survives_failed_sink(database: Database) -> None:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        diagnostics = configure_process(
            COMPONENT,
            LoggingSettings(level=Level.DEBUG),
            "api-session-sink",
            AuthorityClock().now,
            write_fd,
        )
        try:
            await until(lambda: diagnostics.snapshot().sink_failed)
            async with console_exercise(database, diagnostics) as active:
                await login(active)
                page = await current(active)
                refused = await current(active, limit="0")
        finally:
            diagnostics.shutdown(1)
    finally:
        os.close(write_fd)

    assert page.status_code == 200
    assert code(refused) == "API003"
    assert not diagnostics.writer_is_alive()

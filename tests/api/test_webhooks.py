import asyncio
import base64
import hmac
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, update
from sqlalchemy.util import await_

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.serving import ServingFailure
from kora.api.webhook_auth import WebhookKey
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import api_token, namespace
from kora.db.tokens import revoke_token
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.secret_value import SecretScope
from kora.standalone.console import InstalledConsole
from kora.standalone.webhook_keys import webhook_keys
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import authorization, token
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_launchable_graphs import publish
from tests.api.test_schedules import CREDENTIAL, DUE, PATH, SET, schedule
from tests.db.closing import ConnectionLedger
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock, seed_case

__all__ = ["api_capture", "preparer"]
MANAGE = PATH + "/webhooks/incoming"
HOOK = "/api/v1/hooks/default/report/incoming"
HEADERS = authorization(CREDENTIAL)
BODY = b'{ "name": "private-delivery-input" }'
MESSAGE = "msg_private_abc"
KEY = bytes(range(32))


def signed(
    clock: AuthorityClock,
    payload: bytes = BODY,
    *,
    message: str = MESSAGE,
    key: bytes = KEY,
    offset: int = 0,
) -> dict[str, str]:
    timestamp = str(int(clock.now().timestamp()) + offset)
    data = message.encode() + b"." + timestamp.encode() + b"." + payload
    signature = hmac.new(key, data, "sha256").digest()
    return {
        "webhook-id": message,
        "webhook-timestamp": timestamp,
        "webhook-signature": "v1," + base64.b64encode(signature).decode(),
        "content-type": "application/json",
    }


def install(directory: Path, binding_id: str, key: bytes = KEY) -> Path:
    path = directory / ("WEBHOOK_" + binding_id)
    path.write_bytes(b"whsec_" + base64.b64encode(key) + b"\n")
    path.chmod(0o600)
    return path


@dataclass
class Hooks:
    database: Database
    preparer: DeploymentPreparer
    capture: Capture
    clock: AuthorityClock
    directory: Path
    token_id: str
    viewer_id: str
    version: str

    def app(
        self, *, enabled: bool = True, keys: WebhookKey | None = None
    ) -> ApiExchange:
        auth = StaticTokenAuthenticator({}, self.database)
        console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
        return create_application(
            auth,
            self.capture.diagnostics,
            self.clock,
            RequestIds(),
            deployment_services(self.database, self.preparer, HARNESS),
            console=console.routes(self.database, self.clock, auth),
            webhook_keys=(keys or webhook_keys(self.directory)) if enabled else None,
        )

    def open(
        self, *, enabled: bool = True, host: str = "127.0.0.1"
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=self.app(enabled=enabled), client=(host, 1234)
            ),
            base_url=ORIGIN,
            trust_env=False,
        )

    async def configure(self, http: httpx.AsyncClient) -> Path:
        configured = await http.put(MANAGE, headers=HEADERS)
        assert configured.status_code == 200, configured.text
        return install(self.directory, configured.json()["items"][0]["binding_id"])


@pytest_asyncio.fixture
async def hooks(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> Hooks:
    identity = await seed_case(database, "default")
    viewer = await token(database, identity.principal.namespaces[0].namespace_id)
    directory = tmp_path / "webhooks"
    directory.mkdir(mode=0o700)
    test = Hooks(
        database,
        preparer,
        api_capture,
        AuthorityClock(DUE),
        directory,
        identity.principal.token_id,
        viewer,
        "",
    )
    async with KoraClient(
        "http://127.0.0.1", CREDENTIAL, asgi_app=test.app()
    ) as author:
        test.version = await publish(author)
    return test


@pytest.mark.asyncio
async def test_signed_lossy_float_does_not_consume_or_replay_delivery(
    hooks: Hooks,
) -> None:
    lossy = b'{"name":"report","items":[9.007199254740993e15]}'
    exact = b'{"name":"report","items":[9007199254740992.0]}'
    async with hooks.open() as http:
        await hooks.configure(http)
        invalid = signed(hooks.clock, lossy)
        corrected = signed(hooks.clock, exact)

        unsigned = await http.post(HOOK, content=lossy, headers=corrected)
        refused = await http.post(HOOK, content=lossy, headers=invalid)
        before = await start_rows(hooks.database)
        first = await http.post(HOOK, content=exact, headers=corrected)
        collision = await http.post(HOOK, content=lossy, headers=invalid)
        replay = await http.post(HOOK, content=exact, headers=corrected)
        rows = await start_rows(hooks.database)

    assert unsigned.status_code == 401
    assert not any(before.values())
    for response in (refused, collision):
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "API003"
    assert (first.status_code, replay.status_code) == (201, 200)
    assert replay.json() == first.json()
    assert len(rows["run"]) == len(rows["receipt"]) == 1
    assert (
        rows["run_inputs"][0]["params"]
        == b'{"items":[9007199254740992.0],"name":"report"}'
    )


@pytest.mark.asyncio
async def test_delivery_tracks_default_and_preserves_receipts_across_restart(
    hooks: Hooks,
) -> None:
    async with KoraClient(
        "http://127.0.0.1", CREDENTIAL, asgi_app=hooks.app()
    ) as author:
        newer = await publish(author, revision=2)
    base = PATH.removesuffix("/triggers")
    async with hooks.open() as http:
        path = await hooks.configure(http)
        weekly = await http.put(SET, headers=HEADERS, json=schedule(newer))
        original = signed(hooks.clock)
        first = await http.post(HOOK, content=BODY, headers=original)
        selected = await http.put(
            base + "/default-version",
            headers=HEADERS,
            json={"graph_version": hooks.version, "expected_graph_version": newer},
        )
    hooks.clock.moment += timedelta(days=2)
    rotated = KEY[::-1]
    install(hooks.directory, path.name.removeprefix("WEBHOOK_"), rotated)
    refreshed = signed(hooks.clock, key=rotated)
    changed = b'{"name":"changed"}'
    async with hooks.open() as http:
        stale = await http.post(HOOK, content=BODY, headers=original)
        obsolete = await http.post(HOOK, content=BODY, headers=signed(hooks.clock))
        updated = await http.put(MANAGE, headers=HEADERS)
        replay = await http.post(HOOK, content=BODY, headers=refreshed)
        different = await http.post(
            HOOK, content=changed, headers=signed(hooks.clock, changed, key=rotated)
        )
        next_delivery = await http.post(
            HOOK,
            content=BODY,
            headers=signed(hooks.clock, message="msg_next", key=rotated),
        )
        scheduled = await http.get(PATH, headers=HEADERS)
        rows = await start_rows(hooks.database)

    assert first.status_code == 201, first.text
    assert selected.status_code == weekly.status_code == updated.status_code == 200
    assert scheduled.json() == weekly.json()
    assert stale.status_code == obsolete.status_code == 401
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert replay.json()["graph_version_id"] == newer
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "API004"
    assert next_delivery.status_code == 201
    assert next_delivery.json()["graph_version_id"] == hooks.version
    assert len(rows["run"]) == len(rows["receipt"]) == 2
    assert all(
        row["payload"] == {} and row["auth_kind"] == "hmac" for row in rows["receipt"]
    )
    assert all(
        row["params"] == b'{"name":"private-delivery-input"}'
        for row in rows["run_inputs"]
    )
    diagnostics = str(hooks.capture.finish())
    for private in (
        MESSAGE,
        original["webhook-signature"],
        refreshed["webhook-signature"],
        path.read_text().strip(),
        "private-delivery-input",
    ):
        assert private not in diagnostics + str(rows["receipt"]) + replay.text


@pytest.mark.asyncio
async def test_management_and_delivery_are_opt_in_local_https_only(
    hooks: Hooks,
) -> None:
    async with (
        hooks.open(enabled=False) as off,
        hooks.open(host="192.0.2.1") as remote,
        hooks.open() as http,
    ):
        empty = await http.get(MANAGE + "/status", headers=HEADERS)
        schema = await http.get("/api/v1/openapi.json", headers=HEADERS)
        absent = await off.post(HOOK, content=BODY, headers=signed(hooks.clock))
        disabled = await off.put(MANAGE, headers=HEADERS)
        foreign = await remote.put(MANAGE, headers=HEADERS)
        plain = await http.put(
            ORIGIN.replace("https:", "http:") + MANAGE, headers=HEADERS
        )
        wrong_host = await http.post(HOOK, headers={"host": "elsewhere"})
        missing = await http.post(MANAGE + "/pause", headers=HEADERS)
        unsigned = await http.put(MANAGE)
        denied = await http.put(MANAGE, headers=authorization())
        body = await http.put(MANAGE, headers=HEADERS, json={"secret": "ignored"})
        duplicate = await asyncio.gather(
            *(http.put(MANAGE, headers=HEADERS) for _ in range(2))
        )
        visible = await http.get(MANAGE + "/status", headers=authorization())

    assert empty.json() == {"items": []}
    delivery = schema.json()["paths"]["/api/v1/hooks/{ns}/{graph}/{trigger_name}"][
        "post"
    ]
    assert "security" not in delivery
    assert delivery["responses"]["409"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ApiErrorEnvelope"
    }
    assert absent.status_code == disabled.status_code == missing.status_code == 404
    assert (
        foreign.status_code
        == plain.status_code
        == wrong_host.status_code
        == denied.status_code
        == 403
    )
    assert unsigned.status_code == 401
    assert body.status_code == 422
    assert visible.headers["cache-control"] == "no-store"
    assert visible.status_code == 200
    assert visible.json()["items"][0]["name"] == "incoming"
    assert all(r.status_code == 200 and r.json() == visible.json() for r in duplicate)


@pytest.mark.asyncio
async def test_delivery_requires_exact_signed_bytes_and_single_headers(
    hooks: Hooks,
) -> None:
    headers = signed(hooks.clock)
    async with hooks.open() as http:
        await hooks.configure(http)
        bad = [
            {},
            HEADERS,
            headers | HEADERS,
            headers | {"cookie": "test=1"},
            headers | {"webhook-id": "different"},
            signed(hooks.clock, message="msg.stamp"),
            signed(hooks.clock, offset=-301),
            signed(hooks.clock, offset=301),
            signed(hooks.clock, b'{"name":"private-delivery-input"}'),
            signed(hooks.clock, key=KEY[::-1]),
            *[
                list(headers.items()) + [(name, headers[name])]
                for name in headers
                if name.startswith("webhook-")
            ],
        ]

        refused = [
            await http.post(HOOK, content=BODY, headers=fields) for fields in bad
        ]
        errors = [
            await http.post(HOOK, content=body, headers=signed(hooks.clock, body))
            for body in (
                b"[]",
                b"false",
                b'{"count":1e400}',
                b'{"items":[{"value":9007199254740993.0}]}',
                b"{",
                b"{}",
                b'{"name":1}',
                b'{"name":"a","name":"b"}',
                b'{"name":NaN}',
                b'{"name":"\xff"}',
            )
        ]
        query = await http.post(HOOK + "?version=A", content=BODY, headers=headers)
        key = await http.post(
            HOOK, content=BODY, headers=headers | {"idempotency-key": "x"}
        )
        before = await start_rows(hooks.database)
        valid = signed(hooks.clock, offset=-300)
        valid["webhook-signature"] = (
            "v1,notcurrent v1a,unknown " + valid["webhook-signature"]
        )
        accepted = await http.post(HOOK, content=BODY, headers=valid)
        future = await http.post(
            HOOK, content=BODY, headers=signed(hooks.clock, offset=300)
        )

    assert all(
        r.status_code == 401 and r.json()["error"]["code"] == "API007" for r in refused
    )
    assert all(r.status_code == 422 for r in [*errors, query, key])
    for response in errors[:2]:
        assert response.json()["error"]["details"] == {
            "field_path": "params",
            "rule": "type",
            "expected": "object",
        }
    assert errors[2].json()["error"]["details"] == {
        "field_path": "params.count",
        "rule": "number_range",
        "expected": "finite number within double range",
    }
    assert errors[3].json()["error"]["details"] == {
        "field_path": "params.items[0].value",
        "rule": "number_precision",
        "expected": "number preserving integer precision",
    }
    assert "1e400" not in errors[2].text
    assert "9007199254740993" not in errors[3].text
    assert not any(before.values())
    assert accepted.status_code == 201
    assert future.status_code == 200
    assert future.json() == accepted.json()


@pytest.mark.asyncio
async def test_delivery_rechecks_authority_before_replay_and_capacity(
    hooks: Hooks,
) -> None:
    headers = signed(hooks.clock)
    fresh = signed(hooks.clock, message="next")
    database = hooks.database
    async with hooks.open() as http:
        await hooks.configure(http)
        async with database.transaction() as writer:
            await writer.execute(
                update(namespace).values(
                    policy={"concurrency": {"max_pending_runs": 1}}
                )
            )

        originals = await asyncio.gather(
            *(http.post(HOOK, content=BODY, headers=headers) for _ in range(2))
        )
        before = await start_rows(database)
        full = await http.post(HOOK, content=BODY, headers=fresh)
        paused = await http.post(MANAGE + "/pause", headers=HEADERS)
        again = await http.put(MANAGE, headers=HEADERS)
        withheld = await http.post(HOOK, content=BODY, headers=headers)
        resumed = await http.post(MANAGE + "/resume", headers=HEADERS)
        replay = await http.post(HOOK, content=BODY, headers=headers)
        async with database.transaction() as writer:
            await revoke_token(writer, hooks.token_id)
        denied = [
            await http.post(HOOK, content=BODY, headers=fields)
            for fields in (headers, fresh)
        ]
        after = await start_rows(database)

    assert sorted(r.status_code for r in originals) == [200, 201]
    assert originals[0].json() == originals[1].json() == replay.json()
    assert full.status_code == 409
    assert full.json()["error"]["code"] == "API002"
    assert paused.json() == again.json()
    assert paused.json()["items"][0]["paused"] is True
    assert resumed.json()["items"][0]["paused"] is False
    assert all(r.status_code == 403 for r in [withheld, *denied])
    assert after == before
    assert len(after["run"]) == 1
    assert database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_delivery_expiring_at_commit_rolls_back_then_allows_a_fresh_signature(
    hooks: Hooks,
) -> None:
    def expire(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if statement.startswith("INSERT INTO event "):
            hooks.clock.moment += timedelta(seconds=301)

    async with hooks.open() as http:
        await hooks.configure(http)
        engine = hooks.database.writer_engine.sync_engine
        event.listen(engine, "after_cursor_execute", expire)

        try:
            expired = await http.post(HOOK, content=BODY, headers=signed(hooks.clock))
        finally:
            event.remove(engine, "after_cursor_execute", expire)
        rolled_back = await start_rows(hooks.database)
        fresh = await http.post(HOOK, content=BODY, headers=signed(hooks.clock))

    assert expired.status_code == 401
    assert not any(rolled_back.values())
    assert fresh.status_code == 201


@pytest.mark.asyncio
async def test_delivery_key_is_private_and_specific_to_the_binding(
    hooks: Hooks,
) -> None:
    headers = signed(hooks.clock)
    async with hooks.open() as http:
        path = await hooks.configure(http)
        other = await http.put(MANAGE.replace("incoming", "other"), headers=HEADERS)
        extra = install(
            hooks.directory, other.json()["items"][0]["binding_id"], KEY[::-1]
        )

        crossed = await http.post(
            HOOK.replace("incoming", "other"), content=BODY, headers=headers
        )
        path.chmod(0o644)
        public = await http.post(HOOK, content=BODY, headers=headers)
        path.unlink()
        missing = await http.post(HOOK, content=BODY, headers=headers)
        path.symlink_to(extra)
        linked = await http.post(
            HOOK, content=BODY, headers=signed(hooks.clock, key=KEY[::-1])
        )
        path.unlink()
        install(hooks.directory, path.name.removeprefix("WEBHOOK_"), b"weak")
        weak = await http.post(
            HOOK, content=BODY, headers=signed(hooks.clock, key=b"weak")
        )
        hooks.directory.chmod(0o755)
        with pytest.raises(ServingFailure):
            webhook_keys(hooks.directory)

    assert all(r.status_code == 401 for r in (crossed, public, missing, linked, weak))
    assert not any((await start_rows(hooks.database)).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["pause", "cancel"])
async def test_interrupted_delivery_releases_its_slot_and_preserves_the_id(
    hooks: Hooks, interrupt: str
) -> None:
    ledger = ConnectionLedger(hooks.database)
    engine = hooks.database.reader_engine.sync_engine
    entered, release = asyncio.Event(), asyncio.Event()
    headers = signed(hooks.clock)

    def hold(connection: object, cursor: object, statement: str, *args: object) -> None:
        if hooks.preparer.busy and "graph_version_read_admission" in statement:
            entered.set()
            await_(release.wait())

    async with hooks.open() as http:
        await hooks.configure(http)
        event.listen(engine, "before_cursor_execute", hold)
        try:
            task = asyncio.create_task(http.post(HOOK, content=BODY, headers=headers))
            await asyncio.wait_for(entered.wait(), 10)
            if interrupt == "pause":
                paused = await http.post(MANAGE + "/pause", headers=HEADERS)
                resumed = await http.post(MANAGE + "/resume", headers=HEADERS)
                release.set()
                refused = await asyncio.wait_for(task, 10)
                assert paused.status_code == resumed.status_code == 200
                assert refused.status_code == 403
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 10)
        finally:
            release.set()
            event.remove(engine, "before_cursor_execute", hold)
        before = await start_rows(hooks.database)
        accepted = await http.post(HOOK, content=BODY, headers=headers)
        after = await start_rows(hooks.database)

    assert not any(before.values())
    assert accepted.status_code == 201
    assert len(after["receipt"]) == 1
    assert ledger.outstanding == hooks.database.units_in_flight() == 0
    assert not hooks.preparer.busy


@pytest.mark.asyncio
async def test_rebinding_keeps_delivery_identity_and_uses_the_new_authority(
    hooks: Hooks,
) -> None:
    alternate = authorization()
    signed_request = signed(hooks.clock)
    async with hooks.open() as http:
        path = await hooks.configure(http)
        first = await http.post(HOOK, headers=signed_request, content=BODY)
        assert first.status_code == 201
        async with hooks.database.transaction() as writer:
            await revoke_token(writer, hooks.token_id)
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == hooks.viewer_id)
                .values(platform=True)
            )

        refused = await http.post(HOOK, headers=signed_request, content=BODY)
        rebound = await http.put(MANAGE, headers=alternate)
        replay = await http.post(HOOK, headers=signed_request, content=BODY)
        another = await http.post(
            HOOK, headers=signed(hooks.clock, message="next"), content=BODY
        )
        async with hooks.database.transaction() as writer:
            await revoke_token(writer, hooks.viewer_id)
        withheld = await http.post(HOOK, headers=signed_request, content=BODY)
        records = await start_rows(hooks.database)

    assert refused.status_code == withheld.status_code == 403
    assert rebound.status_code == 200
    assert "WEBHOOK_" + rebound.json()["items"][0]["binding_id"] == path.name
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert another.status_code == 201
    assert another.json()["run_id"] != first.json()["run_id"]
    assert len(records["receipt"]) == len(records["run"]) == 2


@pytest.mark.asyncio
async def test_parallel_webhook_bodies_are_bounded_before_reading(hooks: Hooks) -> None:
    capacity = min(4, hooks.database.snapshot_capacity)
    entered = asyncio.Barrier(capacity + 1)
    release = asyncio.Event()
    read_extra = False

    async def stalled() -> AsyncIterator[bytes]:
        yield b"{"
        await entered.wait()
        await release.wait()
        yield b"}"

    async def extra() -> AsyncIterator[bytes]:
        nonlocal read_extra
        read_extra = True
        yield BODY

    headers = signed(hooks.clock)
    async with hooks.open() as http:
        await hooks.configure(http)
        tasks = [
            asyncio.create_task(http.post(HOOK, content=stalled(), headers=headers))
            for _ in range(capacity)
        ]
        try:
            await asyncio.wait_for(entered.wait(), 10)
            overflow = await http.post(HOOK, content=extra(), headers=headers)
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            restored = await http.post(HOOK, content=BODY, headers=headers)
        finally:
            release.set()
            pending = await asyncio.gather(*tasks[1:])
        replay = await http.post(HOOK, content=BODY, headers=headers)

    assert overflow.status_code == 503
    assert overflow.json()["error"]["retryable"] is True
    assert not read_extra
    assert restored.status_code == 201
    assert all(response.status_code == 401 for response in pending)
    assert replay.status_code == 200
    assert replay.json() == restored.json()
    assert hooks.database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_cancelled_delivery_keeps_its_slot_until_key_read_finishes(
    hooks: Hooks,
) -> None:
    capacity = min(4, hooks.database.snapshot_capacity)
    loop = asyncio.get_running_loop()
    entered = asyncio.Queue[bool]()
    release = threading.Event()
    keys = webhook_keys(hooks.directory)
    assert keys is not None

    def held(
        binding_id: str,
        signed_payload: bytes,
        signatures: str,
        scope: SecretScope,
    ) -> bool:
        loop.call_soon_threadsafe(entered.put_nowait, True)
        if not release.wait(20):
            raise AssertionError("The test did not release the key read.")
        return keys(binding_id, signed_payload, signatures, scope)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=hooks.app(keys=held)),
        base_url=ORIGIN,
        trust_env=False,
    ) as http:
        await hooks.configure(http)
        headers = signed(hooks.clock)
        tasks = [
            asyncio.create_task(http.post(HOOK, content=BODY, headers=headers))
            for _ in range(capacity)
        ]
        try:
            for _ in tasks:
                await asyncio.wait_for(entered.get(), 10)
            for task in tasks:
                task.cancel()
            observed = asyncio.Event()
            loop.call_soon(observed.set)
            await observed.wait()
            blocked = await http.post(HOOK, content=BODY, headers=headers)
        finally:
            release.set()
            cancelled = await asyncio.gather(*tasks, return_exceptions=True)
        before = await start_rows(hooks.database)
        fresh = await http.post(HOOK, content=BODY, headers=headers)

    assert blocked.status_code == 503
    assert all(isinstance(result, asyncio.CancelledError) for result in cancelled)
    assert not any(before.values())
    assert fresh.status_code == 201
    assert hooks.database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_expired_uploads_release_delivery_capacity(hooks: Hooks) -> None:
    capacity = min(4, hooks.database.snapshot_capacity)
    release = asyncio.Event()

    async def incomplete() -> AsyncIterator[bytes]:
        yield b"{"
        await release.wait()

    headers = signed(hooks.clock)
    async with hooks.open() as http:
        await hooks.configure(http)

        expired = await asyncio.gather(
            *(
                http.post(HOOK, content=incomplete(), headers=headers)
                for _ in range(capacity)
            )
        )
        accepted = await http.post(HOOK, content=BODY, headers=headers)
        saved = await start_rows(hooks.database)

    assert all(response.status_code == 503 for response in expired)
    assert accepted.status_code == 201
    assert len(saved["receipt"]) == len(saved["run"]) == 1
    assert hooks.database.units_in_flight() == 0

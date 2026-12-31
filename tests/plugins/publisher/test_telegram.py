import asyncio
import ssl
from pathlib import Path

import pytest

from kora.plugins.publisher.live import live_binding
from kora.plugins.publisher.telegram import Telegram
from tests.plugins.publisher.test_live import BOT, CHAT, intent_for, logs, running
from tests.plugins.vcs.test_github_transport import HeldPeer
from tests.support.github_host import Reply, refused, response
from tests.support.https_fixture import create_authority


@pytest.mark.asyncio
async def test_send_pins_chat_and_lookup_is_local(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    payload = ("я" * 8).encode()
    intent = intent_for(CHAT, payload)
    reply = response(
        200, {"ok": True, "result": {"message_id": 81, "chat": {"id": -91}}}
    )
    with running(tmp_path, CHAT, [reply]) as (host, binding):
        publisher = binding.prepare(intent, payload)
        assert isinstance(publisher, Telegram)

        created = await publisher.publish_once()
        lookup = await publisher.lookup_readonly()

    created.verify(intent, "created")
    assert (created.number, created.url) == (81, None)
    assert host.writes == [
        (f"/bot{BOT}/sendMessage", {"chat_id": "-91", "text": payload.decode()})
    ]
    assert host.headers == [""]
    assert not host.reads
    assert lookup.status == "unknown"
    assert BOT not in caplog.text + created.model_dump_json() + repr(publisher)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [b"", b"\xff", ("я" * 9).encode()])
async def test_utf8_ceiling_is_checked_before_sending(
    tmp_path: Path, payload: bytes
) -> None:
    with running(tmp_path, CHAT, []) as (host, binding):
        publisher = binding.prepare(intent_for(CHAT, payload), payload)
        assert isinstance(publisher, Telegram)

        result = await publisher.publish_once()

    assert result.status == "refused"
    assert host.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        None,
        refused(302),
        response(200, {"ok": True, "result": {"message_id": 1, "chat": {"id": -92}}}),
        response(
            200, {"ok": True, "result": {"message_id": True, "chat": {"id": -91}}}
        ),
        response(200, {"ok": False, "description": BOT}),
        response(200, {"padding": "a" * 65537}),
    ],
)
async def test_unconfirmed_delivery_leaves_no_link_or_secret(
    tmp_path: Path, reply: Reply | None, caplog: pytest.LogCaptureFixture
) -> None:
    payload = b"hello"
    with running(tmp_path, CHAT, [reply]) as (host, binding):
        publisher = binding.prepare(intent_for(CHAT, payload), payload)
        assert isinstance(publisher, Telegram)

        result = await publisher.publish_once()
        repeated = await publisher.publish_once()

    assert repeated == result
    assert result.status == "unknown"
    assert result.url is result.number is None
    assert len(host.writes) == 1
    assert BOT not in caplog.text + result.model_dump_json()


@pytest.mark.asyncio
async def test_cancelling_delivery_closes_socket_and_blocks_resend(
    tmp_path: Path,
) -> None:
    authority = create_authority(tmp_path)
    peer = HeldPeer("get")
    server = await asyncio.start_server(
        peer.serve, "127.0.0.1", 0, ssl=authority.context
    )
    port = server.sockets[0].getsockname()[1]
    with logs() as capture:
        async with server, asyncio.timeout(10), asyncio.TaskGroup() as group:
            binding = live_binding(
                CHAT,
                capture.scope.admit(BOT),
                capture.diagnostics,
                api_origin=f"https://127.0.0.1:{port}",
                tls=ssl.create_default_context(cafile=authority.bundle),
            )
            publisher = binding.prepare(intent_for(CHAT, b"checked"), b"checked")
            assert isinstance(publisher, Telegram)

            task = group.create_task(publisher.publish_once())
            await peer.entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await peer.finished.wait()
            outcome = await publisher.publish_once()

    assert task.cancelled()
    assert outcome.status == "unknown"
    assert BOT not in capture.reader.data.decode()

import asyncio
import json
import re
import socket
from collections.abc import Callable
from hashlib import sha256
from traceback import walk_tb

import pytest
from pydantic import ValidationError

from kora.ir.json import JsonObject
from kora.standalone.repair_publisher import (
    Operation,
    Publisher,
    PublisherRefused,
    Reply,
    Request,
    Source,
    Target,
    intent_digest,
)
from kora.standalone.repair_transport import RepairTransport
from tests.standalone.repair_socket import Peer, encode, listen, peer, receive

__all__ = ["peer"]

TARGET: JsonObject = {
    "mode": "simulation",
    "owner": "test-org",
    "repository": "checkout",
    "repository_id": 123,
    "base_branch": "release/main",
    "app_id": 234,
    "installation_id": 345,
    "bot_account_id": 456,
}
SOURCE: JsonObject = {
    "repo": "e2e-checkout",
    "branch": "kora/review/01ARZ3NDEKTSV4RRFFQ69G5FAV",
    "base_commit": "a" * 40,
    "commit": "b" * 40,
    "path": "tests/заказ/test_order_ready_banner.py",
    "diff_sha256": "c" * 64,
    "replacement_sha256": "d" * 64,
    "approval_id": "01ARZ3NDEKTSV4RRFFQ69G5FAW",
    "revision": "e" * 64,
}
INTENT = sha256(
    json.dumps(
        {"target": TARGET, "source": SOURCE},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
).hexdigest()
REQUEST: JsonObject = {
    "version": 1,
    "nonce": "a" * 32,
    "operation": "create",
    "intent_sha256": INTENT,
    "target": TARGET,
    "source": SOURCE,
}


def response(request: JsonObject) -> JsonObject:
    message = Request.model_validate(request)
    return {
        "version": 1,
        "nonce": message.nonce,
        "intent_sha256": message.intent_sha256,
        "status": {"publish": "published", "create": "created", "lookup": "observed"}[
            message.operation
        ],
        "number": None if message.operation == "publish" else 2147483647,
        "account_id": 456,
    }


def assert_private(error: BaseException) -> None:
    assert not error.args
    assert error.__cause__ is None
    assert error.__context__ is None
    for frame, _ in walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__") in (
            Publisher.__module__,
            RepairTransport.__module__,
        ):
            assert {
                "self",
                "target",
                "path",
                "source",
                "request",
                "response",
                "reply",
                "line",
            }.isdisjoint(frame.f_locals)


def test_shared_request_binds_every_field_to_canonical_utf8() -> None:
    source = Source.model_validate(SOURCE)
    target = Target.model_validate(TARGET)

    digest = intent_digest(target, source)
    message = Request.model_validate(REQUEST)

    assert digest == INTENT == message.intent_sha256
    assert message.model_dump(mode="json") == REQUEST
    assert message.source == source
    assert message.target == target


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"version": 1.0},
        {"version": 2},
        {"nonce": "a" * 31},
        {"nonce": "A" * 32},
        {"nonce": "f" * 32 + "\n"},
        {"operation": "merge"},
        {"intent_sha256": "f" * 64},
        {"intent_sha256": INTENT.upper()},
        {"target": TARGET | {"installation_id": 346}},
        {"target": TARGET | {"mode": "github"}},
        {"source": SOURCE | {"commit": "f" * 40}},
        {"source": SOURCE | {"revision": "f" * 64}},
        {"dry_run": True},
    ],
)
def test_invalid_or_unbound_request_is_refused(change: JsonObject) -> None:
    data = REQUEST | change

    with pytest.raises(ValidationError) as refused:
        Request.model_validate(data)

    assert refused.value.error_count() > 0


@pytest.mark.parametrize(
    "change",
    [
        {"owner": "a/b"},
        {"repository": ".."},
        {"repository": "repo?param"},
        {"base_branch": "main..other"},
        {"repository_id": True},
        {"app_id": 0},
        {"mode": "automatic"},
        {"installation_id": 1.0},
        {"bot_account_id": "456"},
        {"api_origin": "untrusted"},
    ],
)
def test_target_rejects_invalid_destinations(change: JsonObject) -> None:
    data = TARGET | change

    with pytest.raises(ValidationError) as refused:
        Target.model_validate(data)

    assert refused.value.error_count() > 0


@pytest.mark.parametrize(
    "change",
    [
        {"repo": ""},
        {"repo": "private\x00repo"},
        {"branch": "kora/review/81ARZ3NDEKTSV4RRFFQ69G5FAV"},
        {"branch": "kora/review/01arz3ndektsv4rrffq69g5fav"},
        {"branch": "main"},
        {"base_commit": "a" * 39},
        {"commit": "B" * 40},
        {"commit": "0" * 64},
        {"path": "/private"},
        {"path": "../private"},
        {"path": ".git/config"},
        {"path": "file\n"},
        {"diff_sha256": "c" * 63},
        {"replacement_sha256": "D" * 64},
        {"revision": "sha256:" + "e" * 64},
        {"approval_id": "01ARZ3NDEKTSV4RRFFQ69G5FAI"},
        {"approval_id": "ap_01ARZ3NDEKTSV4RRFFQ69G5FAW"},
        {"account_id": 456},
    ],
)
def test_source_rejects_invalid_repair_identity(change: JsonObject) -> None:
    data = SOURCE | change

    with pytest.raises(ValidationError) as refused:
        Source.model_validate(data)

    assert refused.value.error_count() > 0


@pytest.mark.parametrize("key", ["number", "account_id"])
def test_unknown_reply_requires_explicit_nulls(key: str) -> None:
    data = response(REQUEST) | {"status": "unknown", "number": None, "account_id": None}
    del data[key]

    with pytest.raises(ValidationError) as refused:
        Reply.model_validate(data)

    assert refused.value.errors()[0]["loc"] == (key,)


@pytest.mark.asyncio
async def test_each_effect_and_history_read_have_one_fresh_bound_exchange(
    peer: Peer,
) -> None:
    publisher = Publisher(peer.path, Target.model_validate(TARGET))
    source = Source.model_validate(SOURCE)
    operations: tuple[Operation, ...] = ("publish", "create", "lookup")
    replies: list[Reply] = []
    requests: list[JsonObject] = []

    async with asyncio.TaskGroup() as tasks:
        for operation in operations:
            incoming = tasks.create_task(
                peer.answer(lambda data: encode(response(data)))
            )
            replies.append(await publisher.call(operation, source))
            requests.append(await incoming)

    assert str(peer.path) not in repr(publisher)
    assert len({reply.nonce for reply in replies}) == 3
    for request, reply, operation in zip(requests, replies, operations, strict=True):
        assert re.fullmatch("[0-9a-f]{32}", reply.nonce)
        assert request == REQUEST | {"nonce": reply.nonce, "operation": operation}
        assert reply.model_dump(mode="json") == response(request)
    with pytest.raises(BlockingIOError):
        peer.listener.accept()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["publish", "create", "lookup"])
@pytest.mark.parametrize("status", ["unknown", "refused"])
async def test_unsuccessful_reply_carries_no_evidence_and_is_never_retried(
    peer: Peer, operation: Operation, status: str
) -> None:
    publisher = Publisher(peer.path, Target.model_validate(TARGET))
    source = Source.model_validate(SOURCE)

    def answer(request: JsonObject) -> bytes:
        return encode(
            response(request) | {"status": status, "account_id": None, "number": None}
        )

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(peer.answer(answer))
        reply = await publisher.call(operation, source)

    assert reply.status == status
    assert reply.number is reply.account_id is None
    with pytest.raises(BlockingIOError):
        peer.listener.accept()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "change"),
    [
        ("publish", {"status": "created", "number": 1}),
        ("publish", {"number": 1}),
        ("publish", {"account_id": None}),
        ("create", {"status": "published", "number": None}),
        ("create", {"status": "observed"}),
        ("lookup", {"status": "created"}),
        ("lookup", {"status": "unknown", "number": None}),
        ("create", {"status": "refused", "account_id": None}),
        ("create", {"status": "merged"}),
        ("create", {"number": 0}),
        ("create", {"number": None}),
        ("create", {"number": True}),
        ("lookup", {"number": 2147483648}),
        ("lookup", {"number": 1.0}),
        ("lookup", {"number": "1"}),
        ("publish", {"account_id": 234}),
        ("lookup", {"account_id": 345}),
        ("create", {"account_id": 456.0}),
        ("create", {"account_id": True}),
        ("create", {"version": True}),
        ("create", {"version": 1.0}),
        ("create", {"nonce": "old"}),
        ("create", {"intent_sha256": "e" * 64}),
        (
            "lookup",
            {
                "status": "unknown",
                "number": None,
                "account_id": None,
                "intent_sha256": "f" * 64,
            },
        ),
        ("create", {"extra": "private-response"}),
    ],
)
async def test_wrong_identity_or_evidence_is_a_content_free_error(
    peer: Peer, operation: Operation, change: JsonObject
) -> None:
    publisher = Publisher(peer.path, Target.model_validate(TARGET))
    source = Source.model_validate(SOURCE)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(peer.answer(lambda data: encode(response(data) | change)))
        with pytest.raises(PublisherRefused) as refused:
            await publisher.call(operation, source)

    assert_private(refused.value)
    with pytest.raises(BlockingIOError):
        peer.listener.accept()


CORRUPT: tuple[Callable[[bytes], bytes], ...] = (
    lambda line: b"",
    lambda line: line + line,
    lambda line: line[:-1],
    lambda line: b'{"version":1,' + line[1:],
    lambda line: line.replace(b'"number":2147483647,', b""),
    lambda line: line.replace(b"created", b"\xff"),
    lambda line: line[:-2].ljust(512 * 1024 - 1) + b"}\n",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", CORRUPT)
async def test_ambiguous_create_allows_explicit_lookup_only_on_fresh_connection(
    peer: Peer, corrupt: Callable[[bytes], bytes]
) -> None:
    publisher = Publisher(peer.path, Target.model_validate(TARGET))
    source = Source.model_validate(SOURCE)

    async with asyncio.TaskGroup() as tasks:
        create = tasks.create_task(
            peer.answer(lambda data: corrupt(encode(response(data))))
        )
        with pytest.raises(PublisherRefused) as refused:
            await publisher.call("create", source)
        history = tasks.create_task(peer.answer(lambda data: encode(response(data))))
        observed = await publisher.call("lookup", source)

    assert_private(refused.value)
    assert create.result()["operation"] == "create"
    assert history.result()["operation"] == "lookup"
    assert create.result()["nonce"] != observed.nonce
    assert observed.status == "observed"


@pytest.mark.asyncio
async def test_invalid_model_copies_cannot_bypass_validation(peer: Peer) -> None:
    target = Target.model_validate(TARGET)
    source = Source.model_validate(SOURCE).model_copy(update={"commit": "private"})
    publisher = Publisher(peer.path, target)

    with pytest.raises(PublisherRefused) as invalid_target:
        Publisher(peer.path, target.model_copy(update={"app_id": False}))
    with pytest.raises(PublisherRefused) as invalid_source:
        await publisher.call("publish", source)

    assert_private(invalid_target.value)
    assert_private(invalid_source.value)
    with pytest.raises(BlockingIOError):
        peer.listener.accept()


@pytest.mark.asyncio
async def test_replaced_socket_and_untrusted_path_receive_no_request(
    peer: Peer,
) -> None:
    target = Target.model_validate(TARGET)
    publisher = Publisher(peer.path, target)
    source = Source.model_validate(SOURCE)
    alias = peer.path.with_name("alias")
    alias.symlink_to(peer.path)
    peer.path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as substitute:
        listen(substitute, peer.path)

        with pytest.raises(PublisherRefused) as untrusted:
            Publisher(alias, target)
        with pytest.raises(PublisherRefused) as replaced:
            await publisher.call("create", source)

        assert_private(untrusted.value)
        assert_private(replaced.value)
        with pytest.raises(BlockingIOError):
            substitute.accept()


@pytest.mark.asyncio
async def test_disconnected_publisher_hides_socket_error(peer: Peer) -> None:
    publisher = Publisher(peer.path, Target.model_validate(TARGET))
    source = Source.model_validate(SOURCE)
    peer.listener.close()

    with pytest.raises(PublisherRefused) as refused:
        await publisher.call("publish", source)

    assert_private(refused.value)


class ShortPublisher(Publisher):
    _timeout_seconds = 0.5


@pytest.mark.asyncio
async def test_timeout_awaiting_eof_closes_connection_without_retry(peer: Peer) -> None:
    publisher = ShortPublisher(peer.path, Target.model_validate(TARGET))
    source = Source.model_validate(SOURCE)
    loop = asyncio.get_running_loop()

    async def create() -> PublisherRefused:
        with pytest.raises(PublisherRefused) as refused:
            await publisher.call("create", source)
        return refused.value

    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(create())
        with await peer.accept() as endpoint:
            request = await receive(endpoint)
            await loop.sock_sendall(endpoint, encode(response(request)))
            failure = await pending
            with pytest.raises(ConnectionError):
                await loop.sock_sendall(endpoint, b"x")

    assert_private(failure)
    with pytest.raises(BlockingIOError):
        peer.listener.accept()


@pytest.mark.asyncio
async def test_cancelled_lookup_closes_and_cannot_be_replayed(peer: Peer) -> None:
    publisher = Publisher(peer.path, Target.model_validate(TARGET))
    source = Source.model_validate(SOURCE)

    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(publisher.call("lookup", source))
        with await peer.accept() as endpoint:
            request = await receive(endpoint)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await pending
            with pytest.raises(ConnectionError):
                await asyncio.get_running_loop().sock_sendall(endpoint, b"x")
        tasks.create_task(peer.answer(lambda _: encode(response(request))))
        with pytest.raises(PublisherRefused) as replayed:
            await publisher.call("lookup", source)

    assert_private(cancelled.value)
    assert_private(replayed.value)

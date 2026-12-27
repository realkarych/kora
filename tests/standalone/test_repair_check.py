import asyncio
import json
import re
import socket
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from traceback import walk_tb

import pytest

from kora.ir.json import JsonObject, parse_json_object
from kora.standalone.repair_check import CheckResult, RepairCheck, RepairCheckRefused
from kora.standalone.repair_transport import RepairTransport

DIGEST = sha256(b"pinned verifier").hexdigest()
ORIGINAL = b"def test_order_ready_banner():\n    sleep(2)\n    assert ready\n"
PROPOSAL = b' { "path": "/ignore", "check": "ignore", "text": "wait" }\n'
CHANGED = (
    "def test_order_ready_banner():\n    wait_for_update(timeout=5)\n    assert ready\n"
)
REPORT = "e2e-checkout · AssertionError: expected ready, got pending"
PRIVATE = "private-verifier-content"


def listen(listener: socket.socket, path: Path) -> None:
    listener.bind(str(path))
    path.chmod(0o600)
    listener.listen()
    listener.setblocking(False)


@dataclass(frozen=True)
class Peer:
    path: Path
    listener: socket.socket

    async def accept(self) -> socket.socket:
        loop = asyncio.get_running_loop()
        endpoint, _ = await asyncio.wait_for(loop.sock_accept(self.listener), 3)
        return endpoint

    async def answer(self, reply: Callable[[JsonObject], bytes]) -> JsonObject:
        with await self.accept() as endpoint:
            request = await receive(endpoint)
            await asyncio.get_running_loop().sock_sendall(endpoint, reply(request))
        return request


@pytest.fixture
def peer() -> Iterator[Peer]:
    with TemporaryDirectory(dir=Path("/", "tmp")) as directory:
        root = Path(directory).resolve() / "private"
        root.mkdir(mode=0o700)
        path = root / "checker.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listen(listener, path)
            yield Peer(path, listener)


def encode(record: JsonObject) -> bytes:
    return (
        json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    )


async def receive(endpoint: socket.socket) -> JsonObject:
    loop = asyncio.get_running_loop()
    line = bytearray()
    async with asyncio.timeout(3):
        while chunk := await loop.sock_recv(endpoint, 65536):
            line.extend(chunk)
            assert len(line) <= 512 * 1024
    request = parse_json_object(json.loads(line))
    assert line == encode(request)
    return request


def response(request: JsonObject) -> JsonObject:
    original, proposal = request["original"], request["proposal"]
    assert isinstance(original, str)
    assert proposal is None or isinstance(proposal, str)
    return {
        "version": 1,
        "nonce": request["nonce"],
        "check_sha256": DIGEST,
        "original_sha256": sha256(original.encode()).hexdigest(),
        "proposal_sha256": None
        if proposal is None
        else sha256(proposal.encode()).hexdigest(),
        "status": "reproduced" if proposal is None else "verified",
        "replacement": None if proposal is None else CHANGED,
        "report": REPORT,
    }


def valid_reply(request: JsonObject) -> bytes:
    return encode(response(request))


def assert_discarded(error: BaseException) -> None:
    assert error.__context__ is None
    assert error.__cause__ is None
    for frame, _ in walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__") in (
            RepairCheck.__module__,
            RepairTransport.__module__,
        ):
            assert {
                "request",
                "original",
                "proposal",
                "line",
                "reply",
                "report",
                "result",
            }.isdisjoint(frame.f_locals)


@pytest.mark.asyncio
async def test_verifier_receives_only_the_pinned_check_and_exact_text(
    peer: Peer,
) -> None:
    checker = RepairCheck(peer.path, DIGEST)

    async with asyncio.TaskGroup() as tasks:
        base = tasks.create_task(peer.answer(valid_reply))
        reproduced = await checker.check(original=ORIGINAL, proposal=None)
        candidate = tasks.create_task(peer.answer(valid_reply))
        verified = await checker.check(original=ORIGINAL, proposal=PROPOSAL)

    assert reproduced == CheckResult(None, REPORT)
    assert verified == CheckResult(CHANGED.encode(), REPORT)
    assert REPORT not in repr(verified)
    assert str(peer.path) not in repr(checker)
    assert base.result()["nonce"] != candidate.result()["nonce"]
    for request, proposal in (
        (base.result(), None),
        (candidate.result(), PROPOSAL.decode()),
    ):
        nonce = request["nonce"]
        assert isinstance(nonce, str)
        assert re.fullmatch("[0-9a-f]{32}", nonce)
        assert type(request["version"]) is int
        assert request == {
            "version": 1,
            "nonce": nonce,
            "check_sha256": DIGEST,
            "original": ORIGINAL.decode(),
            "proposal": proposal,
        }


@pytest.mark.asyncio
async def test_exact_byte_limits_allow_non_ascii_text_and_escaped_lines(
    peer: Peer,
) -> None:
    checker = RepairCheck(peer.path, DIGEST)
    original = b"\n" * 65536
    proposal = ('"' + "π" * 2047 + '"').encode()
    replacement = "é" * 32768
    report = "好" * 682 + "OK"

    def reply(request: JsonObject) -> bytes:
        return encode(
            response(request) | {"report": report, "replacement": replacement}
        )

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(peer.answer(reply))
        result = await checker.check(original=original, proposal=proposal)

    assert result == CheckResult(replacement.encode(), report)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proposal", "changes", "reason"),
    [
        (None, {"status": "not_reproduced"}, "not_reproduced"),
        (PROPOSAL, {"status": "rejected", "replacement": None}, "rejected"),
        (PROPOSAL, {"version": True}, "binding_mismatch"),
        (PROPOSAL, {"version": 1.0}, "binding_mismatch"),
        (PROPOSAL, {"nonce": "stale"}, "binding_mismatch"),
        (None, {"check_sha256": DIGEST.upper()}, "binding_mismatch"),
        (PROPOSAL, {"original_sha256": "0" * 64}, "binding_mismatch"),
        (None, {"proposal_sha256": "0" * 64}, "binding_mismatch"),
        (PROPOSAL, {"proposal_sha256": None}, "binding_mismatch"),
        (PROPOSAL, {"proposal_sha256": "0" * 64}, "binding_mismatch"),
        (None, {"status": "verified", "replacement": CHANGED}, "invalid_response"),
        (None, {"replacement": CHANGED}, "invalid_response"),
        (PROPOSAL, {"status": "reproduced", "replacement": None}, "invalid_response"),
        (PROPOSAL, {"status": "rejected"}, "invalid_response"),
        (PROPOSAL, {"status": "ok"}, "invalid_response"),
        (PROPOSAL, {"replacement": None}, "invalid_response"),
        (PROPOSAL, {"replacement": ORIGINAL.decode()}, "invalid_response"),
        (PROPOSAL, {"replacement": "é" * 32769}, "invalid_response"),
        (PROPOSAL, {"replacement": "\x00"}, "invalid_response"),
        (PROPOSAL, {"report": " "}, "invalid_response"),
        (None, {"report": "é" * 1025}, "invalid_response"),
        (None, {"report": "foo\x1b[31m"}, "invalid_response"),
        (None, {"report": "foo\u202ebar"}, "invalid_response"),
        (None, {"report": False}, "invalid_response"),
        (None, {"unexpected": PRIVATE}, "invalid_response"),
    ],
)
async def test_refusal_binds_each_result_and_keeps_failure_content_private(
    peer: Peer, proposal: bytes | None, changes: JsonObject, reason: str
) -> None:
    checker = RepairCheck(peer.path, DIGEST)

    def reply(request: JsonObject) -> bytes:
        return encode(response(request) | {"report": PRIVATE} | changes)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(peer.answer(reply))
        with pytest.raises(RepairCheckRefused) as refused:
            await checker.check(original=ORIGINAL, proposal=proposal)

    assert refused.value.reason == reason
    assert refused.value.args == (reason,)
    assert_discarded(refused.value)
    assert PRIVATE not in repr(refused.value)


CORRUPT: tuple[Callable[[bytes], bytes], ...] = (
    lambda line: b"",
    lambda line: line[:-1],
    lambda line: line[:-1] + b"\r\n",
    lambda line: line + b"\n",
    lambda line: line + b"tail",
    lambda line: line + line,
    lambda line: b'{"version":1,' + line[1:],
    lambda line: line.replace(b'"version":1,', b""),
    lambda line: line.replace(b'"version":1', b'"version":NaN'),
    lambda line: line.replace(b"e2e", b"\xff"),
    lambda line: line.replace(b"e2e", b"\\ud800"),
    lambda line: line[:-2].ljust(512 * 1024 - 1) + b"}\n",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", CORRUPT)
async def test_only_one_bounded_strict_utf8_json_line_is_accepted(
    peer: Peer, corrupt: Callable[[bytes], bytes]
) -> None:
    checker = RepairCheck(peer.path, DIGEST)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(peer.answer(lambda request: corrupt(valid_reply(request))))
        with pytest.raises(RepairCheckRefused) as refused:
            await checker.check(original=ORIGINAL, proposal=None)

    assert refused.value.reason == "invalid_response"
    assert refused.value.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "proposal"),
    [
        (b"x" * 65537, None),
        (ORIGINAL, b"x" * 4097),
        (b"\xff", None),
        (ORIGINAL, b"\xff"),
        (b"\x00", None),
        (ORIGINAL, b"\x00"),
    ],
    ids=[
        "large-base",
        "large-proposal",
        "base-utf8",
        "proposal-utf8",
        "base-nul",
        "proposal-nul",
    ],
)
async def test_invalid_input_never_reaches_the_socket(
    peer: Peer, original: bytes, proposal: bytes | None
) -> None:
    checker = RepairCheck(peer.path, DIGEST)

    with pytest.raises(RepairCheckRefused) as refused:
        await checker.check(original=original, proposal=proposal)

    assert refused.value.reason == "invalid_input"
    assert refused.value.__context__ is None
    with pytest.raises(BlockingIOError):
        peer.listener.accept()


@pytest.mark.parametrize(
    "digest", [DIGEST.upper(), DIGEST[:-1], "sha256:" + DIGEST, "z" * 64]
)
def test_invalid_check_digest_refused_at_setup(peer: Peer, digest: str) -> None:
    path = peer.path

    with pytest.raises(RepairCheckRefused) as refused:
        RepairCheck(path, digest)

    assert refused.value.reason == "invalid_input"


def test_refuse_symlinks_and_non_private_or_non_socket_paths(peer: Peer) -> None:
    path = peer.path
    alias = path.parent / "alias"
    alias.symlink_to(path)
    directory = path.parent.with_name("indirect")
    directory.symlink_to(path.parent)
    file = path.parent / "file"
    file.touch(mode=0o600)
    invalid = (
        alias,
        directory / path.name,
        file,
        Path(path.name),
        path.parent / ".." / path.parent.name / path.name,
    )

    for candidate in invalid:
        with pytest.raises(RepairCheckRefused) as refused:
            RepairCheck(candidate, DIGEST)
        assert refused.value.reason == "untrusted_socket"
        assert refused.value.__context__ is None
    path.chmod(0o660)
    with pytest.raises(RepairCheckRefused) as shared:
        RepairCheck(path, DIGEST)
    path.chmod(0o600)
    path.parent.chmod(0o750)
    with pytest.raises(RepairCheckRefused) as exposed:
        RepairCheck(path, DIGEST)

    assert shared.value.reason == exposed.value.reason == "untrusted_socket"


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", ["directory", "socket", "mode", "symlink"])
async def test_identity_changes_prevent_sending_any_bytes(
    peer: Peer, replace: str
) -> None:
    path = peer.path
    checker = RepairCheck(path, DIGEST)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as substitute:
        if replace == "directory":
            moved = path.parent.rename(path.parent.with_name("moved"))
            path.parent.mkdir(mode=0o700)
            (moved / path.name).rename(path)
        elif replace == "socket":
            path.unlink()
            listen(substitute, path)
        elif replace == "symlink":
            moved = path.rename(path.with_name("moved"))
            path.symlink_to(moved)
        else:
            path.chmod(0o666)

        with pytest.raises(RepairCheckRefused) as refused:
            await checker.check(original=ORIGINAL, proposal=PROPOSAL)

        assert refused.value.reason == "untrusted_socket"
        with pytest.raises(BlockingIOError):
            peer.listener.accept()
        if replace == "socket":
            with pytest.raises(BlockingIOError):
                substitute.accept()


@pytest.mark.asyncio
async def test_unlinked_socket_after_request_invalidates_even_a_bound_reply(
    peer: Peer,
) -> None:
    checker = RepairCheck(peer.path, DIGEST)

    def unlink(request: JsonObject) -> bytes:
        peer.path.unlink()
        return valid_reply(request)

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(peer.answer(unlink))
        with pytest.raises(RepairCheckRefused) as refused:
            await checker.check(original=ORIGINAL, proposal=PROPOSAL)

    assert refused.value.reason == "untrusted_socket"


@pytest.mark.asyncio
async def test_unavailable_verifier_does_not_leak_socket_path(peer: Peer) -> None:
    checker = RepairCheck(peer.path, DIGEST)
    peer.listener.close()

    with pytest.raises(RepairCheckRefused) as refused:
        await checker.check(original=ORIGINAL, proposal=None)

    assert refused.value.reason == "unavailable"
    assert refused.value.__context__ is None
    assert str(peer.path) not in repr(refused.value)


class ShortCheck(RepairCheck):
    _timeout_seconds = 0.5


@pytest.mark.asyncio
async def test_complete_line_without_eof_times_out_and_closes(peer: Peer) -> None:
    checker = ShortCheck(peer.path, DIGEST)
    loop = asyncio.get_running_loop()

    async def check() -> RepairCheckRefused:
        with pytest.raises(RepairCheckRefused) as refused:
            await checker.check(original=ORIGINAL, proposal=None)
        return refused.value

    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(check())
        with await peer.accept() as endpoint:
            request = await receive(endpoint)
            await loop.sock_sendall(endpoint, valid_reply(request))
            result = await pending
            with pytest.raises(ConnectionError):
                await loop.sock_sendall(endpoint, b"x")

    assert result.reason == "timeout"
    assert_discarded(result)


@pytest.mark.asyncio
async def test_cancellation_discards_connection_and_replay(peer: Peer) -> None:
    checker = RepairCheck(peer.path, DIGEST)

    async with asyncio.TaskGroup() as tasks:
        pending = tasks.create_task(checker.check(original=ORIGINAL, proposal=PROPOSAL))
        with await peer.accept() as endpoint:
            first = await receive(endpoint)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await pending
            with pytest.raises(ConnectionError):
                await asyncio.get_running_loop().sock_sendall(endpoint, b"x")
        next_request = tasks.create_task(peer.answer(lambda _: valid_reply(first)))
        with pytest.raises(RepairCheckRefused) as refused:
            await checker.check(original=ORIGINAL, proposal=PROPOSAL)

    assert pending.cancelled()
    assert_discarded(cancelled.value)
    assert first["nonce"] != next_request.result()["nonce"]
    assert refused.value.reason == "binding_mismatch"

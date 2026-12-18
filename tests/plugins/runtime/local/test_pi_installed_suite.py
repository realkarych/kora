import asyncio
import json
import os
import signal
import socket
import sys
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import AsyncExitStack, asynccontextmanager, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

import pytest
from pydantic import ValidationError
from pydantic_core import to_json

from kora.cli.conformance import CommandResult
from kora.conformance.capture import Capture
from kora.conformance.common import check, context_for, fail
from kora.conformance.common import kora_capture as kora_capture
from kora.conformance.harness import (
    CONFORMANCE_PROMPT,
    ConformancePolicy,
    ConformanceSink,
    Trace,
)
from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.json import JsonObject
from kora.plugins.harness.pi.bridge_protocol import BridgeChannel, BridgeRefused
from kora.plugins.harness.pi.file_call import FileOperation, FileRequest, PiFileCalls
from kora.plugins.harness.pi.installation import PiInstallation
from kora.plugins.harness.pi.staged import PiSuiteInput, PiSuiteOutcome, PiSuiteSummary
from kora.plugins.harness.pi.usage import PiUsage
from kora.plugins.policy.allow_deny import AllowDenyPolicy
from kora.plugins.runtime.local.bound_checkout import BoundCheckout
from kora.plugins.runtime.local.conformance_control import ConformanceControl
from kora.plugins.runtime.local.installation import RunnerRefused
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_FILE,
    PI_READ_KEY,
    PI_READ_MODEL,
    PI_READ_TEXT,
    PI_SUITE_ATTEMPTS,
    PI_SUITE_READS,
    PiReadInputs,
    PiReadObserved,
)
from kora.plugins.runtime.local.pi_session import PiSession, PiSessionGrant
from kora.plugins.runtime.local.pi_suite_exchange import (
    PAYLOAD_BYTES,
    STAGED_JSON,
    Frame,
    PiSuiteExchange,
    PiSuiteWire,
    StagedFile,
    StagedSwitch,
    accept_pi_fixture,
    encoded_input,
    encoded_outcome,
    payload_digest,
    run_pi_exchange,
)
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.protocols.common import BoundaryModel
from kora.protocols.lifetime import (
    CleanupOutcome,
    OriginalOutcome,
    ProcessRegistration,
    new_operation_id,
)
from kora.protocols.policy import (
    PolicyClient,
    PolicyDecision,
    PolicyFileTool,
    PolicyLayers,
    ToolCallRequest,
)
from kora.protocols.time import SystemClock
from kora.runner.channels import (
    TYPED_HEADER,
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
)
from kora.runner.filesystem import DirectoryAnchor, FileIdentity
from kora.runner.identity import NativeIdentityReader
from kora.runner.process_stdio import StdioStreams
from kora.runner.usage import UsageLedger
from tests.plugins.harness.claude.scripted_model import end_stream, tool_stream
from tests.plugins.policy.policy_support import layers, workspace
from tests.plugins.runtime.local.pi_native_support import (
    FIXTURE_KEY,
    MODEL,
    ModelPeer,
    leading_block,
    model_peer,
    receive_staged_pi_report,
    terminal_text_stream,
    usage_stream,
)
from tests.plugins.runtime.local.pi_native_support import (
    installation as installation,
)
from tests.plugins.runtime.local.pi_native_support import (
    stage_path as stage_path,
)
from tests.plugins.runtime.local.test_pi_installed_read import verify_pi_read_started
from tests.plugins.runtime.local.test_scoped_shell import assert_gone
from tests.support.configured_conformance import installed_conformance_state
from tests.support.provider_tooling import (
    InstalledTooling,
    build_fixture_wheel,
    copy_core_wheel,
    install_tooling,
    prepare_wheelhouse,
)

APPEND: str = "Retain this isolated configuration witness in the system instructions."


class SuiteReport(BoundaryModel):
    settled: tuple[tuple[str, int, int, int | None], ...]
    records: int
    observed_control: int


@pytest.fixture(scope="module")
def installed_pi_suite(core_wheel: Path) -> Generator[InstalledTooling]:
    with TemporaryDirectory(prefix="kora-pi-wheel-", dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        wheelhouse = root / "dependencies"
        wheelhouse.mkdir()
        prepare_wheelhouse(wheelhouse, conformance=True)
        copy_core_wheel(core_wheel, wheelhouse)
        fixture = build_fixture_wheel(root, {})
        yield install_tooling(root, wheelhouse, fixture, conformance=True)


def pi_script() -> tuple[bytes, ...]:
    read: dict[str, object] = {"path": PI_READ_FILE}
    write: dict[str, object] = {
        "path": "should-not-exist.txt",
        "content": "denied text",
    }
    failure = b"event: unexpected\ndata: {}\n\n"
    valid = end_stream(PI_READ_MODEL)
    first_usage = valid.split(b"\n\n", 1)[0] + b"\n\n"
    return (
        failure,
        failure,
        first_usage,
        tool_stream(PI_READ_MODEL, "read", read, 0, "events").replace(
            b"msg_scripted_tool_events0", b"original_events_turn"
        ),
        tool_stream(PI_READ_MODEL, "write", write, 1, "events"),
        valid,
        tool_stream(PI_READ_MODEL, "read", read, 0, "policy"),
        tool_stream(PI_READ_MODEL, "write", write, 1, "policy"),
        valid,
        tool_stream(PI_READ_MODEL, "read", read, 0, "limit"),
        valid,
        usage_stream(valid, b"{}", b"{}"),
        terminal_text_stream('{"answer":true}'),
        terminal_text_stream("null"),
        leading_block(
            tool_stream(PI_READ_MODEL, "read", read, 0, "earlier"),
            {"type": "text", "text": '{"earlier":true}'},
        ),
        leading_block(terminal_text_stream(""), {"type": "text", "text": ""}),
        terminal_text_stream('{"answer":'),
    )


def check_requests(peer: ModelPeer) -> None:
    check(len(peer.requests) == len(peer.responses) == 17, "Unexpected request count")
    check(peer.connections == len(peer.responses), "Unexpected connection count")
    check(all(request.authorized for request in peer.requests), "Unauthorised request")
    check(
        APPEND in json.dumps(peer.requests[2].document["system"]),
        "Missing configuration append",
    )
    check(
        peer.requests[2].document["messages"]
        == [
            {"role": "user", "content": [{"type": "text", "text": CONFORMANCE_PROMPT}]}
        ],
        "Unexpected configuration prompt",
    )
    check(not peer.requests[2].document.get("tools"), "Unexpected configuration tool")
    check(
        all(
            APPEND not in json.dumps(request.document["system"])
            for index, request in enumerate(peer.requests)
            if index != 2
        ),
        "Configuration append occurred outside its slot",
    )
    for index, used in (
        (4, "events0"),
        (5, "events1"),
        (7, "policy0"),
        (8, "policy1"),
        (15, "earlier0"),
    ):
        messages = peer.requests[index].document["messages"]
        if not isinstance(messages, list) or not messages:
            fail("Missing continuation messages")
        last = messages[-1]
        if not isinstance(last, dict):
            fail("Invalid continuation message")
        contents = last["content"]
        if not isinstance(contents, list) or not contents:
            fail("Missing continuation content")
        tool_result = contents[0]
        if not isinstance(tool_result, dict):
            fail("Invalid continuation result")
        check(
            tool_result["tool_use_id"] == f"toolu_scripted_{used}",
            "Mismatched tool call",
        )
        if index in (5, 8):
            check(tool_result["is_error"] is True, "Missing denial")
        else:
            check(tool_result["content"] == PI_READ_TEXT, "Mismatched Read result")
            check(
                tool_result.get("is_error") in (False, None), "Read reported an error"
            )
    check(not peer.requests[10].document.get("tools"), "Unexpected usage tool")


@pytest.mark.asyncio
async def test_installed_pi_harness_suite(
    installed_pi_suite: InstalledTooling, stage_path: Path, tmp_path: Path
) -> None:
    with TemporaryDirectory(prefix="kora-pi-suite-", dir="/tmp") as directory:
        proof = await run_installed_suite(
            installed_pi_suite, stage_path, Path(directory).resolve()
        )
        assert proof is not None
        (tmp_path / "settlement.json").write_bytes(to_json(proof))


@pytest.mark.asyncio
async def test_installed_pi_harness_suite_stops_in_read(
    installed_pi_suite: InstalledTooling, stage_path: Path
) -> None:
    with TemporaryDirectory(prefix="kora-pi-stop-", dir="/tmp") as directory:
        assert (
            await run_installed_suite(
                installed_pi_suite,
                stage_path,
                Path(directory).resolve(),
                stop_before_commit=True,
            )
            is None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True], ids=["oversize", "unconfirmed"])
async def test_installed_pi_harness_suite_refuses_the_successor(
    installed_pi_suite: InstalledTooling, stage_path: Path, disconnect: bool
) -> None:
    with TemporaryDirectory(prefix="kora-pi-refusal-", dir="/tmp") as directory:
        proof = await run_installed_suite(
            installed_pi_suite,
            stage_path,
            Path(directory).resolve(),
            overflow=not disconnect,
            disconnect=disconnect,
        )
        assert proof is not None
        [(attempt, supervisor, sdk, read)] = proof.settled
        assert attempt == PI_SUITE_ATTEMPTS[0]
        assert read is None
        for original in (supervisor, sdk):
            assert NativeIdentityReader().read(original).process is None


async def run_installed_suite(
    installed: InstalledTooling,
    stage: Path,
    root: Path,
    *,
    stop_before_commit: bool = False,
    overflow: bool = False,
    disconnect: bool = False,
) -> SuiteReport | None:
    home = root / "home"
    home.mkdir(mode=0o700)
    feedback = root / "feedback"
    config = root / "config.json"
    config.write_text(
        json.dumps(
            {
                "installation": {
                    "platform": "darwin-arm64"
                    if sys.platform == "darwin"
                    else "linux-x64",
                    "root": str(stage),
                    "manifest_sha256": (stage.parent / "ordinary-manifest.sha256")
                    .read_text()
                    .strip(),
                },
                "credentials": {"ANTHROPIC_API_KEY": "secret://file/ANTHROPIC_TEST"},
            }
        )
    )
    data = root / "data.json"
    data.write_text(
        json.dumps(
            {
                "feedback": str(feedback),
                "overflow": overflow,
                "disconnect": disconnect,
                "append": APPEND,
            }
        )
    )
    responses = (
        (terminal_text_stream("a" * 60_000 + "🦉"),) if overflow else pi_script()
    )
    peer = ModelPeer(responses=responses, key=PI_READ_KEY)
    reader = NativeIdentityReader()
    anchor = DirectoryAnchor.open_path(stage)
    try:
        identity = anchor.identity
    finally:
        anchor.close()
    manifest = (stage.parent / "ordinary-manifest.sha256").read_text().strip()
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reports,
    ):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        _, port = cast(tuple[str, int], listener.getsockname())
        server = await asyncio.start_server(
            peer.accept, sock=listener.dup(), limit=16384
        )
        reports.bind(str(feedback))
        reports.listen()
        reports.setblocking(False)
        socket_stat = feedback.lstat()
        outside = reader.read(os.getpid()).process
        assert outside is not None
        metadata = os.fstat(listener.fileno())
        inputs = PiReadInputs(
            installation=str(stage),
            identity=identity,
            manifest=manifest,
            port=port,
            feedback=str(feedback),
            feedback_identity=FileIdentity(
                name=feedback.name,
                device=socket_stat.st_dev,
                inode=socket_stat.st_ino,
                owner_uid=socket_stat.st_uid,
            ),
            feedback_owner=outside.identity,
        )
        receipt = json.dumps(
            {
                "inputs": inputs.model_dump(mode="json"),
                "listener": [metadata.st_dev, metadata.st_ino, metadata.st_uid],
                "descriptor": listener.fileno(),
            }
        )
        async with server:
            process = await asyncio.create_subprocess_exec(
                str(installed.python),
                "-I",
                "-m",
                "kora_tooling_fixture.pi_suite_parent",
                receipt,
                str(config),
                str(data),
                cwd=installed.outside,
                env=installed.environment({"HOME": str(home)}),
                pass_fds=(listener.fileno(),),
                start_new_session=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            finished = asyncio.create_task(process.communicate())

            async def witness_exit() -> tuple[bytes, bytes]:
                await asyncio.shield(finished)
                return b"", b""

            witness_finished = asyncio.create_task(witness_exit())
            live: list[tuple[int, int, int]] = []
            try:
                async with asyncio.timeout(180):
                    clock = SystemClock()
                    if overflow or disconnect:
                        endpoint, payload = await receive_staged_pi_report(
                            reports, witness_finished
                        )
                        with endpoint:
                            proof = SuiteReport.model_validate_json(payload)
                        stdout, _ = await asyncio.shield(finished)
                        refused = CommandResult.model_validate_json(stdout)
                        check(
                            refused.outcome is OriginalOutcome.FAILED,
                            "Missing failed outcome",
                        )
                        assert refused.cleanup is not None
                        assert refused.cleanup.state is CleanupOutcome.UNKNOWN
                        assert refused.invocation_id is not None
                        assert process.returncode == 1
                        assert (
                            installed_conformance_state(home) / refused.invocation_id
                        ).is_dir()
                        check(len(peer.requests) == 1, "Unexpected successor request")
                        assert not tuple((root / "sockets").iterdir())
                        return proof
                    for attempt in PI_SUITE_ATTEMPTS:
                        if attempt not in PI_SUITE_READS:
                            continue
                        endpoint, payload = await receive_staged_pi_report(
                            reports, witness_finished
                        )
                        with endpoint:
                            observed = PiReadObserved.model_validate_json(payload)
                            runner = reader.read(observed.sdk.process.pid).process
                            assert runner is not None
                            assert runner.parent_pid is not None
                            verify_pi_read_started(observed, runner.parent_pid, reader)
                            if stop_before_commit:
                                supervisor = reader.read(runner.parent_pid).process
                                assert supervisor is not None
                                process.send_signal(signal.SIGINT)
                                stdout, _ = await asyncio.shield(finished)
                                stopped = CommandResult.model_validate_json(stdout)
                                check(
                                    stopped.outcome is OriginalOutcome.CANCELLED,
                                    "Missing cancelled outcome",
                                )
                                assert stopped.cleanup is not None
                                assert stopped.cleanup.state is CleanupOutcome.CLOSED
                                assert stopped.invocation_id is not None
                                assert not (
                                    installed_conformance_state(home)
                                    / stopped.invocation_id
                                ).exists()
                                assert not tuple((root / "sockets").iterdir())
                                check(
                                    len(peer.requests) == 4,
                                    "Unexpected request after stop",
                                )
                                assert_gone(supervisor.identity)
                                assert_gone(observed.sdk.process)
                                assert_gone(observed.read.process)
                                return None
                            live.append(
                                (
                                    runner.parent_pid,
                                    observed.sdk.process.pid,
                                    observed.read.process.pid,
                                )
                            )
                            await BoundedChannel(endpoint, clock).write_frame(
                                b"commit:"
                                + observed.read.acquisition_operation_id.encode(),
                                clock.monotonic_ns() + 5_000_000_000,
                            )
                    endpoint, payload = await receive_staged_pi_report(
                        reports, witness_finished
                    )
                    with endpoint:
                        proof = SuiteReport.model_validate_json(payload)
                    stdout, _ = await asyncio.shield(finished)
                report = CommandResult.model_validate_json(stdout)
                check(
                    report.outcome is OriginalOutcome.COMPLETE,
                    "Missing complete outcome",
                )
                assert process.returncode == 0
                assert report.completed == report.expected == 10
                assert report.cleanup is not None
                assert report.cleanup.state is CleanupOutcome.CLOSED
                assert report.invocation_id is not None
                assert not (
                    installed_conformance_state(home) / report.invocation_id
                ).exists()
                assert not tuple((root / "sockets").iterdir())
                assert proof.records == 42
                assert 0 < proof.observed_control <= 1_048_576
                assert [slot[0] for slot in proof.settled] == list(PI_SUITE_ATTEMPTS)
                assert [
                    slot[1:] for slot in proof.settled if slot[3] is not None
                ] == live
                check_requests(peer)
                return proof
            except (pytest.fail.Exception, TimeoutError) as error:
                error.add_note(
                    f"Model requests={len(peer.requests)}, Read receipts={len(live)}"
                )
                raise
            finally:
                if process.returncode is None:
                    process.terminate()
                await asyncio.wait_for(asyncio.shield(witness_finished), 16)
                await asyncio.gather(*peer.tasks)


@pytest.mark.asyncio
async def test_pi_suite_exchange_rejects_foreign_peer() -> None:
    original = NativeIdentityReader().read(os.getpid()).process
    assert original is not None
    with (
        TemporaryDirectory(prefix="kora-pi-peer-", dir="/tmp") as directory,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        path = Path(directory) / "endpoint"
        listener.bind(str(path))
        listener.listen()
        listener.setblocking(False)
        peer = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            "import socket, sys\n"
            "with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:\n"
            "    peer.connect(sys.argv[1])\n"
            "    sys.stdin.buffer.read(1)",
            str(path),
            stdin=asyncio.subprocess.PIPE,
        )
        try:
            clock = SystemClock()
            with pytest.raises(RunnerRefused, match="^fenced$"):
                await accept_pi_fixture(
                    listener,
                    original.identity,
                    clock,
                    clock.monotonic_ns() + 5_000_000_000,
                    asyncio.Event(),
                )
        finally:
            await peer.communicate(b"x")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_input", [True, False], ids=["changed-binding", "early-eof"]
)
async def test_pi_suite_needs_the_original_input(bad_input: bool) -> None:
    clock = SystemClock()
    deadline = clock.monotonic_ns() + 5_000_000_000
    left, right = socket.socketpair()
    with left, right:
        server = PiSuiteWire(left, clock, deadline, lambda: True)
        client = PiSuiteWire(right, clock, deadline, lambda: True)
        exchange = PiSuiteExchange(server, payload_digest(b'{"prompt":"chosen"}'))
        reader = asyncio.create_task(exchange.watch())
        input_task = asyncio.create_task(exchange.inputs())
        try:
            _, challenge = await client.read(Frame.CREDENTIAL_READY)
            if bad_input:
                prompt = PiSuiteInput(
                    prompt="replacement", append=None, max_events=None
                )
                await client.send(Frame.INPUT, challenge + encoded_input(prompt))
                with pytest.raises(RunnerRefused, match="^fenced$"):
                    await input_task
            else:
                client.channel.close()
                await asyncio.wait_for(exchange.lost.wait(), 5)
                assert not input_task.done()
        finally:
            if not input_task.done():
                await cancel_task(input_task)
            await cancel_task(reader)


@pytest.mark.asyncio
async def test_pi_suite_will_not_dispatch_after_a_matched_input_then_eof() -> None:
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    inputs = PiSuiteInput(prompt="bound", append=None, max_events=None)
    left, right = socket.socketpair()
    with left, right:
        client = PiSuiteWire(right, clock, cutoff, lambda: True)
        exchange = PiSuiteExchange(
            PiSuiteWire(left, clock, cutoff, lambda: True),
            payload_digest(encoded_input(inputs)),
        )
        watch = asyncio.create_task(exchange.watch())
        reading = asyncio.create_task(exchange.inputs())
        try:
            _, challenge = await client.read(Frame.CREDENTIAL_READY)
            await client.send(Frame.INPUT, challenge + encoded_input(inputs))
            right.shutdown(socket.SHUT_WR)
            assert await reading == inputs
            assert not exchange.can_dispatch()
        finally:
            await cancel_task(reading)
            await cancel_task(watch)


@pytest.mark.asyncio
async def test_pi_suite_needs_the_matching_continuation() -> None:
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    left, right = socket.socketpair()
    with left, right:
        client = PiSuiteWire(right, clock, cutoff, lambda: True)
        exchange = PiSuiteExchange(PiSuiteWire(left, clock, cutoff, lambda: True), "")
        watch = asyncio.create_task(exchange.watch())
        result = asyncio.create_task(exchange.result(denied=False))
        try:
            _, encoded_reply = await client.read(Frame.RESULT)
            reply = StagedSwitch.model_validate_json(encoded_reply)
            challenge = new_operation_id()
            assert challenge != reply.challenge
            await client.send(
                Frame.CONTINUE, to_json(StagedSwitch(challenge=challenge, proceed=True))
            )
            with pytest.raises(RunnerRefused, match="^fenced$"):
                await result
        finally:
            if not result.done():
                await cancel_task(result)
            await cancel_task(watch)


@pytest.mark.asyncio
async def test_pi_suite_does_not_deliver_input_after_peer_eof() -> None:
    clock = SystemClock()
    deadline = clock.monotonic_ns() + 5_000_000_000
    left, right = socket.socketpair()
    with left, right:
        wire = PiSuiteWire(left, clock, deadline, lambda: True)
        right.shutdown(socket.SHUT_WR)
        with pytest.raises(ChannelError) as closed:
            await wire.send(Frame.INPUT, b"held until before revocation")
        assert closed.value.reason is ChannelFailure.CLOSED
        assert right.recv(32) == b""


@pytest.mark.asyncio
async def test_pi_suite_parent_stop_releases_the_connected_silent_fixture() -> None:
    clock = SystemClock()
    deadline = clock.monotonic_ns() + 30_000_000_000
    supervisor_control, parent = socket.socketpair()
    server, fixture = socket.socketpair()
    with supervisor_control, parent, server, fixture:
        control = ConformanceControl(supervisor_control, clock)
        wire = PiSuiteWire(
            server, clock, deadline, lambda: not control.stopped.is_set()
        )
        try:
            async with wire.stop_with(control.stopped):
                waiting = asyncio.create_task(wire.read(Frame.DIGEST))
                parent.shutdown(socket.SHUT_WR)
                async with asyncio.timeout(5):
                    with pytest.raises(ChannelError) as stopped:
                        await waiting
                    assert stopped.value.reason is ChannelFailure.CLOSED
                    assert control.clean_stop
                    assert wire.channel.closed
                    assert fixture.fileno() >= 0
        finally:
            await control.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_sent", [False, True], ids=["receipt", "eof"])
async def test_pi_suite_parent_stop_releases_the_silent_recipient(
    receipt_sent: bool,
) -> None:
    clock = SystemClock()
    deadline = clock.monotonic_ns() + 30_000_000_000
    supervisor_control, parent = socket.socketpair()
    server, fixture = socket.socketpair()
    with supervisor_control, parent, server, fixture:
        control = ConformanceControl(supervisor_control, clock)
        delivered = False
        verified_receipt = asyncio.Event()

        def current() -> bool:
            if delivered:
                verified_receipt.set()
            return not control.stopped.is_set()

        exchange = PiSuiteExchange(PiSuiteWire(server, clock, deadline, current), "")
        receiver = PiSuiteWire(fixture, clock, deadline, lambda: True)
        payload = encoded_outcome(
            PiSuiteOutcome(
                status="failed",
                terminal=None,
                usage=(),
                coverage=UsageLedger().coverage(False),
            )
        )
        try:
            async with AsyncExitStack() as resources:
                await resources.enter_async_context(
                    exchange.wire.stop_with(control.stopped)
                )
                watching = asyncio.create_task(exchange.watch())
                resources.push_async_callback(cancel_task, watching)
                sending = asyncio.create_task(
                    exchange.ask(Frame.OUTCOME, payload, Frame.DIGEST)
                )
                try:
                    _, response = await receiver.read(Frame.OUTCOME)
                    check(response == payload, "Unexpected terminal frame")
                    await receiver.channel.wait_readable()
                    assert fixture.recv(1) == b""
                    if receipt_sent:
                        delivered = True
                        await receiver.channel.write_typed_frame(
                            Frame.DIGEST, payload_digest(response).encode(), deadline
                        )
                        await asyncio.wait_for(verified_receipt.wait(), 5)
                    parent.shutdown(socket.SHUT_WR)
                    async with asyncio.timeout(5):
                        with pytest.raises(ChannelError) as stopped:
                            await asyncio.shield(sending)
                        assert stopped.value.reason is ChannelFailure.CLOSED
                        assert control.clean_stop
                        assert exchange.wire.channel.closed
                        assert fixture.fileno() >= 0
                finally:
                    if not sending.done():
                        await cancel_task(sending)
        finally:
            await control.close()


class ContinuedWrite:
    returned: bool = False

    async def decide(self, call: FileRequest, path: str) -> bool:
        assert call.name == "write"
        assert path == "absent.txt"
        return True

    async def result(self, *, denied: bool) -> None:
        assert denied
        self.returned = True


@pytest.mark.asyncio
async def test_pi_suite_cannot_dispatch_write_after_continue(
    tmp_path: Path, kora_capture: Capture
) -> None:
    def stage(tool: PolicyFileTool, path: str, arguments: JsonObject) -> FileOperation:
        raise AssertionError("a staged Write reached the file owner")

    observer = ContinuedWrite()
    context = context_for(kora_capture)
    files = PiFileCalls(
        AllowDenyPolicy(),
        context,
        layers(),
        (),
        workspace(tmp_path),
        "conformance.pi",
        stage,
        observer,
    )
    call = FileRequest(
        "write-original", "write", {"path": "absent.txt", "content": "text"}
    )
    result = await files.run(
        call,
        context.clock.monotonic_ns() + 1_000_000_000,
        lambda: True,
        lambda stop: stop,
    )
    assert result["isError"] is True
    assert observer.returned
    assert not tuple(tmp_path.iterdir())


async def receive_private_frame(kind: Frame, payload: bytes) -> tuple[Frame, bytes]:
    clock = SystemClock()
    left, right = socket.socketpair()
    with left, right:
        wire = PiSuiteWire(
            left, clock, clock.monotonic_ns() + 5_000_000_000, lambda: True
        )
        right.sendall(TYPED_HEADER.pack(len(payload), kind) + payload)
        return await wire.read(kind)


def reported_pi_usage() -> tuple[tuple[UsageRow, ...], UsageCoverage]:
    usage = PiUsage(new_operation_id(), PI_READ_MODEL)
    header: JsonObject = {
        "kind": "usage",
        "response": 1,
        "model": PI_READ_MODEL,
        "gap": False,
        "observed_at": "2026-12-06T12:00:00.000Z",
    }
    assert usage.accept({**header, "stage": "start", "input_tokens": 10})
    assert usage.accept(
        {
            **header,
            "stage": "delta",
            "input_tokens": 10,
            "cached_input_tokens": 2,
            "cache_creation_tokens": 3,
            "output_tokens": 5,
            "reasoning_tokens": 1,
            "cache_5m": 1,
            "cache_1h": 2,
        }
    )
    assert usage.accept({**header, "stage": "end"})
    rows, coverage = usage.snapshot(True)
    [row] = rows
    assert len(row.known_token_fields) == 5
    assert row.cache_creation_by_ttl == {"5m": 1, "1h": 2}
    assert not row.source
    return rows, coverage


@pytest.mark.asyncio
async def test_pi_suite_input_fits_the_encoded_limit_with_challenge() -> None:
    prefix = '"\\\x00\b\f\n\r\té漢🦉'
    challenge = new_operation_id().encode()
    short = PiSuiteInput(prompt="original", append=prefix, max_events=None)
    padding = PAYLOAD_BYTES - len(challenge) - len(encoded_input(short))
    exact = PiSuiteInput(
        prompt="original", append=prefix + "a" * padding, max_events=None
    )
    packet = challenge + encoded_input(exact)
    assert len(packet) + TYPED_HEADER.size == 4096
    assert await receive_private_frame(Frame.INPUT, packet) == (Frame.INPUT, packet)
    too_long = PiSuiteInput(
        prompt="original", append=prefix + "a" * (padding + 1), max_events=None
    )
    with pytest.raises(ChannelError) as oversized:
        encoded_input(too_long)
    assert oversized.value.reason is ChannelFailure.CAPACITY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_usage", "reported"),
    [(False, None), (True, None), (True, "1.25")],
    ids=["empty-usage", "no-charge", "charge"],
)
async def test_pi_suite_outcome_fits_the_encoded_limit_with_unicode(
    tmp_path: Path, has_usage: bool, reported: str | None
) -> None:
    rows, coverage = (
        reported_pi_usage()
        if has_usage
        else PiUsage(new_operation_id(), PI_READ_MODEL).snapshot(False)
    )
    usage = tuple(
        UsageRow.model_validate(
            row.model_dump(mode="json") | {"reported_usd": reported}
        )
        for row in rows
    )
    prefix = '"\\\x01\b\f\n\r\té漢🦉'
    short = PiSuiteOutcome(
        status="completed", terminal=prefix, usage=usage, coverage=coverage
    )
    padding = PAYLOAD_BYTES - len(encoded_outcome(short))
    exact = PiSuiteOutcome(
        status="completed",
        terminal=prefix + "a" * padding,
        usage=usage,
        coverage=coverage,
    )
    payload = encoded_outcome(exact)
    assert len(payload) + TYPED_HEADER.size == 4096
    trace = Trace()
    policy = ConformancePolicy("Write", trace)
    async with connected_pi_exchange(
        tmp_path, policy, ConformanceSink(None, trace)
    ) as (original, driving):
        await original.send(Frame.OUTCOME, payload)
        original.endpoint.shutdown(socket.SHUT_WR)
        _, receipt = await original.read(Frame.DIGEST)
        check(
            receipt == payload_digest(payload).encode(),
            "Staged outcome receipt changed",
        )
        summary = await driving
    check(
        summary.outcome == PiSuiteOutcome.model_validate_json(payload) == exact,
        "Staged outcome changed",
    )
    too_long = PiSuiteOutcome(
        status="completed",
        terminal=prefix + "a" * (padding + 1),
        usage=usage,
        coverage=coverage,
    )
    with pytest.raises(ChannelError) as oversized:
        encoded_outcome(too_long)
    assert oversized.value.reason is ChannelFailure.CAPACITY


async def evaluate_private_frame(root: Path, kind: Frame, payload: bytes) -> None:
    trace = Trace()
    policy = ConformancePolicy("Write", trace)
    async with connected_pi_exchange(root, policy, ConformanceSink(None, trace)) as (
        original,
        driving,
    ):
        await original.send(kind, payload)
        await driving


@pytest.mark.asyncio
async def test_pi_suite_rejects_multiple_usage_entries_before_row_validation(
    tmp_path: Path,
) -> None:
    with pytest.raises(ChannelError) as refused:
        await evaluate_private_frame(
            tmp_path, Frame.OUTCOME, to_json({"usage": [None, None]})
        )
    assert refused.value.reason is ChannelFailure.CAPACITY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("packet", "location", "reason"),
    [
        (b'{"usage":"invalid"}', ("usage",), "tuple_type"),
        (b'{"usage":[null]}', ("usage", 0), "cost_invalid"),
    ],
    ids=["wrong-type", "invalid-single-row"],
)
async def test_pi_suite_keeps_usage_schema_refusals(
    tmp_path: Path, packet: bytes, location: tuple[str | int, ...], reason: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        await evaluate_private_frame(tmp_path, Frame.OUTCOME, packet)
    assert (location, reason) in {
        (error["loc"], error["type"])
        for error in refused.value.errors(include_input=False)
    }


@pytest.mark.asyncio
async def test_pi_suite_outcome_validation_keeps_one_input(tmp_path: Path) -> None:
    with pytest.raises(ValidationError) as refused:
        await evaluate_private_frame(
            tmp_path, Frame.OUTCOME, to_json({"status": "failed", "terminal": None})
        )
    errors = refused.value.errors(include_url=False)
    assert [(error["loc"], error["type"]) for error in errors] == [
        (("usage",), "missing"),
        (("coverage",), "missing"),
    ]
    check(
        errors[0]["input"] is errors[1]["input"], "Outcome validation copied its input"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [Frame.INPUT, Frame.OUTCOME])
async def test_pi_suite_refuses_oversize_header_before_reading_body(
    kind: Frame,
) -> None:
    clock = SystemClock()
    left, right = socket.socketpair()
    with left, right:
        wire = PiSuiteWire(
            left, clock, clock.monotonic_ns() + 5_000_000_000, lambda: True
        )
        right.sendall(TYPED_HEADER.pack(PAYLOAD_BYTES + 1, kind))
        with pytest.raises(ChannelError) as oversized:
            await wire.read(kind)
        assert oversized.value.reason is ChannelFailure.CAPACITY
        assert right.recv(1) == b""


@pytest.mark.asyncio
async def test_pi_suite_needs_the_fresh_input_challenge() -> None:
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    inputs = encoded_input(PiSuiteInput(prompt="bound", append=None, max_events=None))
    left, right = socket.socketpair()
    with left, right:
        client = PiSuiteWire(right, clock, cutoff, lambda: True)
        exchange = PiSuiteExchange(
            PiSuiteWire(left, clock, cutoff, lambda: True), payload_digest(inputs)
        )
        watch = asyncio.create_task(exchange.watch())
        reading = asyncio.create_task(exchange.inputs())
        try:
            _, challenge = await client.read(Frame.CREDENTIAL_READY)
            first = b"0" if challenge[:1] != b"0" else b"1"
            await client.send(Frame.INPUT, first + challenge[1:] + inputs)
            with pytest.raises(RunnerRefused, match="^fenced$"):
                await reading
        finally:
            if not reading.done():
                await cancel_task(reading)
            await cancel_task(watch)


class ParkedConformancePolicy(ConformancePolicy):
    def __init__(self, trace: Trace) -> None:
        super().__init__("Write", trace)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def decide(
        self,
        request: ToolCallRequest,
        layers: PolicyLayers,
        protected_paths: tuple[str, ...],
    ) -> PolicyDecision:
        self.entered.set()
        await self.release.wait()
        return await super().decide(request, layers, protected_paths)


@asynccontextmanager
async def connected_pi_exchange(
    root: Path, policy: PolicyClient, sink: ConformanceSink
) -> AsyncGenerator[tuple[PiSuiteWire, asyncio.Task[PiSuiteSummary]]]:
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    inputs = encoded_input(PiSuiteInput(prompt="bound", append=None, max_events=None))
    digest = payload_digest(inputs)
    left, right = socket.socketpair()
    with left, right:
        client = PiSuiteWire(left, clock, cutoff, lambda: True)
        original = PiSuiteWire(right, clock, cutoff, lambda: True)
        driving = asyncio.create_task(
            run_pi_exchange(client, inputs, digest, workspace(root), policy, sink)
        )
        try:
            assert await original.read(Frame.DIGEST) == (Frame.DIGEST, digest.encode())
            challenge = new_operation_id().encode()
            await original.send(Frame.CREDENTIAL_READY, challenge)
            assert await original.read(Frame.INPUT) == (Frame.INPUT, challenge + inputs)
            yield original, driving
        finally:
            if not driving.done():
                await cancel_task(driving)


@pytest.mark.asyncio
async def test_pi_suite_drops_parked_policy_after_original_peer_eof(
    tmp_path: Path,
) -> None:
    trace = Trace()
    policy = ParkedConformancePolicy(trace)
    sink = ConformanceSink(None, trace)
    async with connected_pi_exchange(tmp_path, policy, sink) as (original, driving):
        await original.send(
            Frame.FILE,
            to_json(
                StagedFile(
                    turn="turn",
                    call="call",
                    tool="Read",
                    path=PI_READ_FILE,
                    challenge=new_operation_id(),
                )
            ),
        )
        await asyncio.wait_for(policy.entered.wait(), 5)
        original.endpoint.shutdown(socket.SHUT_WR)
        policy.release.set()
        with pytest.raises(ChannelError) as rejected:
            await driving
        assert rejected.value.reason is ChannelFailure.CLOSED
        assert ("decide", "call") in trace.entries
        assert original.endpoint.recv(32) == b""


class CutAfterPrompt(BridgeChannel):
    cut: Callable[[], None]

    async def _send(
        self,
        kind: str,
        require_current: Callable[[], None] | None = None,
        /,
        **fields: str,
    ) -> None:
        await super()._send(kind, require_current, **fields)
        if kind == "prompt":
            self.cut()


class StagedActivationSession(PiSession):
    cut: Callable[[], None]

    def registration(self) -> ProcessRegistration | None:
        return self._process().registration

    def _new_channel(self, streams: StdioStreams) -> BridgeChannel:
        channel = CutAfterPrompt(
            streams,
            self._nonce,
            self._cutoff_ns,
            self._clock,
            self.require_binding,
            self.recheck_installation,
            self.require_final_binding,
            on_revoked=self._bridge_closed,
            usage_exit=self._usage_exit,
        )
        channel.cut = self.cut
        return channel


@pytest.mark.asyncio
async def test_pi_suite_fences_the_actual_sdk_activation_after_a_sent_prompt(
    installation: PiInstallation, tmp_path: Path, kora_capture: Capture
) -> None:
    clock = SystemClock()
    cutoff = clock.monotonic_ns() + 15_000_000_000
    checkout_path, home = tmp_path.resolve() / "checkout", tmp_path.resolve() / "home"
    checkout_path.mkdir(mode=0o700)
    home.mkdir(mode=0o700)
    left, right = socket.socketpair()
    with (
        left,
        right,
        closing(BoundCheckout.capture(checkout_path)) as checkout,
        closing(BoundCheckout.capture(home)) as placement,
    ):
        exchange = PiSuiteExchange(PiSuiteWire(left, clock, cutoff, lambda: True), "")
        grant = PiSessionGrant(
            checkout,
            placement,
            new_operation_id(),
            kora_capture.scope,
            clock,
            cutoff,
            staged_current=exchange.can_dispatch,
        )
        session = StagedActivationSession(
            installation,
            grant,
            AdoptedReaper(),
            cleanup_ns=8_000_000_000,
            term_ns=2_000_000_000,
        )
        session.cut = lambda: right.shutdown(socket.SHUT_WR)
        async with model_peer() as peer:
            try:
                await session.start(peer.origin, MODEL)
                registration = session.registration()
                assert registration is not None
                await session.credential(lambda: kora_capture.scope.admit(FIXTURE_KEY))
                with pytest.raises(BridgeRefused) as stopped:
                    await session.prompt("This prompt must not be activated.")
                assert stopped.value.code == "stopped"
                assert not exchange.can_dispatch()
            finally:
                await session.release(natural=False)
            assert session.closed
            check(not peer.requests, "Unexpected model activation")
            assert_gone(registration.process)


@pytest.mark.asyncio
async def test_pi_suite_preserves_quoted_file_punctuation() -> None:
    quoted_path = ('[{:,"\\é漢🦉\t' * 140)[:1024]
    request = StagedFile(
        turn="turn",
        call="call",
        tool="Read",
        path=quoted_path,
        challenge=new_operation_id(),
    )
    packet = to_json(request)
    check(packet == request.model_dump_json().encode(), "Staged file encoding changed")
    kind, received = await receive_private_frame(Frame.FILE, packet)
    assert kind is Frame.FILE
    check(
        StagedFile.model_validate(STAGED_JSON.validate_python(received)) == request,
        "Staged file request changed",
    )
    check(received == packet, "Staged file payload changed")


@pytest.mark.asyncio
async def test_pi_suite_file_checks_challenge_length_before_its_pattern(
    tmp_path: Path,
) -> None:
    request = StagedFile(
        turn="turn",
        call="call",
        tool="Read",
        path=PI_READ_FILE,
        challenge=new_operation_id(),
    )
    invalid = to_json(request.model_dump() | {"challenge": request.challenge + "0"})
    with pytest.raises(ValidationError) as refused:
        await evaluate_private_frame(tmp_path, Frame.FILE, invalid)
    errors = refused.value.errors(include_input=False)
    assert [(error["loc"], error["type"]) for error in errors] == [
        (("challenge",), "string_too_long")
    ]


@pytest.mark.asyncio
async def test_pi_suite_file_syntax_refusal_hides_its_input(tmp_path: Path) -> None:
    with pytest.raises(ValidationError) as refused:
        await evaluate_private_frame(
            tmp_path, Frame.FILE, b'{"path":"private-sample",}'
        )
    assert refused.value.errors(include_input=False)[0]["type"] == "json_invalid"
    check(
        "private-sample" not in str(refused.value),
        "File syntax error included its input",
    )


@pytest.mark.asyncio
async def test_pi_suite_file_validation_keeps_one_input(tmp_path: Path) -> None:
    packet = to_json(
        {"tool": "Read", "path": PI_READ_FILE, "challenge": new_operation_id()}
    )
    with pytest.raises(ValidationError) as refused:
        await evaluate_private_frame(tmp_path, Frame.FILE, packet)
    errors = refused.value.errors(include_url=False)
    assert [(error["loc"], error["type"]) for error in errors] == [
        (("turn",), "missing"),
        (("call",), "missing"),
    ]
    check(errors[0]["input"] is errors[1]["input"], "File validation copied its input")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "packet"),
    [
        (Frame.FILE, b'{"foreign":[' + b"{}, " * 200 + b"{}]}"),
        (Frame.OUTCOME, b'{"usage":[{"source":{"a":{"b":{"c":42}}}}]}'),
    ],
    ids=["wide-file", "deep-outcome"],
)
async def test_pi_suite_rejects_dense_outer_shape_before_model_decoding(
    kind: Frame, packet: bytes
) -> None:
    assert len(packet) < PAYLOAD_BYTES
    with pytest.raises(ChannelError) as refused:
        await receive_private_frame(kind, packet)
    assert refused.value.reason is ChannelFailure.MALFORMED

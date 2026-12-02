import asyncio
import os
import traceback
from dataclasses import replace
from typing import Literal, cast

import pytest

from kora.conformance.capture import Capture
from kora.plugins.harness.codex.app_server_rpc import READ_SIZE, RpcError, RpcFailure
from kora.plugins.harness.codex.app_server_turn import TurnError, TurnFailure
from kora.plugins.harness.codex.selected_startup import (
    SelectedStartupError,
    SelectedStartupFailure,
)
from kora.plugins.runtime.local.bound_native_context import start_bound_app_turn
from kora.plugins.runtime.local.bound_native_launch import BoundNativeLaunch
from kora.protocols.harness import NativeLaunch
from kora.protocols.time import SystemClock
from kora.runner.channels import ChannelError, ChannelFailure
from tests.plugins.harness.codex.decline_turn_fixture import (
    COMMAND_APPROVAL,
    FILE_APPROVAL,
    ITEM,
    PRIVATE,
    PROMPT,
    ROOT_ACK,
    ROOT_REQUEST,
    TERMINAL,
    DeclineWriteBarrier,
    ReadBarrier,
    approval_frames,
    controller,
    exchanges,
    owned_wire,
    prepare,
)
from tests.plugins.harness.codex.selected_gated_stdio import Descriptor, close_gated
from tests.plugins.harness.codex.test_app_server_turn import TURN
from tests.plugins.harness.codex.test_selected_startup import (
    BEARER,
    IDENTITY,
    INITIALIZE,
    OMITTED,
    SELECTED,
    THREAD_ID,
    frame,
)
from tests.plugins.harness.codex.wire_fixture import FRAME_BUDGET, future_deadline, wire
from tests.plugins.runtime.local.test_bound_native_launch import (
    NativeInputs,
)
from tests.plugins.runtime.local.test_bound_native_launch import (
    native_inputs as native_inputs,
)

DECLINE = b'{"id":7,"result":{"decision":"decline"}}\n'
RESOLVED = frame(
    {
        "method": "serverRequest/resolved",
        "params": {"threadId": THREAD_ID, "requestId": 7},
    }
)


def acquire_owner(native_inputs: NativeInputs, capture: Capture) -> BoundNativeLaunch:
    return native_inputs.acquire_owner(
        native_inputs.bind(capture),
        native_inputs.roles,
        cutoff_ns=native_inputs.clock.monotonic_ns() + 10_000_000_000,
        stdio_limit=FRAME_BUDGET,
    )


@pytest.mark.parametrize(
    ("method", "request_id", "request_changes"),
    [
        pytest.param(COMMAND_APPROVAL, 7, {}, id="command-with-colliding-id"),
        pytest.param(
            COMMAND_APPROVAL, 8, {"environmentId": None}, id="command-null-environment"
        ),
        pytest.param(
            COMMAND_APPROVAL,
            -7,
            {
                "environmentId": SELECTED.environment_id,
                "availableDecisions": ["accept"],
            },
            id="command-matching-environment",
        ),
        pytest.param(FILE_APPROVAL, 7, {}, id="file"),
    ],
)
@pytest.mark.asyncio
async def test_codex_native_approval_decline_is_bound_to_one_live_root(
    native_inputs: NativeInputs,
    kora_capture: Capture,
    method: str,
    request_id: int,
    request_changes: dict[str, object],
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await native.acknowledge_root()
        item, request = approval_frames(
            native.selected,
            method,
            request_id=request_id,
            request_changes=request_changes,
        )

        with pytest.raises(ChannelError) as contender:
            await native.run(controller(native.app))
        await connection.send(item + request)
        response = await connection.peer_reader.readline()
        await connection.send(TERMINAL)
        terminal = await operation
        trailing = await native.trailing_bytes()

        assert contender.value.reason is ChannelFailure.BUSY
        assert terminal.turn_id == TURN
        assert terminal.status == "completed"
        assert response == (b'{"id":%d,"result":{"decision":"decline"}}\n' % request_id)
        assert trailing == b""
        assert PRIVATE.encode() not in response
        owner.stop()


@pytest.mark.parametrize("pending_id", [6, 7], ids=["thread", "root"])
@pytest.mark.asyncio
async def test_decline_refuses_a_server_request_before_exact_acknowledgement(
    native_inputs: NativeInputs, kora_capture: Capture, pending_id: int
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await prepare(connection, native.selected, pending_id=pending_id)
        item, request = approval_frames(native.selected, request_id=pending_id)
        acknowledgement = (
            ROOT_ACK
            if pending_id == 7
            else frame({"id": 6, "result": exchanges(native.selected)[-1].result})
        )

        await connection.send(item + request + acknowledgement)
        with pytest.raises(RpcError) as refused:
            await operation
        trailing = await native.trailing_bytes()

        assert refused.value.reason is RpcFailure.SERVER_REQUEST
        assert owner.stopped
        assert not native.waiting.is_set()
        assert trailing == b""


@pytest.mark.parametrize("pending_id", [6, 7], ids=["thread", "root"])
@pytest.mark.asyncio
async def test_latched_stop_retires_stalled_acknowledgement_without_peer_eof(
    native_inputs: NativeInputs, kora_capture: Capture, pending_id: int
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await prepare(connection, native.selected, pending_id=pending_id)
        if pending_id == 7:
            native.app.require_live_root_turn()

        native.stop.set()
        with pytest.raises(RpcError) as refused:
            await operation
        replacement = owned_wire(connection, owner, native.deadline)
        with pytest.raises(ChannelError) as closed:
            await replacement.run(controller(replacement.app))
        trailing = await native.trailing_bytes()

        assert refused.value.reason is RpcFailure.DECLINE_STOPPED
        assert closed.value.reason is ChannelFailure.CLOSED
        assert not native.waiting.is_set()
        assert not connection.peer_writer.is_closing()
        assert owner.stopped
        assert trailing == b""


@pytest.mark.parametrize(
    "changes",
    [{"approvalPolicy": "never"}, {"approvalsReviewer": "auto_review"}],
    ids=["legacy-policy", "other-reviewer"],
)
@pytest.mark.asyncio
async def test_decline_thread_acknowledges_untrusted_user_before_root_admission(
    native_inputs: NativeInputs, kora_capture: Capture, changes: dict[str, object]
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await prepare(connection, native.selected, pending_id=6, thread_changes=changes)
        reply = exchanges(native.selected, changes)[-1].result

        await connection.send(frame({"id": 6, "result": reply}))
        with pytest.raises(SelectedStartupError) as refused:
            await operation
        trailing = await native.trailing_bytes()

        assert refused.value.reason is SelectedStartupFailure.THREAD_ACKNOWLEDGEMENT
        assert owner.stopped
        assert not native.waiting.is_set()
        assert trailing == b""


@pytest.mark.parametrize(
    ("method", "request_id", "request_changes", "item_changes"),
    [
        pytest.param(COMMAND_APPROVAL, "7", {}, {}, id="string-id"),
        pytest.param(COMMAND_APPROVAL, True, {}, {}, id="boolean-id"),
        pytest.param(COMMAND_APPROVAL, 7, {"threadId": PRIVATE}, {}, id="wrong-thread"),
        pytest.param(COMMAND_APPROVAL, 7, {"turnId": PRIVATE}, {}, id="wrong-turn"),
        pytest.param(COMMAND_APPROVAL, 7, {"itemId": PRIVATE}, {}, id="wrong-item"),
        pytest.param(
            COMMAND_APPROVAL, 7, {}, {"type": "fileChange"}, id="wrong-item-type"
        ),
        pytest.param(
            COMMAND_APPROVAL, 7, {}, {"status": "completed"}, id="finished-item"
        ),
        pytest.param(COMMAND_APPROVAL, 7, {"command": ":"}, {}, id="wrong-command"),
        pytest.param(COMMAND_APPROVAL, 7, {"cwd": OMITTED}, {}, id="missing-cwd"),
        pytest.param(COMMAND_APPROVAL, 7, {"cwd": PRIVATE}, {}, id="wrong-cwd"),
        pytest.param(
            COMMAND_APPROVAL, 7, {"environmentId": PRIVATE}, {}, id="wrong-environment"
        ),
        pytest.param(
            COMMAND_APPROVAL, 7, {"kind": "writeStdin"}, {}, id="callback-kind"
        ),
        pytest.param(COMMAND_APPROVAL, 7, {"approvalId": PRIVATE}, {}, id="subcommand"),
        pytest.param(
            COMMAND_APPROVAL,
            7,
            {"networkApprovalContext": {"host": PRIVATE}},
            {},
            id="network-context",
        ),
        pytest.param(
            COMMAND_APPROVAL,
            7,
            {"proposedNetworkPolicyAmendments": [{"host": PRIVATE, "action": "allow"}]},
            {},
            id="network-amendment",
        ),
        pytest.param(
            COMMAND_APPROVAL,
            7,
            {"additionalPermissions": {"fileSystem": {}}},
            {},
            id="additional-permissions",
        ),
        pytest.param(
            FILE_APPROVAL, 7, {"grantRoot": PRIVATE}, {}, id="file-grant-root"
        ),
        pytest.param(
            FILE_APPROVAL,
            7,
            {},
            {"changes": [{"path": "fixture.txt", "kind": {"type": "add"}, "diff": 7}]},
            id="malformed-file-change",
        ),
        pytest.param(
            FILE_APPROVAL,
            7,
            {},
            {
                "changes": [
                    {
                        "path": "fixture.txt",
                        "kind": {"type": "update", "move_path": 7},
                        "diff": PRIVATE,
                    }
                ]
            },
            id="malformed-file-change-kind",
        ),
        pytest.param(
            "item/permissions/requestApproval", 7, {}, {}, id="unsupported-method"
        ),
    ],
)
@pytest.mark.asyncio
async def test_decline_refuses_an_unqualified_request_without_a_reply(
    native_inputs: NativeInputs,
    kora_capture: Capture,
    method: str,
    request_id: object,
    request_changes: dict[str, object],
    item_changes: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await native.acknowledge_root()
        item, request = approval_frames(
            native.selected,
            method,
            request_id=request_id,
            request_changes=request_changes,
            item_changes=item_changes,
        )

        await connection.send(item + request)
        with pytest.raises(RpcError) as refused:
            await operation
        trailing = await native.trailing_bytes()
        captured = capsys.readouterr()

        assert refused.value.args == (RpcFailure.SERVER_REQUEST.value,)
        assert PRIVATE not in "".join(traceback.format_exception(refused.value))
        assert captured.out == captured.err == ""
        assert owner.stopped
        assert trailing == b""


@pytest.mark.asyncio
async def test_bound_gate_borrows_decline_stream_until_actual_process_settlement(
    native_inputs: NativeInputs, kora_capture: Capture
) -> None:
    selected = replace(SELECTED, workspace=native_inputs.checkout.path)
    setup = (INITIALIZE, *exchanges(selected), ROOT_REQUEST)
    steps = tuple(
        (
            {"id": index, "method": step.method, "params": step.params},
            frame({"id": index, "result": step.result}),
        )
        for index, step in enumerate(setup, 1)
    )
    item, request = approval_frames(selected)
    script = f"""import json
import sys
source = sys.stdin.buffer
sink = sys.stdout.buffer
for incoming, outgoing in {steps!r}:
    assert json.loads(source.readline()) == incoming
    sink.write(outgoing)
    sink.flush()
    if incoming["id"] == 1:
        assert json.loads(source.readline()) == {{"method": "initialized"}}
sink.write({item + request!r})
sink.flush()
assert source.readline() == {DECLINE!r}
sink.write({TERMINAL!r})
sink.flush()
assert source.read() == b""
"""
    app = native_inputs.roles["app"]
    roles = {"app-server": replace(app, argv=(app.argv[0], "-u", "-c", script))}
    binding = native_inputs.bind(
        kora_capture, roles={role: recipe.environment for role, recipe in roles.items()}
    )
    clock = SystemClock()
    owner = native_inputs.acquire_owner(
        binding, roles, clock=clock, cutoff_ns=clock.monotonic_ns() + 10_000_000_000
    )

    try:
        async with asyncio.timeout(10):
            turn = await start_bound_app_turn(owner, {})
            completed = await controller(turn).run_declining_turn(
                IDENTITY,
                selected,
                BEARER,
                prompt=PROMPT,
                deadline=future_deadline(),
                stop=asyncio.Event(),
            )
            (gate,) = owner.gates
            assert gate.registration is not None
            pid = gate.registration.process.pid
            assert not gate.closed
            os.kill(pid, 0)
    finally:
        owner.stop()
        cleanup = clock.monotonic_ns() + 5_000_000_000
        for registered in owner.gates:
            await close_gated(registered, cleanup, clock, natural=True)

    assert completed.turn_id == TURN
    assert completed.status == "completed"
    assert gate.closed
    assert not owner.close_failed
    async with asyncio.timeout(5):
        assert await turn.stream.reader.read(1) == b""


@pytest.mark.asyncio
async def test_expiry_before_claim_retires_the_original_borrowed_app(
    native_inputs: NativeInputs, kora_capture: Capture
) -> None:
    app = native_inputs.roles["app"]
    script = "import sys; print('ready', flush=True); assert sys.stdin.read() == ''"
    role = replace(app, argv=(app.argv[0], "-u", "-c", script))
    roles = {"app-server": role}
    owner = native_inputs.acquire_owner(
        native_inputs.bind(kora_capture, roles={"app-server": role.environment}),
        roles,
        cutoff_ns=native_inputs.clock.monotonic_ns() + 10_000_000_000,
        stdio_limit=FRAME_BUDGET,
    )
    try:
        async with asyncio.timeout(5):
            turn = await start_bound_app_turn(owner, {})
            assert await turn.stream.reader.readline() == b"ready\n"
            (gate,) = owner.gates
            rpc = controller(turn)
            expected = replace(SELECTED, workspace=turn.workspace)

            native_inputs.clock.advance(10_000_000_000)
            with pytest.raises(ChannelError) as expired:
                await rpc.run_declining_turn(
                    IDENTITY,
                    expected,
                    BEARER,
                    prompt=PROMPT,
                    deadline=future_deadline(),
                    stop=asyncio.Event(),
                )

            assert expired.value.reason is ChannelFailure.DEADLINE
            assert owner.failure is ChannelFailure.DEADLINE
            assert owner.stopped
            assert owner.gates == (gate,)
            assert await turn.stream.reader.read(1) == b""
    finally:
        owner.stop()
        cutoff = native_inputs.clock.monotonic_ns() + 5_000_000_000
        for registered in owner.gates:
            await close_gated(registered, cutoff, SystemClock(), natural=True)

    assert gate.closed
    assert not owner.close_failed


@pytest.mark.asyncio
async def test_stalled_decline_retains_original_process_charge_until_release(
    native_inputs: NativeInputs, kora_capture: Capture
) -> None:
    roles = native_inputs.roles.copy()
    executor = roles["exec"]
    script = "import signal; print('ready', flush=True); signal.pause()"
    roles["exec"] = replace(executor, argv=(executor.argv[0], "-u", "-c", script))
    clock = SystemClock()
    owner = native_inputs.acquire_owner(
        native_inputs.bind(kora_capture),
        roles,
        clock=clock,
        cutoff_ns=clock.monotonic_ns() + 10_000_000_000,
        stdio_limit=FRAME_BUDGET,
    )
    try:
        async with wire() as connection:
            process_reader, process_writer = await owner.start_role_stdio("exec")
            assert await process_reader.readline() == b"ready\n"
            (gate,) = owner.gates
            registration = gate.registration
            assert registration is not None
            endpoint = cast(Descriptor, process_writer.get_extra_info("socket"))
            assert endpoint.fileno() >= 0
            writer = DeclineWriteBarrier(connection.writer, broken=False)
            native = owned_wire(
                connection,
                owner,
                future_deadline(),
                stream=NativeLaunch(connection.reader, writer),
            )
            operation = native.start()
            await native.acknowledge_root()
            item, request = approval_frames(native.selected)

            await connection.send(item + request)
            await writer.draining.wait()
            response = await connection.peer_reader.readline()
            native.app.require_live_root_turn()
            native.stop.set()
            with pytest.raises(RpcError) as original:
                await operation
            with pytest.raises(ChannelError) as replacement:
                await native.run(controller(native.app))
            trailing = await native.trailing_bytes()
            os.kill(registration.process.pid, 0)

            assert original.value.reason is RpcFailure.DECLINE_STOPPED
            assert replacement.value.reason is ChannelFailure.CLOSED
            assert response == DECLINE
            assert writer.writes == [DECLINE]
            assert writer.finished.is_set()
            assert trailing == b""
            assert owner.gates == (gate,)
            assert gate.registration is registration
            assert not gate.closed
    finally:
        owner.stop()
        cleanup = clock.monotonic_ns() + 5_000_000_000
        for registered in owner.gates:
            await close_gated(registered, cleanup, clock)

    assert gate.closed
    assert not owner.close_failed
    assert process_writer.is_closing()
    assert endpoint.fileno() == -1
    async with asyncio.timeout(5):
        assert await process_reader.read() == b""


@pytest.mark.asyncio
async def test_decline_does_not_answer_after_buffered_root_completion(
    native_inputs: NativeInputs, kora_capture: Capture
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await native.acknowledge_root()
        item, request = approval_frames(native.selected)

        await connection.send(item + request + TERMINAL)
        terminal = await operation
        trailing = await native.trailing_bytes()

        assert terminal.status == "completed"
        assert trailing == b""
        owner.stop()


@pytest.mark.asyncio
async def test_decline_discards_resolved_request_and_answers_only_next_live_item(
    native_inputs: NativeInputs, kora_capture: Capture
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await native.acknowledge_root()
        item, request = approval_frames(native.selected)
        closed = frame(
            {
                "method": "item/completed",
                "params": {
                    "threadId": THREAD_ID,
                    "turnId": TURN,
                    "item": {
                        "type": "commandExecution",
                        "id": ITEM,
                        "status": "declined",
                    },
                },
            }
        )
        next_item, next_request = approval_frames(
            native.selected,
            FILE_APPROVAL,
            request_id=8,
            request_changes={"itemId": "next-item"},
            item_changes={"id": "next-item"},
        )

        await connection.send(
            item + request + RESOLVED + closed + next_item + next_request
        )
        response = await connection.peer_reader.readline()
        await connection.send(TERMINAL)
        terminal = await operation
        trailing = await native.trailing_bytes()

        assert response == b'{"id":8,"result":{"decision":"decline"}}\n'
        assert terminal.status == "completed"
        assert trailing == b""
        owner.stop()


@pytest.mark.parametrize("following", [RESOLVED + TERMINAL, TERMINAL])
@pytest.mark.asyncio
async def test_decline_sees_ready_closure_after_an_exact_read_boundary(
    native_inputs: NativeInputs, kora_capture: Capture, following: bytes
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        reader = ReadBarrier(connection.reader, ready_after=len(following))
        native = owned_wire(
            connection,
            owner,
            future_deadline(),
            stream=NativeLaunch(reader, connection.writer),
        )
        operation = native.start()
        await native.acknowledge_root()
        item, short_request = approval_frames(
            native.selected, request_changes={"proposedExecpolicyAmendment": [""]}
        )
        _, request = approval_frames(
            native.selected,
            request_changes={
                "proposedExecpolicyAmendment": [" " * (READ_SIZE - len(short_request))]
            },
        )
        assert len(request) == READ_SIZE
        await connection.send(item)
        await native.observed_item.wait()
        reader.armed = True

        await connection.send(request + following)
        await reader.arrived.wait()
        assert reader.held_size == READ_SIZE
        reader.release.set()
        terminal = await operation
        trailing = await native.trailing_bytes()

        assert terminal.status == "completed"
        assert trailing == b""
        owner.stop()


@pytest.mark.asyncio
async def test_decline_requires_the_physical_owner_workspace(
    native_inputs: NativeInputs, kora_capture: Capture
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        expected = replace(native.selected, workspace=native.app.workspace / PRIVATE)

        with pytest.raises(TurnError) as mismatched:
            await controller(native.app).run_declining_turn(
                IDENTITY,
                expected,
                BEARER,
                prompt=PROMPT,
                deadline=future_deadline(),
                stop=asyncio.Event(),
            )
        trailing = await native.trailing_bytes()

        assert mismatched.value.reason is TurnFailure.IDENTITY_MISMATCH
        assert owner.stopped
        assert trailing == b""


@pytest.mark.asyncio
async def test_decline_charges_native_requests_to_inbound_frame_capacity(
    native_inputs: NativeInputs, kora_capture: Capture
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start(controller(native.app, max_messages=8))
        await native.acknowledge_root()
        item, request = approval_frames(native.selected)

        await connection.send(item + request)
        with pytest.raises(RpcError) as exhausted:
            await operation
        trailing = await native.trailing_bytes()

        assert exhausted.value.reason is RpcFailure.MESSAGE_LIMIT
        assert owner.stopped
        assert trailing == b""


@pytest.mark.parametrize("route", ["answered", "resolved", "second-id"])
@pytest.mark.asyncio
async def test_decline_replay_seals_the_original_owner(
    native_inputs: NativeInputs,
    kora_capture: Capture,
    route: Literal["answered", "resolved", "second-id"],
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        native = owned_wire(connection, owner, future_deadline())
        operation = native.start()
        await native.acknowledge_root()
        item, request = approval_frames(native.selected)
        if route == "resolved":
            await connection.send(item + request + RESOLVED + request)
        else:
            await connection.send(item + request)
            assert await connection.peer_reader.readline() == DECLINE
            _, repeated = approval_frames(
                native.selected, request_id=8 if route == "second-id" else 7
            )
            await connection.send(repeated)

        with pytest.raises(RpcError) as refused:
            await operation
        replacement_turn = owned_wire(connection, owner, native.deadline)
        with pytest.raises(ChannelError) as replacement:
            await replacement_turn.run(controller(replacement_turn.app))
        trailing = await native.trailing_bytes()

        assert refused.value.reason is RpcFailure.SERVER_REQUEST
        assert replacement.value.reason is ChannelFailure.CLOSED
        assert owner.stopped
        assert trailing == b""


@pytest.mark.parametrize(
    ("cause", "first_reason"),
    [
        ("stop", RpcFailure.DECLINE_STOPPED),
        ("stop-at-eof", RpcFailure.DECLINE_STOPPED),
        ("expiry", ChannelFailure.DEADLINE),
        ("shutdown", ChannelFailure.CLOSED),
        ("eof", RpcFailure.DISCONNECTED),
        ("cancel", None),
        ("write", RpcFailure.DISCONNECTED),
        ("drain", RpcFailure.DISCONNECTED),
        ("ambiguous", RpcFailure.DECLINE_STOPPED),
    ],
)
@pytest.mark.asyncio
async def test_codex_native_approval_stop_seals_pending_response(
    native_inputs: NativeInputs,
    kora_capture: Capture,
    cause: Literal[
        "stop",
        "stop-at-eof",
        "expiry",
        "shutdown",
        "eof",
        "cancel",
        "write",
        "drain",
        "ambiguous",
    ],
    first_reason: RpcFailure | ChannelFailure | None,
) -> None:
    owner = acquire_owner(native_inputs, kora_capture)
    async with wire() as connection:
        reader = ReadBarrier(connection.reader)
        writer = DeclineWriteBarrier(connection.writer, broken=cause == "write")
        native = owned_wire(
            connection, owner, future_deadline(), stream=NativeLaunch(reader, writer)
        )
        tasks_before = asyncio.all_tasks()
        operation = native.start()
        await native.acknowledge_root()
        item, request = approval_frames(native.selected)
        native.app.require_live_root_turn()
        with pytest.raises(ChannelError) as reused:
            await native.run(controller(native.app))
        await connection.send(item)
        await native.observed_item.wait()

        held_read = cause in {"stop", "stop-at-eof", "expiry", "shutdown", "cancel"}
        if cause == "eof":
            connection.peer_writer.write_eof()
        elif held_read:
            reader.armed = True
            if cause == "stop-at-eof":
                connection.peer_writer.write_eof()
            else:
                await connection.send(request)
            await reader.arrived.wait()
            if cause in {"stop", "stop-at-eof"}:
                native.stop.set()
            elif cause == "expiry":
                native_inputs.clock.advance(10_000_000_000)
            elif cause == "shutdown":
                owner.stop()
            else:
                operation.cancel()
            reader.release.set()
        else:
            await connection.send(request)
            if cause in {"drain", "ambiguous"}:
                await writer.draining.wait()
                assert await connection.peer_reader.readline() == DECLINE
                assert not operation.done()
                native.app.require_live_root_turn()
                if cause == "ambiguous":
                    native.stop.set()
                else:
                    connection.writer.transport.abort()
                    await connection.writer.wait_closed()
                    writer.release.set()
        with pytest.raises((RpcError, ChannelError, asyncio.CancelledError)) as refused:
            await operation
        with pytest.raises(ChannelError) as replacement:
            await native.run(controller(native.app))
        trailing = (
            await connection.peer_reader.read()
            if cause == "write"
            else await native.trailing_bytes()
        )
        tasks_after = asyncio.all_tasks()

        assert reused.value.reason is ChannelFailure.BUSY
        assert replacement.value.reason is ChannelFailure.CLOSED
        if first_reason is None:
            assert isinstance(refused.value, asyncio.CancelledError)
        else:
            assert isinstance(refused.value, (RpcError, ChannelError))
            assert refused.value.reason is first_reason
            assert PRIVATE not in "".join(traceback.format_exception(refused.value))
        assert reader.finished.is_set() == held_read
        assert writer.finished.is_set() == (cause in {"drain", "ambiguous"})
        assert writer.writes == (
            [DECLINE] if cause in {"write", "drain", "ambiguous"} else []
        )
        assert tasks_after == tasks_before
        assert owner.stopped
        assert trailing == b""

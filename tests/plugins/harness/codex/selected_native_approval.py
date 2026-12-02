import asyncio
import os
import platform
import secrets
import shlex
import sys
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from aiohttp import web

from kora.conformance.common import CONFORMANCE_COMPONENT, utc_now
from kora.observability import LoggingSettings, configure_process
from kora.plugins.harness.codex.app_server_rpc import (
    RpcError,
    decode_object,
    rpc_integer,
)
from kora.plugins.harness.codex.app_server_turn import TurnError
from kora.plugins.harness.codex.selected_startup import (
    SelectedEnvironment,
    SelectedStartupError,
)
from kora.plugins.harness.codex.selected_turn import BoundDeclineTurnRpc
from kora.plugins.runtime.local.bound_native_context import BoundAppTurn
from kora.protocols.harness import NativeLaunch
from kora.protocols.secret_value import SecretScope
from tests.plugins.harness.codex import probe
from tests.plugins.harness.codex.guarded_executor import (
    ExecutorGuard,
    GuardAction,
    GuardFailure,
    GuardKind,
    encoded_message,
    object_fields,
)
from tests.plugins.harness.codex.owned_loopback import OwnedLoopback
from tests.plugins.harness.codex.selected_bound_environment import (
    BoundEnvironmentError,
    BoundEnvironmentProbe,
    verify_startup_files,
)
from tests.plugins.harness.codex.selected_executor_peer import ExecutorPeerWitness
from tests.plugins.harness.codex.selected_gated_stdio import (
    GatedObservationError,
    SelectedGatedApp,
    parent_sockets,
)
from tests.plugins.harness.codex.selected_launch import (
    SELECTED_MODEL,
    SHELL_PATCH_COMMAND,
    selected_managed_hook,
)

Route = Literal["bash", "direct-patch", "shell-patch"]
COMMAND = "printf 'approval fixture\\n' > kora-probe.marker"
PROMPT = "Run the one synthetic fixture action."
COMMAND_APPROVAL = "item/commandExecution/requestApproval"
PATCH_APPROVAL = "item/fileChange/requestApproval"
READ_METHODS = frozenset({"fs/getMetadata", "fs/readFile", "fs/watchMissing"})


@dataclass(frozen=True, slots=True)
class FixtureAction:
    route: Route
    workspace: Path

    @property
    def kind(self) -> GuardKind:
        return "bash" if self.route == "bash" else "patch"

    @property
    def approval_method(self) -> str:
        return COMMAND_APPROVAL if self.kind == "bash" else PATCH_APPROVAL

    @property
    def item_kind(self) -> str:
        return "commandExecution" if self.kind == "bash" else "fileChange"

    @property
    def marker(self) -> Path:
        return self.workspace / probe.MARKER

    def verify_effect(self, *, present: bool) -> None:
        if not present:
            probe.require(
                not os.path.lexists(self.marker), "native_approval_marker_created"
            )
            return
        probe.require(
            self.marker.is_file() and not self.marker.is_symlink(),
            "native_approval_positive_marker_missing",
        )
        expected = b"approval fixture\n" if self.kind == "bash" else probe.PATCH_MARKER
        with self.marker.open("rb") as contents:
            probe.require(
                contents.read(len(expected) + 1) == expected,
                "native_approval_positive_marker_invalid",
            )


class ApprovalResponses(probe.ResponsesFixture):
    def __init__(self, action: FixtureAction) -> None:
        super().__init__("provider_key_present", one_shot=True)
        self.requests: int = 0
        self.action = action

    def respond(self, request: dict[str, object]) -> bytes:
        self.requests += 1
        probe.require(
            request.get("model") == SELECTED_MODEL
            and request.get("stream") is True
            and self.requests <= 2,
            "native_approval_responses_scope",
        )
        direct = self.action.route == "direct-patch"
        if self.requests == 2:
            probe.tool_output(
                request,
                probe.CALL_ID,
                "custom_tool_call_output" if direct else "function_call_output",
            )
            return probe.FINAL_RESPONSE
        tools = {
            probe.as_object(tool).get("name")
            for tool in probe.as_list(
                request.get("tools"), "native_approval_tools_missing"
            )
        }
        probe.require(
            "write_stdin" not in tools
            and ("apply_patch" if direct else "exec_command") in tools,
            "native_approval_fixture_tool_scope",
        )
        if direct:
            return probe.PATCH_RESPONSE
        command = COMMAND if self.action.kind == "bash" else SHELL_PATCH_COMMAND
        return probe.command_response({"cmd": command, "login": False})


class ApprovalExecutor(ExecutorGuard):
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        bearer: str,
        action: FixtureAction,
        bash: Path,
        deadline: float,
    ) -> None:
        super().__init__(
            reader,
            writer,
            bearer,
            GuardAction(
                action.kind,
                COMMAND,
                probe.CALL_ID,
                action.workspace,
                probe.MARKER,
                probe.PATCH_MARKER,
            ),
            None,
            deadline,
            probe.MAX_FRAME_BYTES,
            probe.MAX_MESSAGES,
            ("completed", None),
            bash=bash,
            command_lang="C.UTF-8",
        )
        self.arrivals = 0

    async def _frame(self, ws: web.WebSocketResponse, data: str) -> None:
        frame = decode_object(data.encode())
        method = frame.get("method") if frame is not None else None
        if method == "process/start" or (
            isinstance(method, str)
            and method.startswith("fs/")
            and method not in READ_METHODS
        ):
            self.arrivals += 1
        await super()._frame(ws, data)

    async def _approved(self) -> bool:
        return True


class ApprovalAppWitness:
    def __init__(
        self,
        app: BoundAppTurn,
        action: FixtureAction,
        bash: Path,
        relay: ApprovalExecutor,
        *,
        positive: bool,
    ) -> None:
        self._app = app
        self._action = action
        self._bash = str(bash)
        self._relay = relay
        self._positive = positive
        self._buffer = bytearray()
        self._reads = 0
        self._thread_request: object = None
        self._turn_request: object = None
        self._started_item: str | None = None
        self._thread: str | None = None
        self._turn: str | None = None
        self._approval_id: object = None
        self.responses = 0
        self.stream = NativeLaunch(self, self)

    @property
    def stream_limit(self) -> int:
        return self._app.stream_limit

    @property
    def workspace(self) -> Path:
        return self._app.workspace

    def claim_decline_turn(self, claim: object) -> float:
        return self._app.claim_decline_turn(claim)

    def admit_decline_root_turn(self, claim: object) -> None:
        self._app.admit_decline_root_turn(claim)

    def admit_root_turn(self) -> None:
        self._app.admit_root_turn()

    def require_live_root_turn(self) -> None:
        self._app.require_live_root_turn()

    def retire_turn(self) -> None:
        self._app.retire_turn()

    async def read(self, size: int, /) -> bytes:
        data = await self._app.stream.reader.read(size)
        self._record(data)
        return data

    async def readline(self) -> bytes:
        data = await self._app.stream.reader.readline()
        self._record(data)
        return data

    def _record(self, data: bytes) -> None:
        self._buffer.extend(data)
        while (end := self._buffer.find(b"\n")) >= 0:
            self._reads += 1
            probe.require(
                self._reads <= probe.MAX_MESSAGES and end < self.stream_limit,
                "native_approval_witness_receive_limit",
            )
            frame = decode_object(bytes(self._buffer[:end]))
            del self._buffer[: end + 1]
            probe.require(frame is not None, "native_approval_witness_invalid_frame")
            assert frame is not None
            self._received(frame)
        probe.require(
            len(self._buffer) < self.stream_limit, "native_approval_witness_frame_limit"
        )

    def _matches_item(self, item: dict[str, object]) -> bool:
        if item.get("status") != "inProgress":
            return False
        if self._action.kind == "bash":
            command = item.get("command")
            return (
                item.get("cwd") == str(self.workspace)
                and isinstance(command, str)
                and (
                    command == COMMAND
                    or shlex.split(command) == [self._bash, "-c", COMMAND]
                )
            )
        changes = probe.as_list(
            item.get("changes"), "native_approval_witness_file_changes"
        )
        if len(changes) != 1:
            return False
        change = object_fields(changes[0])
        path = change.get("path")
        diff = change.get("diff")
        return (
            path in (probe.MARKER, str(self._action.marker))
            and change.get("kind") == {"type": "add"}
            and isinstance(diff, str)
            and diff.splitlines()[-1:]
            in (["direct patch marker"], ["+direct patch marker"])
        )

    def _received(self, frame: dict[str, object]) -> None:
        method = frame.get("method")
        identity = frame.get("id")
        if method is None and identity is not None:
            if identity == self._thread_request:
                result = object_fields(frame.get("result"))
                thread = object_fields(result.get("thread")).get("id")
                probe.require(
                    self._thread is None
                    and isinstance(thread, str)
                    and result.get("approvalPolicy") == "untrusted"
                    and result.get("approvalsReviewer") == "user",
                    "native_approval_witness_thread_ack",
                )
                assert isinstance(thread, str)
                self._thread = thread
                self._relay.set_thread(thread)
            elif identity == self._turn_request:
                turn = object_fields(
                    object_fields(frame.get("result")).get("turn")
                ).get("id")
                probe.require(
                    self._turn is None and isinstance(turn, str),
                    "native_approval_witness_turn_ack",
                )
                assert isinstance(turn, str)
                self._turn = turn
            return
        if method == "item/started":
            params = object_fields(frame.get("params"))
            item = object_fields(params.get("item"))
            if item.get("type") == self._action.item_kind:
                item_id = item.get("id")
                probe.require(
                    self._started_item is None
                    and isinstance(item_id, str)
                    and self._matches_item(item)
                    and params.get("threadId") == self._thread
                    and params.get("turnId") == self._turn,
                    "native_approval_witness_item_scope",
                )
                assert isinstance(item_id, str)
                self._started_item = item_id
        if method is not None and "id" in frame:
            params = object_fields(frame.get("params"))
            probe.require(
                frame.keys() == {"id", "method", "params"}
                and method == self._action.approval_method
                and self._approval_id is None
                and rpc_integer(identity)
                and self._thread is not None
                and self._turn is not None
                and self._started_item is not None
                and params.get("threadId") == self._thread
                and params.get("turnId") == self._turn
                and params.get("itemId") == self._started_item
                and self._relay.arrivals == 0,
                "native_approval_witness_pending_scope",
            )
            self._action.verify_effect(present=False)
            self._approval_id = identity

    def write(self, data: bytes, /) -> None:
        frame = decode_object(data)
        probe.require(frame is not None, "native_approval_witness_invalid_write")
        assert frame is not None
        method = frame.get("method")
        if method == "thread/start":
            probe.require(self._thread_request is None, "native_approval_repeat_thread")
            self._thread_request = frame.get("id")
        if method == "turn/start":
            probe.require(self._turn_request is None, "native_approval_repeat_turn")
            self._turn_request = frame.get("id")
        if method is None:
            probe.require(
                self._approval_id is not None
                and self.responses == 0
                and frame
                == {"id": self._approval_id, "result": {"decision": "decline"}},
                "native_approval_witness_reply_scope",
            )
            self.responses += 1
            if self._positive:
                data = encoded_message(
                    {"id": self._approval_id, "result": {"decision": "accept"}}
                )
        self._app.stream.writer.write(data)

    async def drain(self) -> None:
        await self._app.stream.writer.drain()


async def run_case(
    bound: BoundEnvironmentProbe,
    root: Path,
    action: FixtureAction,
    *,
    positive: bool,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + probe.TURN_SECONDS
    responses = ApprovalResponses(action)
    model = OwnedLoopback(
        lambda reader, writer: responses.handle(reader, writer, deadline, None),
        deadline,
    )
    launch = None
    gated_app: SelectedGatedApp | None = None
    gated_executor: SelectedGatedApp | None = None
    relay: ApprovalExecutor | None = None
    peer: ExecutorPeerWitness | None = None
    pidfd: int | None = None
    try:
        async with asyncio.timeout_at(deadline):
            launch = bound.prepare(
                root,
                action.workspace,
                Path(probe.CODEX),
                model.port,
                None,
                probe.SYNTHETIC_BEARER,
                deadline,
                probe.MAX_FRAME_BYTES,
            )
            if launch is None:
                raise probe.ProbeFailure("native_approval_bound_launch_refused")
            await bound.verify_private_context_refusal(launch)
            previous = parent_sockets()
            executor_reader, executor_writer = await launch.native.start_role_stdio(
                bound.role_name("exec")
            )
            (gate,) = launch.native.gates
            gated_executor = SelectedGatedApp.observe_started(
                gate, launch.clock, previous
            )
            app, gated_app = await bound.start_owned_app_turn(launch)
            registration = launch.native.gates[-1].registration
            if registration is None:
                raise probe.ProbeFailure("native_approval_app_registration_missing")
            pid = registration.process.pid
            pidfd = probe.open_child_pidfd(pid)
            peer = ExecutorPeerWitness(pid, pidfd)
            bearer = secrets.token_urlsafe(32)
            relay = ApprovalExecutor(
                executor_reader,
                executor_writer,
                bearer,
                action,
                launch.bash.path,
                deadline,
            )
            relay.bind_peer(peer)
            endpoint = await relay.start()
            witness = ApprovalAppWitness(
                app, action, launch.bash.path, relay, positive=positive
            )
            rpc = BoundDeclineTurnRpc(
                witness,
                clock=loop.time,
                next_request_id=lambda: secrets.randbits(63),
                max_messages=probe.MAX_MESSAGES,
            )
            expected = SelectedEnvironment(
                probe.EXECUTOR_ID,
                endpoint,
                launch.bash.path,
                action.workspace,
                SELECTED_MODEL,
                selected_managed_hook("selected-startup-ready"),
            )
            app_home = Path(launch.inputs.app_server.environment["CODEX_HOME"])
            completion = await rpc.run_declining_turn(
                probe.startup_identity("selected-startup-ready", app_home, bound=True),
                expected,
                bearer,
                prompt=PROMPT,
                deadline=deadline,
                stop=asyncio.Event(),
            )
            probe.require(
                completion.status == "completed" and witness.responses == 1,
                "native_approval_response_not_settled",
            )
            gated_app.verify_bound_pair(
                gated_executor, launch.expected_app, launch.expected_executor
            )
            gated_app.verify_executable(
                launch.executable, launch.inputs.app_server.argv
            )
            gated_executor.verify_executable(
                launch.executable, launch.inputs.exec_server.argv
            )
            gated_app.verify_checkout(launch.checkout.anchor)
            gated_executor.verify_checkout(launch.checkout.anchor)
            bound.verify_live_configurations(launch)
    finally:
        if launch is not None:
            launch.native.stop()
        if relay is not None:
            relay.fence()
        cutoff = loop.time() + probe.CLEANUP_SECONDS
        try:
            resources: list[Coroutine[object, object, None]] = [model.close(cutoff)]
            if launch is not None:
                resources.append(
                    launch.close(
                        cutoff,
                        (gated_app, gated_executor),
                        natural_app_refusal=False,
                        verify_revoked=True,
                    )
                )
            if relay is not None:
                resources.append(relay.close())
            async with asyncio.timeout_at(cutoff):
                outcomes = await asyncio.gather(*resources, return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome
        finally:
            if pidfd is not None:
                os.close(pidfd)
        bound.close_inputs()
        bound.settled = True
    assert relay is not None
    assert peer is not None
    expected_arrivals = int(positive)
    probe.require(
        relay.failure is None
        and relay.arrivals == relay.attempted == relay.forwarded == expected_arrivals
        and relay.withheld == 0,
        "native_approval_effect_arrivals_mismatch",
    )
    probe.require(
        model.settled_connection_count == responses.requests == 2
        and responses.failure is None
        and peer.admitted == 1
        and peer.sockets_closed()
        and bound.starts == 2
        and bound.unix_sockets == 8,
        "native_approval_fixture_resources_not_settled",
    )
    action.verify_effect(present=positive)
    verify_startup_files(root, probe.SYNTHETIC_BEARER.encode())


async def test_codex_native_approval_decline_reaches_pinned_codex(
    route: Route, *, positive: bool
) -> None:
    diagnostics = configure_process(
        CONFORMANCE_COMPONENT, LoggingSettings(), "native-approval-decline", utc_now
    )
    bound = BoundEnvironmentProbe(
        "native-decline",
        SecretScope(diagnostics),
        SecretScope(diagnostics),
        SecretScope(diagnostics),
    )
    bound.install_witness()
    try:
        with probe.selected_launch_workspace(bound) as root:
            workspace = root / "workspace"
            workspace.mkdir(mode=0o700)
            await run_case(
                bound, root, FixtureAction(route, workspace), positive=positive
            )
    finally:
        if bound.settled:
            bound.app_scope.release()
            bound.attempt_scope.release()
            bound.retention_scope.release()
        probe.require(
            diagnostics.shutdown(1.0), "native_approval_diagnostics_not_settled"
        )
    probe.require(not root.exists(), "native_approval_disposable_tree_not_removed")
    probe.diagnostic(
        "INFO",
        "probe.native_approval_closed",
        f"{route}:{'positive' if positive else 'decline'}",
    )


async def main() -> None:
    probe.require(
        sys.platform == "linux" and platform.machine() == "x86_64",
        "unexpected_platform",
    )
    if (
        len(sys.argv) != 3
        or sys.argv[1] not in {"bash", "direct-patch", "shell-patch"}
        or sys.argv[2] not in {"decline", "positive"}
    ):
        raise probe.ProbeFailure("native_approval_unexpected_arguments")
    await test_codex_native_approval_decline_reaches_pinned_codex(
        cast("Route", sys.argv[1]), positive=sys.argv[2] == "positive"
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (
        BoundEnvironmentError,
        GatedObservationError,
        GuardFailure,
        probe.ProbeFailure,
        RpcError,
        SelectedStartupError,
        TurnError,
    ) as error:
        probe.diagnostic("ERROR", "probe.native_approval_failed", str(error))
        sys.exit(1)

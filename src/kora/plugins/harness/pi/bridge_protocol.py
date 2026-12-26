import asyncio
import json
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Final, Literal, Protocol, cast

from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.json import JsonObject
from kora.ir.text import fits_utf8
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.plugins.harness.pi.file_call import FileRequest, PiFileCalls
from kora.plugins.harness.pi.limits import MAX_FRAME_BYTES as MAX_FRAME_BYTES
from kora.plugins.harness.pi.limits import MAX_PROMPT_BYTES as MAX_PROMPT_BYTES
from kora.plugins.harness.pi.mcp_witness_call import (
    MCP_WITNESS_TOOL,
    McpWitnessRefused,
    McpWitnessRequest,
    PiMcpWitnessCall,
)
from kora.plugins.harness.pi.shell_call import (
    BashRequest,
    PiShellCall,
    ShellCallRefused,
)
from kora.plugins.harness.pi.usage import PiUsage
from kora.protocols.lifetime import new_operation_id
from kora.protocols.policy import PolicyFileRefused
from kora.protocols.secret_value import SecretValue
from kora.protocols.time import Clock
from kora.runner.channels import ChannelError, DescriptorReadiness, wait_future
from kora.runner.native_io import observed
from kora.runner.process_stdio import StdioReader, StdioStreams

MAX_USAGE_BYTES: Final[int] = 1_024
MAX_COMMAND_BYTES: Final[int] = 32_768
MAX_RESULT_BYTES: Final[int] = 8_192
MAX_FILE_CALLS: Final[int] = 3
MAX_HISTORY_BYTES: Final[int] = 262_144
_CALL_ID: Final[re.Pattern[str]] = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_NONCE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")
_FAILURES: Final = ("protocol", "startup", "credential", "prompt", "stopped")
Command = Literal["init", "credential", "prompt"]
Reply = Literal["ready", "credential_ready", "terminal"]


class _Endpoint(Protocol):
    def fileno(self) -> int: ...


class BridgeRefused(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("pi_bridge_refused")


class BridgeReportedFailure(BridgeRefused):
    def __init__(self, code: str, status: int | None = None) -> None:
        super().__init__(code)
        self.status = status


class FileHistory:
    def __init__(self, prompt: str) -> None:
        self._entries: list[bytes] = []
        self._remaining = MAX_HISTORY_BYTES - 1
        self.retain({"prompt": prompt})

    def retain(self, value: JsonObject) -> None:
        entry = canonical_bytes(value)
        size = len(entry) + 1
        if size > self._remaining:
            raise BridgeRefused("protocol")
        self._entries.append(entry)
        self._remaining -= size


class InstalledControl(Protocol):
    relay: Callable[[str], Awaitable[str]] | None

    def guard(self) -> AbstractContextManager[bool]: ...

    def progress(self, completed_turn: str | None) -> None: ...

    def calling(self, name: str, id_: str) -> None: ...

    def called(self, id_: str) -> None: ...


class BridgeChannel:
    def __init__(
        self,
        streams: StdioStreams,
        nonce: str,
        cutoff_ns: int,
        clock: Clock,
        require_binding: Callable[[bool], None],
        recheck_installation: Callable[[], Awaitable[None]],
        require_final_binding: Callable[[asyncio.Future[None]], Awaitable[None]],
        shell: PiShellCall | None = None,
        on_revoked: Callable[[], None] | None = None,
        usage_exit: Callable[[], int | None] | None = None,
        *,
        files: PiFileCalls | None = None,
        installed: InstalledControl | None = None,
        mcp_witness: PiMcpWitnessCall | None = None,
    ) -> None:
        if _NONCE.fullmatch(nonce) is None:
            raise BridgeRefused("protocol")
        self._reader, self._writer = streams
        self._receive = self._reader if isinstance(self._reader, StdioReader) else None
        profiles = [
            name
            for name, owner in (
                ("bash", shell),
                ("files", files),
                ("mcp-witness", mcp_witness),
            )
            if owner is not None
        ]
        self._installed = installed
        if installed is not None:
            if profiles != ["bash", "files"]:
                raise BridgeRefused("protocol")
            profiles = ["qualification" if installed.relay is not None else "installed"]
        if len(profiles) > 1 or (profiles and self._receive is None):
            raise BridgeRefused("protocol")
        self._profile = profiles[0] if profiles else None
        self._observe_turns = files is not None and files.observer is not None
        self._read_bytes: int = 0
        self._endpoint = cast(_Endpoint, self._writer.get_extra_info("socket"))
        self._nonce = nonce
        self._cutoff_ns = cutoff_ns
        self._clock = clock
        self._require_binding = require_binding
        self._recheck_installation = recheck_installation
        self._require_final_binding = require_final_binding
        self._receipt_revoked: asyncio.Future[None] = (
            asyncio.get_running_loop().create_future()
        )
        self._shell = shell
        self._files = files
        self._mcp = mcp_witness
        self._on_revoked = on_revoked
        self._tool_stop: Callable[[], None] | None = None
        self._usage_exit = usage_exit
        self._usage: PiUsage | None = None
        self._terminal = False
        self._phase: Command | None = "init"
        self._revoked: bool = False
        self._waiting: tuple[int, DescriptorReadiness] | None = None

    async def initialize(self, origin: str, model: str) -> None:
        profile: dict[str, str] = {}
        if self._profile is not None:
            profile = {
                "profile": "files-observed" if self._observe_turns else self._profile,
                "cutoff": str(self._native_cutoff()),
            }
        await self._exchange(
            "init", "ready", "credential", origin=origin, model=model, **profile
        )
        if self._installed is not None or (self._files is None and self._mcp is None):
            self._usage = PiUsage(
                self._nonce, model, installed=self._installed is not None
            )

    def usage_snapshot(self) -> tuple[tuple[UsageRow, ...], UsageCoverage]:
        usage = self._require_usage()
        exit_status = self._usage_exit_status()
        if exit_status is not None and exit_status != 0:
            usage.note_gap()
        return usage.snapshot(self._terminal and exit_status == 0)

    def _usage_exit_status(self) -> int | None:
        return self._usage_exit() if self._usage_exit is not None else None

    def _require_usage(self) -> PiUsage:
        if self._usage is None:
            raise BridgeRefused("protocol")
        return self._usage

    async def credential(self, key: SecretValue | Callable[[], SecretValue]) -> None:
        await self._exchange("credential", "credential_ready", "prompt", key)

    async def prompt(
        self, text: str, *, system_prompt_append: str | None = None
    ) -> str:
        if len(text) > MAX_PROMPT_BYTES or not fits_utf8(text, MAX_PROMPT_BYTES):
            raise BridgeRefused("protocol")
        fields = {"text": text}
        if system_prompt_append is not None:
            if (
                (self._profile is not None and self._installed is None)
                or len(system_prompt_append) > MAX_FRAME_BYTES
                or not fits_utf8(system_prompt_append, MAX_FRAME_BYTES)
            ):
                raise BridgeRefused("protocol")
            fields["system_prompt_append"] = system_prompt_append
        return await self._exchange("prompt", "terminal", None, **fields)

    def revoke(self) -> None:
        if self._revoked:
            return
        self._revoked = True
        if self._tool_stop is not None:
            self._tool_stop()
        if self._terminal and self._usage_exit_status() != 0:
            self._terminal = False
            self._require_usage().note_gap()
        if not self._receipt_revoked.done():
            self._receipt_revoked.set_result(None)
        self._release_waiter()
        self._writer.transport.abort()
        if self._on_revoked is not None:
            self._on_revoked()

    def _bind_tool_stop(self, stop: Callable[[], None]) -> Callable[[], None]:
        self._remaining()
        if self._tool_stop is not None:
            raise BridgeRefused("protocol")
        self._tool_stop = stop

        def release() -> None:
            self._tool_stop = None

        return release

    async def _exchange(
        self,
        kind: Command,
        reply: Reply,
        following: Command | None,
        secret: SecretValue | Callable[[], SecretValue] | None = None,
        /,
        **fields: str,
    ) -> str:
        try:
            self._remaining()
        except BridgeRefused:
            self.revoke()
            raise
        if self._phase != kind:
            raise BridgeRefused("protocol")
        self._phase = None
        complete = False
        try:
            self._require_binding(False)
            challenge = new_operation_id()
            if secret is not None:
                key = secret() if callable(secret) else secret
                with self._guard() as allowed:
                    if not allowed:
                        raise BridgeRefused("stopped")
                    fields["key"] = key.reveal()
            await self._send(kind, **fields)
            await self._send("activate", challenge=challenge)
            if kind == "prompt":
                if self._files is not None:
                    response = await self._file_reply(
                        challenge, self._files, fields["text"]
                    )
                elif self._shell is not None:
                    response = await self._prompt_reply(challenge, self._shell)
                elif self._mcp is not None:
                    response = await self._mcp_reply(challenge, self._mcp)
                else:
                    response = await self._prompt_terminal(
                        await self._read_usage(challenge)
                    )
            else:
                response = await self._reply(await self._read(challenge), reply)
            self._phase, complete = following, True
            return response
        finally:
            if not complete:
                if kind == "prompt" and self._usage is not None:
                    self._usage.note_gap()
                self.revoke()

    def _guard(self) -> AbstractContextManager[bool]:
        return self._installed.guard() if self._installed else nullcontext(True)

    def _native_cutoff(self) -> int:
        native = (
            time.CLOCK_MONOTONIC_RAW
            if sys.platform == "darwin"
            else time.CLOCK_MONOTONIC
        )
        earlier_native = time.clock_gettime_ns(native)
        return min(
            (1 << 63) - 1,
            earlier_native + (self._cutoff_ns - self._clock.monotonic_ns()) - 1,
        )

    def _remaining(self) -> float:
        if self._revoked:
            raise BridgeRefused("closed")
        remaining = self._cutoff_ns - self._clock.monotonic_ns()
        if remaining <= 0:
            raise BridgeRefused("deadline")
        return remaining / 1_000_000_000

    def _release_waiter(self) -> None:
        waiting, self._waiting = self._waiting, None
        if waiting is not None:
            descriptor, ready = waiting
            try:
                ready.close()
            finally:
                os.close(descriptor)

    async def _wait_writable(self, descriptor: int) -> None:
        duplicate = os.dup(descriptor)
        try:
            self._waiting = (duplicate, DescriptorReadiness(duplicate, writing=True))
        except (OSError, RuntimeError):
            os.close(duplicate)
            raise BridgeRefused("closed") from None
        try:
            await wait_future(self._waiting[1].ready, self._cutoff_ns, self._clock)
        finally:
            self._release_waiter()

    async def _send(
        self,
        kind: str,
        require_current: Callable[[], None] | None = None,
        /,
        **fields: str,
    ) -> None:
        record = (
            json.dumps(
                {"kind": kind, "nonce": self._nonce, **fields},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
            + b"\n"
        )
        if len(record) > MAX_FRAME_BYTES:
            raise BridgeRefused("protocol")
        try:
            remaining = memoryview(record)
            while remaining:
                if require_current is not None:
                    require_current()
                self._require_binding(False)
                self._remaining()
                descriptor = self._endpoint.fileno()
                try:
                    with self._guard() as allowed:
                        if not allowed:
                            raise BridgeRefused("stopped")
                        self._remaining()
                        written = os.write(descriptor, remaining)
                except BlockingIOError:
                    await self._wait_writable(descriptor)
                    self._remaining()
                    self._require_binding(False)
                    if require_current is not None:
                        require_current()
                    await self._recheck_installation()
                    continue
                if written <= 0:
                    raise BridgeRefused("closed")
                remaining = remaining[written:]
        except ChannelError:
            raise BridgeRefused("deadline") from None
        except OSError:
            raise BridgeRefused("closed") from None

    async def _read(self, challenge: str | Callable[[], str | None]) -> JsonObject:
        try:
            async with asyncio.timeout(self._remaining()):
                prefix = b""
                if callable(challenge):
                    prefix = await self._reader.readexactly(1)
                    self._remaining()
                    if challenge() is None:
                        raise BridgeRefused("protocol")
                record = (
                    prefix
                    if prefix == b"\n"
                    else prefix + await self._reader.readuntil(b"\n")
                )
        except TimeoutError:
            raise BridgeRefused("closed" if self._revoked else "deadline") from None
        except (OSError, EOFError, asyncio.LimitOverrunError) as error:
            self._remaining()
            oversized = isinstance(error, asyncio.LimitOverrunError)
            raise BridgeRefused("protocol" if oversized else "closed") from None
        self._remaining()
        frame = decode_strict_json(record, MAX_FRAME_BYTES, 1)
        if (
            isinstance(frame, dict)
            and frame.get("kind") == "usage"
            and (
                len(record) > MAX_USAGE_BYTES
                or (
                    json.dumps(
                        frame, ensure_ascii=False, separators=(",", ":")
                    ).encode()
                    + b"\n"
                )
                != record
            )
        ):
            raise BridgeRefused("protocol")
        expected = challenge() if callable(challenge) else challenge
        if (
            b"\r" in record
            or not isinstance(frame, dict)
            or frame.pop("nonce", None) != self._nonce
            or expected is None
            or frame.pop("challenge", None) != expected
        ):
            raise BridgeRefused("protocol")
        self._read_bytes += len(record)
        return frame

    async def _read_usage(
        self, challenge: str, first: JsonObject | None = None
    ) -> JsonObject:
        usage = self._require_usage()
        frame = await self._read(challenge) if first is None else first
        installed = self._installed
        if installed is not None and installed.relay is not None:
            body = frame.get("body")
            if (
                frame.get("kind") != "model"
                or len(frame) != 2
                or not isinstance(body, str)
            ):
                raise BridgeRefused("protocol")
            self._require_binding(False)
            result = await installed.relay(body)
            await self._send("model_result", challenge=challenge, result=result)
            frame = await self._read(challenge)
        while frame.get("kind") == "usage":
            self._remaining()
            if not usage.accept(frame):
                raise BridgeRefused("protocol")
            if installed is not None:
                installed.progress(
                    usage.message_id() if frame["stage"] == "end" else None
                )
            frame = await self._read(challenge)
        return frame

    async def _prompt_terminal(self, frame: JsonObject) -> str:
        answer = await self._reply(frame, "terminal")
        self._require_usage().finish_response()
        self._terminal = True
        return answer

    async def _verify_terminal_eof(self) -> None:
        try:
            async with asyncio.timeout(self._remaining()):
                trailing = await self._reader.read(1)
        except (OSError, TimeoutError) as error:
            self._remaining()
            code = "deadline" if isinstance(error, TimeoutError) else "closed"
            raise BridgeRefused(code) from None
        self._remaining()
        if trailing:
            raise BridgeRefused("protocol")

    async def _reply(self, frame: JsonObject, expected: Reply) -> str:
        match frame:
            case {"kind": "failure", "code": "prompt", "status": int(status)} if (
                self._installed is not None
                and expected == "terminal"
                and len(frame) == 3
                and 400 <= status <= 599
            ):
                await self._verify_final_binding()
                raise BridgeReportedFailure("prompt", status)
            case {"kind": "failure", "code": str(code)} if (
                len(frame) == 2 and code in _FAILURES
            ):
                await self._verify_final_binding()
                raise BridgeReportedFailure(code)
            case {"kind": "terminal", "text": str(text)} if (
                len(frame) == 2 and expected == "terminal"
            ):
                await self._verify_terminal_eof()
                await self._verify_final_binding()
                return text
            case {"kind": kind} if len(frame) == 1 and kind == expected != "terminal":
                self._require_binding(False)
                self._remaining()
                return ""
            case _:
                raise BridgeRefused("protocol")

    async def _verify_final_binding(self) -> None:
        try:
            async with asyncio.timeout(self._remaining()):
                await self._require_final_binding(self._receipt_revoked)
        except TimeoutError:
            raise BridgeRefused("closed" if self._revoked else "deadline") from None
        except BridgeRefused:
            self._remaining()
            raise
        self._remaining()

    async def _prompt_reply(self, challenge: str, shell: PiShellCall) -> str:
        frame = await self._read_usage(challenge)
        match frame:
            case {
                "kind": "bash_call",
                "id": str(id_),
                "call": str(operation),
                "command": str(command),
            } if (
                len(frame) == 4
                and _CALL_ID.fullmatch(id_) is not None
                and _NONCE.fullmatch(operation) is not None
                and operation not in (challenge, self._nonce)
                and 0 < len(command.encode()) <= MAX_COMMAND_BYTES
            ):
                call = BashRequest(id_, operation, command)
            case _:
                if frame.get("kind") == "failure":
                    await self._reply(frame, "terminal")
                raise BridgeRefused("protocol")

        selected, frame = await self._tool_exchange(
            challenge,
            call.challenge,
            call.id,
            "bash_result",
            lambda current: shell.run(call, self._cutoff_ns, current),
        )
        return await self._prompt_terminal(await self._read_usage(selected, frame))

    async def _file_reply(self, challenge: str, files: PiFileCalls, prompt: str) -> str:
        history = FileHistory(prompt)
        ids: set[str] = set()
        operations = {challenge, self._nonce}
        installed = self._installed
        frame = (
            await self._read(challenge)
            if installed is None
            else await self._read_usage(challenge)
        )
        while frame.get("kind") in ("file_call", "bash_call"):
            if installed is not None and frame.get("kind") == "bash_call":
                command, id_, operation = (
                    frame.get("command"),
                    frame.get("id"),
                    frame.get("call"),
                )
                shell = self._shell
                if (
                    shell is None
                    or len(frame) != 4
                    or len(ids) >= 5
                    or not isinstance(command, str)
                    or not 0 < len(command.encode()) <= MAX_COMMAND_BYTES
                    or not isinstance(id_, str)
                    or not _CALL_ID.fullmatch(id_)
                    or id_ in ids
                    or not isinstance(operation, str)
                    or not _NONCE.fullmatch(operation)
                    or operation in operations
                ):
                    raise BridgeRefused("protocol")
                ids.add(id_)
                operations.add(operation)
                history.retain(frame)
                installed.calling("Bash", id_)
                bash = BashRequest(id_, operation, command)

                async def execute(
                    current: Callable[[], bool],
                    request: BashRequest = bash,
                    owner: PiShellCall = shell,
                ) -> str:
                    result = await owner.run(request, self._cutoff_ns, current)
                    history.retain({"id": request.id, "result": result})
                    return result

                challenge, frame = await self._tool_exchange(
                    challenge, operation, id_, "bash_result", execute
                )
                operations.add(challenge)
                frame = await self._read_usage(challenge, frame)
                continue
            match frame:
                case {
                    "kind": "file_call",
                    "id": str(id_),
                    "call": str(operation),
                    "name": "read" | "edit" | "write" as name,
                    "action": str(raw),
                } if (
                    len(frame) == (6 if self._observe_turns else 5)
                    and len(ids) < (5 if installed is not None else MAX_FILE_CALLS)
                    and _CALL_ID.fullmatch(id_) is not None
                    and id_ not in ids
                    and _NONCE.fullmatch(operation) is not None
                    and operation not in operations
                ):
                    action = decode_strict_json(raw.encode(), MAX_COMMAND_BYTES, 3)
                    if not isinstance(action, dict):
                        raise BridgeRefused("protocol")
                    turn = frame.get("turn")
                    if self._observe_turns and (
                        not isinstance(turn, str) or _CALL_ID.fullmatch(turn) is None
                    ):
                        raise BridgeRefused("protocol")
                    call = FileRequest(
                        id_, name, action, turn if isinstance(turn, str) else None
                    )
                case _:
                    raise BridgeRefused("protocol")
            ids.add(id_)
            operations.add(operation)

            history.retain(frame)
            if installed is not None:
                installed.calling(name.capitalize(), id_)

            challenge, frame = await self._tool_exchange(
                challenge,
                operation,
                id_,
                "file_result",
                self._file_dispatch(files, call, history),
            )
            operations.add(challenge)
            if installed is not None:
                frame = await self._read_usage(challenge, frame)
        if installed is not None:
            return await self._prompt_terminal(frame)
        return await self._reply(frame, "terminal")

    def _file_dispatch(
        self, files: PiFileCalls, call: FileRequest, history: FileHistory
    ) -> Callable[[Callable[[], bool]], Awaitable[str]]:
        async def dispatch(current: Callable[[], bool]) -> str:
            result = await files.run(
                call, self._cutoff_ns, current, self._bind_tool_stop
            )
            history.retain({"id": call.id, **result})
            return canonical_bytes(result).decode()

        return dispatch

    async def _mcp_reply(self, challenge: str, witness: PiMcpWitnessCall) -> str:
        frame = await self._read(challenge)
        match frame:
            case {
                "kind": "mcp_call",
                "id": str(id_),
                "call": str(operation),
                "name": name,
                "action": "{}",
            } if (
                len(frame) == 5
                and name == MCP_WITNESS_TOOL
                and _CALL_ID.fullmatch(id_) is not None
                and _NONCE.fullmatch(operation) is not None
                and operation not in (challenge, self._nonce)
            ):
                call = McpWitnessRequest(id_, operation)
            case _:
                if frame.get("kind") == "failure":
                    await self._reply(frame, "terminal")
                raise BridgeRefused("protocol")

        async def run(current: Callable[[], bool]) -> str:
            result = await witness.run(
                call, self._cutoff_ns, current, self._bind_tool_stop
            )
            return canonical_bytes(result).decode()

        _, frame = await self._tool_exchange(
            challenge, call.challenge, call.id, "mcp_result", run
        )
        return await self._reply(frame, "terminal")

    async def _tool_exchange(
        self,
        challenge: str,
        operation: str,
        id_: str,
        kind: Literal["bash_result", "file_result", "mcp_result"],
        execute: Callable[[Callable[[], bool]], Awaitable[str]],
    ) -> tuple[str, JsonObject]:
        self._require_binding(False)
        self._remaining()
        receive = self._receive
        if receive is None:
            raise BridgeRefused("protocol")
        pending_position = self._read_bytes
        released: str | None = None
        peer = asyncio.create_task(self._read(lambda: released))

        def require_current() -> None:
            self._remaining()
            if receive.input_closed:
                raise BridgeRefused("closed")
            if receive.received != pending_position:
                raise BridgeRefused("protocol")
            if peer.done():
                peer.result()
                raise BridgeRefused("protocol")
            self._require_binding(False)

        def current() -> bool:
            try:
                require_current()
            except BridgeRefused:
                return False
            return True

        async def deliver(result: str) -> None:
            nonlocal released
            if (
                kind != "file_result"
                and self._installed is None
                and len(result.encode()) > MAX_RESULT_BYTES
            ):
                raise BridgeRefused("protocol")
            if self._installed is not None:
                self._installed.called(id_)
            await self._send(
                kind,
                require_current,
                challenge=challenge,
                call=operation,
                id=id_,
                result=result,
            )
            terminal_challenge = new_operation_id()
            await self._send("activate", require_current, challenge=terminal_challenge)
            if kind == "bash_result" or self._installed is not None:
                self._require_usage().advance()
            released = terminal_challenge

        async def run() -> str:
            return await execute(current)

        work = asyncio.create_task(run())
        operation_task: asyncio.Task[str] | asyncio.Task[None] = work
        try:
            await asyncio.wait((peer, work), return_when=asyncio.FIRST_COMPLETED)
            require_current()
            delivery = asyncio.create_task(deliver(work.result()))
            operation_task = delivery
            await asyncio.wait((peer, delivery), return_when=asyncio.FIRST_COMPLETED)
            if not delivery.done():
                require_current()
            delivery.result()
            frame = await peer
            self._remaining()
            if released is None:
                raise BridgeRefused("protocol")
            return released, frame
        except (ShellCallRefused, PolicyFileRefused, McpWitnessRefused):
            raise BridgeRefused("prompt") from None
        finally:
            if not released or not peer.done():
                self.revoke()
            for pending in (operation_task, peer):
                pending.cancel()
                await observed(cast(asyncio.Future[object], pending))

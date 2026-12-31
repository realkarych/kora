import asyncio
import math
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from pydantic import ValidationError

from kora.db.completion import complete
from kora.ir import transforms
from kora.ir.agent_workspace import CommandProfile, pinned_workspace
from kora.ir.json import JsonObject, JsonShapeError, parse_json_object
from kora.ir.node import ExecutionFailureReason
from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.models.first_agent import workspace_change
from kora.models.worker_claims import WorkerClaim
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal_closure import CodexClosure, PersonalClosure
from kora.plugins.vcs.git.personal import WorktreeError
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    ProcessOutput,
    new_operation_id,
)
from kora.protocols.time import SystemClock
from kora.runner.channels import ChannelError, ChannelFailure
from kora.runner.filesystem import (
    FilesystemError,
    open_local_directory,
    read_private_file,
)
from kora.runner.processes import GatedProcess, ProcessError, start_gated
from kora.standalone.feedback_report import MAX_INPUT_BYTES, ReportFailure
from kora.standalone.personal_repositories import PersonalRepositories

_REVISION = "101fdb0c74ea5bfd9345f09da5388765adfa7223076c9bb93eacc477aedce10c"
LEGACY_FEEDBACK_REVISION = (
    "01aaf8897496a9ee890cf6c852fb34a323759d1f2e7b7ea8fef6f2870f202b47"
)
_BUILTIN_REVISION = "183abbbbb7733355014dc5c33d4932e4bcd47b25c7f3fa6099047b018fce5414"
_MODULE = Path(__file__).with_name("feedback_report.py")
_MAX_SCRIPT_BYTES = 65536
_MAX_REPORT_BYTES = 256 * 1024


class ReportProcessError(Exception):
    def __init__(self, reason: ExecutionFailureReason | None = None) -> None:
        super().__init__()
        self.execution_reason = reason


_EVENT_REASONS = {
    ReportFailure.INVALID_TOPIC: ExecutionFailureReason.INVALID_TOPIC,
    ReportFailure.DUPLICATE_TOPIC: ExecutionFailureReason.INVALID_TOPIC,
    ReportFailure.UNKNOWN_MESSAGE_ID: ExecutionFailureReason.UNKNOWN_MESSAGE_ID,
    ReportFailure.DUPLICATE_MESSAGE_ID: ExecutionFailureReason.DUPLICATE_MESSAGE_ID,
    ReportFailure.MISSING_MESSAGE_ID: ExecutionFailureReason.MISSING_MESSAGE_ID,
    ReportFailure.UNKNOWN_CANDIDATE_ID: ExecutionFailureReason.UNKNOWN_CANDIDATE_ID,
    ReportFailure.DUPLICATE_CANDIDATE_ID: ExecutionFailureReason.DUPLICATE_CANDIDATE_ID,
}


class ReportInvalid(ReportProcessError):
    def __init__(
        self, failure: ReportFailure = ReportFailure.INVALID_REPORT_INPUT
    ) -> None:
        super().__init__(_EVENT_REASONS.get(failure))
        self.reason = failure.reason

    def __str__(self) -> str:
        return self.reason


def report_revision(*, builtin: bool = False) -> str:
    return _BUILTIN_REVISION if builtin else _REVISION


def report_launch(
    *,
    builtin: bool = False,
    marker: EnvironmentVariable | None = None,
    module_source: bytes | None = None,
) -> ProcessLaunch:
    module = Path(transforms.__file__) if builtin else _MODULE
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(module, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_SCRIPT_BYTES:
            raise ReportProcessError()
        script = stream.read(_MAX_SCRIPT_BYTES + 1)
    if sha256(script).hexdigest() != report_revision(builtin=builtin):
        raise ReportProcessError()
    code = (
        script.decode("ascii")
        if module_source is None
        else module_source.decode("utf-8")
    )
    mode = () if builtin or module_source is not None else ("--kora-worker",)
    return ProcessLaunch(
        executable=sys.executable,
        argv=(sys.executable, "-I", "-S", "-B", "-c", code, *mode),
        environment=() if marker is None else (marker,),
        working_directory_resource_id=new_operation_id(),
        stdin=None,
        stdout=None,
        stderr=None,
        domain=ProcessDomain.DETACHED,
    )


async def _exchange(
    gate: GatedProcess, payload: bytes, stop: asyncio.Event, module: bool
) -> bytes:
    await gate.prepare()
    if stop.is_set():
        raise ReportProcessError()
    await gate.acknowledge()
    reader, writer = gate.borrow_stdio()
    writer.write(payload)
    await writer.drain()
    writer.write_eof()
    if module:
        try:
            await reader.readexactly(_MAX_REPORT_BYTES + 1)
        except asyncio.IncompleteReadError as end:
            return end.partial
        raise ReportInvalid()
    if await reader.read(1):
        raise ReportProcessError()
    return b""


async def _settle(
    gate: GatedProcess, clock: SystemClock, closure: CodexClosure, interrupted: bool
) -> None:
    gate.close_gate()
    if gate.closed:
        raise ReportProcessError()
    cutoff = clock.monotonic_ns() + 5_000_000_000
    retirement = new_operation_id() if interrupted else None
    if not interrupted:
        try:
            await gate.settle(cutoff)
        except ChannelError as error:
            if error.reason != ChannelFailure.DEADLINE:
                raise
            retirement = new_operation_id()
    if retirement is not None:
        cutoff = clock.monotonic_ns() + 5_000_000_000
        gate.signal(signal.SIGKILL, cutoff)
        await gate.settle(cutoff)
    code = gate.release(cutoff)
    await asyncio.to_thread(closure.settled, gate, retirement, clock.now())
    if interrupted:
        return
    if retirement is not None:
        raise ReportProcessError()
    if code:
        try:
            failure = ReportFailure(code)
        except ValueError:
            raise ReportProcessError(ExecutionFailureReason.NONZERO_EXIT) from None
        raise ReportInvalid(failure)


async def _drive(
    gate: GatedProcess,
    clock: SystemClock,
    closure: CodexClosure,
    payload: bytes,
    deadline: float,
    stop: asyncio.Event,
    module: bool,
) -> bytes:
    finished = False
    try:
        registration = gate.registration
        if registration is None:
            raise ReportProcessError()
        await complete(asyncio.to_thread(closure.register, registration))
        if stop.is_set() or asyncio.get_running_loop().time() >= deadline:
            raise ReportProcessError()
        work = asyncio.create_task(_exchange(gate, payload, stop, module))
        stopping = asyncio.create_task(stop.wait())
        try:
            async with asyncio.timeout_at(deadline):
                await asyncio.wait(
                    (work, stopping), return_when=asyncio.FIRST_COMPLETED
                )
            if stop.is_set() or not work.done():
                raise ReportProcessError()
            output = work.result()
            finished = True
            return output
        finally:
            work.cancel()
            stopping.cancel()
            await complete(asyncio.gather(work, stopping, return_exceptions=True))
    finally:
        await complete(_settle(gate, clock, closure, not finished))


async def run_report(
    *,
    payload: bytes,
    deadline: float,
    stop: asyncio.Event,
    closure: CodexClosure,
    builtin: bool = False,
    marker: EnvironmentVariable | None = None,
    module_source: bytes | None = None,
) -> bytes:
    root = None
    gate = None
    clock = SystemClock()
    loop = asyncio.get_running_loop()
    try:
        try:
            if not isinstance(closure, PersonalClosure) or not closure.awaiting_launch:
                await complete(asyncio.to_thread(closure.reserve))
            if type(payload) is not bytes or not 0 < len(payload) <= MAX_INPUT_BYTES:
                raise ReportInvalid()
            if stop.is_set() or not math.isfinite(deadline) or deadline <= loop.time():
                raise ReportProcessError()
            launch = report_launch(
                builtin=builtin, marker=marker, module_source=module_source
            )
            root = Path(tempfile.mkdtemp(prefix="kora-report-")).resolve()
            with closing(open_local_directory(root)) as workspace:
                remaining = min(deadline - loop.time(), 10)
                if remaining <= 0 or stop.is_set():
                    raise ReportProcessError()
                cutoff = clock.monotonic_ns() + int(remaining * 1_000_000_000)
                closure.request_launch()
                gate = start_gated(
                    launch,
                    new_operation_id(),
                    workspace.descriptor,
                    cutoff,
                    clock,
                    stdio_limit=4096,
                )
                output = await _drive(
                    gate,
                    clock,
                    closure,
                    payload,
                    deadline,
                    stop,
                    module_source is not None,
                )
                if stop.is_set() or loop.time() >= deadline:
                    raise ReportProcessError()
                if module_source is not None:
                    return output
                return read_private_file(
                    workspace,
                    "report.json",
                    transforms.MAX_BYTES if builtin else _MAX_REPORT_BYTES,
                )
        finally:
            try:
                if closure.awaiting_launch:
                    await complete(asyncio.to_thread(closure.not_started, clock.now()))
            finally:
                if root is not None and (gate is None or gate.closed):
                    await complete(asyncio.to_thread(shutil.rmtree, root))
    except (OSError, FilesystemError, ChannelError, ProcessError, ValidationError):
        raise_safe(ReportProcessError())


class CommandTimeout(ReportProcessError):
    pass


class CommandTail:
    def __init__(self) -> None:
        self.buffer = bytearray()

    def append(self, data: bytes) -> None:
        self.buffer.extend(data)
        del self.buffer[:-32768]

    def text(self) -> str:
        text = self.buffer.decode("utf-8", "replace")
        for name, value in os.environ.items():
            if (
                value
                and len(value) >= 4
                and re.search("TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL|AUTH", name, re.I)
            ):
                text = text.replace(value, "[redacted]")
        text = re.sub(
            r"(?i)(?:bearer\s+|(?:password|secret|api[_-]?key|token|authorization)\s*[:=]\s*(?:(?:bearer|basic)\s+)?)\S+|(?:sk-|gh[pousr]_|github_pat_)[\w-]{8,}",
            "[redacted]",
            text,
        )
        return text.encode()[-32768:].decode("utf-8", "ignore")


async def _close_command(
    gate: GatedProcess, closure: CodexClosure, clock: SystemClock, interrupted: bool
) -> int:
    gate.close_gate()
    retirement = None
    if interrupted:
        retirement = new_operation_id()
        cutoff = clock.monotonic_ns() + 1_000_000_000
        gate.signal(signal.SIGTERM, cutoff)
        try:
            await gate.settle(cutoff)
        except ChannelError as error:
            if error.reason != ChannelFailure.DEADLINE:
                raise
            cutoff = clock.monotonic_ns() + 5_000_000_000
            gate.signal(signal.SIGKILL, cutoff)
            await gate.settle(cutoff)
    cutoff = clock.monotonic_ns() + 5_000_000_000
    await gate.drain(cutoff)
    code = gate.release(cutoff)
    await asyncio.to_thread(closure.settled, gate, retirement, clock.now())
    return code


async def _drive_command(
    gate: GatedProcess,
    closure: CodexClosure,
    clock: SystemClock,
    deadline: float,
    stop: asyncio.Event,
) -> None:
    finished = False
    try:
        if gate.registration is None:
            raise ReportProcessError()
        await complete(asyncio.to_thread(closure.register, gate.registration))
        async with asyncio.timeout_at(deadline):
            await gate.prepare()
            if stop.is_set():
                raise ReportProcessError()
            await gate.acknowledge()
            cutoff = clock.monotonic_ns() + int(
                max(0, deadline - asyncio.get_running_loop().time()) * 1_000_000_000
            )
            work = asyncio.create_task(gate.settle(cutoff))
            stopping = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    (work, stopping), return_when=asyncio.FIRST_COMPLETED
                )
                if stop.is_set() or not work.done():
                    raise ReportProcessError()
                work.result()
                finished = True
            finally:
                work.cancel()
                stopping.cancel()
                await complete(asyncio.gather(work, stopping, return_exceptions=True))
    except TimeoutError:
        raise CommandTimeout() from None
    except ChannelError as failure:
        if failure.reason == ChannelFailure.DEADLINE:
            raise CommandTimeout() from None
        raise
    finally:
        code = await complete(_close_command(gate, closure, clock, not finished))
    if code:
        raise ReportProcessError(ExecutionFailureReason.NONZERO_EXIT)


async def run_trusted(
    claim: WorkerClaim,
    profile: CommandProfile,
    inputs: dict[str, JsonObject],
    repositories: PersonalRepositories,
    deadline: float,
    stop: asyncio.Event,
    closure: CodexClosure,
    marker: EnvironmentVariable | None = None,
) -> tuple[bytes, int]:
    clock = SystemClock()
    loop = asyncio.get_running_loop()
    started = clock.monotonic_ns()
    try:
        try:
            if not isinstance(closure, PersonalClosure) or not closure.awaiting_launch:
                await complete(asyncio.to_thread(closure.reserve))
            project = pinned_workspace(claim.resolved_config)
            if project is None or claim.resolved_rev is None:
                raise WorktreeError()
            change, digest = workspace_change(claim.resolved_config, inputs)
            _, space = await repositories.prepare(
                replace(project, resolved_rev=claim.resolved_rev),
                claim.attempt_id,
                deadline=deadline,
                stop=stop,
                change=change,
                patch_sha256=digest,
            )
            env = (EnvironmentVariable(name="PATH", value=repositories.search_path),)
            if marker is not None:
                env = (*env, marker)
            exe = shutil.which(profile.argv[0], path=repositories.search_path)
            if not exe or not Path(exe).is_absolute():
                raise ReportProcessError()
            launch = ProcessLaunch(
                executable=exe,
                argv=(exe, *profile.argv[1:]),
                environment=env,
                working_directory_resource_id=new_operation_id(),
                stdin=None,
                stdout=ProcessOutput.CAPTURE,
                stderr=ProcessOutput.CAPTURE,
                domain=ProcessDomain.DETACHED,
            )
            stdout, stderr = CommandTail(), CommandTail()
            file = claim.resolved_config.get("output_file")
            with closing(open_local_directory(space.root)) as workspace:
                if isinstance(file, str) and os.path.lexists(space.root / file):
                    raise ReportInvalid()
                remaining = min(deadline - loop.time(), 10)
                if remaining <= 0 or stop.is_set():
                    raise ReportProcessError()
                closure.request_launch()
                gate = start_gated(
                    launch,
                    new_operation_id(),
                    workspace.descriptor,
                    clock.monotonic_ns() + int(remaining * 1e9),
                    clock,
                    stdout_sink=stdout.append,
                    stderr_sink=stderr.append,
                )
                await _drive_command(gate, closure, clock, deadline, stop)
                if loop.time() >= deadline:
                    raise CommandTimeout()
                if stop.is_set():
                    raise ReportProcessError()
                duration = (clock.monotonic_ns() - started) // 1_000_000
                value: JsonObject = {
                    "passed": True,
                    "exit_code": 0,
                    "timed_out": False,
                    "duration_ms": duration,
                    "repo": project.repo,
                    "base_commit": claim.resolved_rev,
                    "change_commit": change.commit if change else None,
                    "patch_sha256": digest,
                    "command_digest": profile.digest,
                    "stdout_tail": stdout.text(),
                    "stderr_tail": stderr.text(),
                }
                if isinstance(file, str):
                    with os.fdopen(
                        os.open(
                            file,
                            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                            dir_fd=workspace.descriptor,
                        ),
                        "rb",
                    ) as stream:
                        info = os.fstat(stream.fileno())
                        if (
                            not stat.S_ISREG(info.st_mode)
                            or info.st_nlink != 1
                            or info.st_size > _MAX_REPORT_BYTES
                        ):
                            raise ReportInvalid()
                        parsed = decode_strict_json(
                            stream.read(_MAX_REPORT_BYTES + 1), _MAX_REPORT_BYTES, 32
                        )
                    if not isinstance(parsed, dict):
                        raise ReportInvalid()
                    value["output"] = parse_json_object(
                        parsed, max_bytes=_MAX_REPORT_BYTES
                    )
                raw = canonical_bytes(value)
                if len(raw) > _MAX_REPORT_BYTES:
                    raise ReportInvalid()
                return raw, duration
        finally:
            if closure.awaiting_launch:
                await complete(asyncio.to_thread(closure.not_started, clock.now()))
    except WorktreeError:
        raise ReportProcessError(ExecutionFailureReason.WORKSPACE_UNAVAILABLE) from None
    except JsonShapeError:
        raise ReportInvalid() from None
    except (OSError, FilesystemError, ChannelError, ProcessError, ValidationError):
        raise_safe(ReportProcessError())

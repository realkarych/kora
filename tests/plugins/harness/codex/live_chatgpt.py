import asyncio
import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from itertools import count
from pathlib import Path

from kora.conformance.harness import ConformanceSink, Trace
from kora.plugins.harness.codex.app_server_errors import NativeErrorRefused
from kora.plugins.harness.codex.app_server_messages import MessageRefused
from kora.plugins.harness.codex.app_server_output import OutputRefused
from kora.plugins.harness.codex.app_server_rpc import AppServerRpc, RpcError
from kora.plugins.harness.codex.app_server_session import SessionRefused
from kora.plugins.harness.codex.app_server_startup import StartupError
from kora.plugins.harness.codex.app_server_tools import ToolRefused
from kora.plugins.harness.codex.app_server_turn import TurnError
from kora.plugins.harness.codex.app_server_usage import UsageError
from kora.plugins.harness.codex.chatgpt import (
    DISABLED_FEATURES,
    ChatGPTRefused,
    ChatGPTTurn,
    run_chatgpt_turn,
)
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.selected_startup import fields
from kora.plugins.harness.codex.usage_events import UsageEventRefused, UsageStamp
from kora.protocols.harness import UsageEvent
from kora.runner.identity import IdentityState, NativeIdentityReader

DARWIN_ARM64 = "0c74a23811249746933bfb63fa345d14486cd88f199701b600ea503466e27532"
MESSAGES = {
    "M1": "My box never arrived.",
    "M2": "I was charged twice.",
    "M3": "The package is late.",
    "M4": "Where is my delivery?",
}
CUSTOMERS = {"M1": "A", "M2": "C", "M3": "A", "M4": "B"}
EXPECTED = {"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "delivery"}


class CheckFailed(Exception):
    pass


def checked_report(turn: ChatGPTTurn, sink: ConformanceSink) -> dict[str, object]:
    output = turn.result.output
    if (
        turn.result.data.subtype != "codex_completed"
        or output is None
        or output.source != "result_text"
        or output.value != EXPECTED
    ):
        raise CheckFailed("classification_failed")
    counts = turn.tokens
    if (
        counts is None
        or turn.usage_gap
        or not sink.events
        or not isinstance(sink.events[-1], UsageEvent)
        or sink.events[-1].data.billing_class != "subscription"
        or sink.events[-1].data.output_tokens != counts.output_tokens
    ):
        raise CheckFailed("usage_unconfirmed")
    return {
        "codex": CODEX_VERSION,
        "model": turn.model,
        "billing_class": "subscription",
        "tokens": {
            "native_input": counts.native_input_tokens,
            "cache_read": counts.cached_input_tokens,
            "cache_write": counts.cache_creation_tokens,
            "output": counts.output_tokens,
            "reasoning": counts.reasoning_tokens,
        },
        "messages": output.value,
        "distinct_customers": {
            topic: len(
                {
                    CUSTOMERS[key]
                    for key, value in fields(output.value).items()
                    if value == topic
                }
            )
            for topic in ("delivery", "billing")
        },
    }


async def exercise(
    endpoint: socket.socket, home: Path, workspace: Path
) -> dict[str, object]:
    reader, writer = await asyncio.open_connection(sock=endpoint)
    try:
        clock = asyncio.get_running_loop().time
        rpc = AppServerRpc(
            reader,
            writer,
            clock=clock,
            next_request_id=count(1).__next__,
            max_frame_bytes=2**21,
            max_messages=2048,
        )
        sink = ConformanceSink(2048, Trace())
        stamps = count(1)

        def stamp() -> UsageStamp:
            n = next(stamps)
            return UsageStamp(f"subscription-{n}", n)

        turn = await run_chatgpt_turn(
            rpc,
            home=home,
            workspace=workspace,
            prompt="Classify each message by topic. " + json.dumps(MESSAGES),
            output_schema={
                "type": "object",
                "properties": {
                    key: {"type": "string", "enum": ["delivery", "billing"]}
                    for key in MESSAGES
                },
                "required": list(MESSAGES),
                "additionalProperties": False,
            },
            deadline=clock() + 90,
            sink=sink,
            source_time=lambda: datetime.now(UTC),
            next_usage_stamp=stamp,
            stop=asyncio.Event(),
        )
        return checked_report(turn, sink)
    finally:
        writer.transport.abort()
        await writer.wait_closed()


def command(executable: Path, root: Path) -> list[str]:
    options = [
        'model_provider="openai"',
        'web_search="disabled"',
        'sandbox_mode="read-only"',
        'approval_policy="on-request"',
        "project_doc_max_bytes=0",
        "include_environment_context=false",
        "include_apps_instructions=false",
        "skills.include_instructions=false",
        "skills.bundled.enabled=false",
        "analytics.enabled=false",
        'model_reasoning_effort="low"',
        "notify=[]",
        'history.persistence="none"',
        'shell_environment_policy.inherit="none"',
        "log_dir=" + json.dumps(str(root)),
    ]
    return [
        str(executable),
        "app-server",
        "--listen",
        "stdio://",
        "--strict-config",
        *(arg for value in options for arg in ("-c", value)),
        *(arg for feature in DISABLED_FEATURES for arg in ("--disable", feature)),
    ]


class ShutdownUnconfirmed(CheckFailed):
    pass


def group_quiet(reader: NativeIdentityReader, pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        group = reader.group(pid)
        if group.state == IdentityState.PRESENT and all(
            member.state == IdentityState.ABSENT
            or (member.process is not None and member.process.dead)
            for _, member in group.members
        ):
            return True
        time.sleep(0.01)
    return False


def finish(
    process: subprocess.Popen[bytes], reader: NativeIdentityReader, grace: float = 5
) -> None:
    if process.returncode is not None:
        raise ShutdownUnconfirmed("leader_already_reaped")
    try:
        forced = not group_quiet(reader, process.pid, grace)
        if forced:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                if not group_quiet(reader, process.pid, 1):
                    raise
        code = process.wait(timeout=5)
        if not group_quiet(reader, process.pid, 2):
            raise ShutdownUnconfirmed("group_unresolved")
    except (OSError, subprocess.TimeoutExpired):
        raise ShutdownUnconfirmed("shutdown_unconfirmed") from None
    if forced:
        raise CheckFailed("shutdown_timeout")
    if code:
        raise CheckFailed("server_failed")


def verified_copy(source: Path, root: Path) -> Path:
    target = root / "codex"
    expected_size = 294045600
    digest = hashlib.sha256()
    fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as binary, target.open("xb") as copied:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
            raise CheckFailed("binary_mismatch")
        remaining = expected_size
        while remaining:
            data = binary.read(min(remaining, 1 << 20))
            if not data:
                raise CheckFailed("binary_mismatch")
            digest.update(data)
            copied.write(data)
            remaining -= len(data)
        if binary.read(1) or digest.hexdigest() != DARWIN_ARM64:
            raise CheckFailed("binary_mismatch")
    target.chmod(0o500)
    return target


async def drive(
    argv: list[str], environment: dict[str, str], home: Path, workspace: Path
) -> dict[str, object]:
    reader = NativeIdentityReader()
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        parent, child = socket.socketpair()
        with parent, child:
            process = subprocess.Popen(
                argv,
                stdin=child.fileno(),
                stdout=child.fileno(),
                stderr=subprocess.DEVNULL,
                env=environment,
                cwd=workspace,
                start_new_session=True,
            )
            try:
                child.close()
                return await exercise(parent, home, workspace)
            finally:
                parent.close()
                finish(process, reader)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def run(executable: Path) -> dict[str, object]:
    if sys.platform != "darwin":
        raise CheckFailed("requires_macos")
    home = (Path.home() / ".codex").resolve(strict=True)
    root = Path(tempfile.mkdtemp(prefix="kora-codex-")).resolve()
    cleanup = True
    try:
        verified = verified_copy(executable, root)
        workspace = root / "workspace"
        workspace.mkdir()
        environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(root),
            "SHELL": "/bin/bash",
            "TMPDIR": str(root),
            "CODEX_HOME": str(home),
            "CODEX_SQLITE_HOME": str(root),
        }
        return asyncio.run(drive(command(verified, root), environment, home, workspace))
    except ShutdownUnconfirmed:
        cleanup = False
        raise
    finally:
        if cleanup:
            shutil.rmtree(root)


def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("Expected the path to the pinned macOS Codex executable.\n")
        return 2
    try:
        report = run(Path(sys.argv[1]).resolve(strict=True))
    except (
        ChatGPTRefused,
        NativeErrorRefused,
        MessageRefused,
        OutputRefused,
        RpcError,
        SessionRefused,
        StartupError,
        ToolRefused,
        TurnError,
        UsageError,
        UsageEventRefused,
    ) as error:
        sys.stderr.write(error.reason.value + "\n")
    except (KeyboardInterrupt, asyncio.CancelledError):
        sys.stderr.write("cancelled\n")
        return 130
    except CheckFailed as failure:
        sys.stderr.write(str(failure) + "\n")
    except (OSError, subprocess.SubprocessError):
        sys.stderr.write("codex_process_unavailable\n")
    else:
        sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

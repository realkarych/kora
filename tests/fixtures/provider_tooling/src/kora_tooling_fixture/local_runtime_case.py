import asyncio
import json
import os
import signal
import socket
import sys
from dataclasses import replace
from pathlib import Path

from kora.executor.digests import object_digest
from kora.ir.json import JsonObjectField
from kora.plugins.runtime.local.channel import AttachRequest, FrameType, read_delivery
from kora.plugins.runtime.local.completed import recorded_exited
from kora.plugins.runtime.local.runtime import LocalRuntime, LocalRuntimeConfiguration
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.lifetime import (
    ConformanceLifetime,
    ResourceKind,
    TemporaryTreeRegistration,
)
from kora.protocols.runtime import Workload
from kora.protocols.vcs import WorkspaceRef, WorkspaceTarget
from kora.runner.channels import BoundedChannel
from kora.runner.identity import NativeIdentityReader
from kora.runner.registry import Running

COMMAND = r"""
import errno, os, signal, socket, sys

for fd in (3, 4, 5):
    try:
        os.fstat(fd)
    except OSError as error:
        assert error.errno == errno.EBADF
    else:
        raise AssertionError(fd)
assert "KORA_LOCAL_CONFORMANCE_FD" not in os.environ
assert "KORA_LOCAL_CONFORMANCE_REGISTRY" not in os.environ
if sys.argv[2] == "resist-term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGUSR1, lambda *_: sys.exit(0))
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reporter:
    reporter.connect(sys.argv[1])
    reporter.sendall(str(os.getpid()).encode())
signal.pause()
"""


async def local_runtime_case(
    authority: ConformanceLifetime,
    registration: TemporaryTreeRegistration,
    root: Path,
    context: ProtocolContext,
    feedback: str,
    *,
    exit_fixture: bool,
) -> None:
    context = replace(context, attempt_id=None, request_digest=None)
    temporary = Path(feedback).resolve().parent
    command_ready = str(temporary / "command-ready")
    reaper = NativeIdentityReader()
    process = reaper.read(os.getpid()).process
    assert process is not None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ready:
        ready.bind(command_ready)
        ready.listen()
        ready.setblocking(False)
        async with asyncio.timeout(15):
            runtime = await LocalRuntime.open(
                LocalRuntimeConfiguration(state_root=str(root)),
                context,
                socket_directory=temporary / "sockets",
                conformance=(authority, registration),
            )
            try:
                request = JsonObjectField({"node": "owned-command"})
                workload = Workload(
                    attempt_id="owned-command",
                    execution_domain_id=runtime.execution_domain_id,
                    dispatcher_id="conformance",
                    execution_request=request,
                    execution_request_digest=object_digest(request),
                    kind="command",
                    resolved_config=JsonObjectField(
                        {
                            "cmd": [
                                sys.executable,
                                "-I",
                                "-c",
                                COMMAND,
                                command_ready,
                                "resist-term" if exit_fixture else "complete",
                            ],
                            "workspace": {"repo": "local"},
                        }
                    ),
                    workspace=WorkspaceTarget(root=str(root), host_path=str(root)),
                    checkout=WorkspaceRef(
                        attempt_id="owned-command",
                        root=str(root),
                        repo="local",
                        commit="c0ffee",
                        base_commit="c0ffee",
                        branch="conformance",
                    ),
                    publish=None,
                    plan_executor="runner",
                    env={},
                    secret_refs={},
                    harness_credentials={},
                    artifact_inputs={},
                    resources=(),
                    limits=JsonObjectField({}),
                    deadline=None,
                    session_spec=None,
                    dispatcher_process=process.identity,
                )
                handle = await runtime.submit(workload, context)
                await runtime.start(handle, context)
                entry = runtime.registry.entry(runtime.registry.key(handle.attempt_id))
                assert isinstance(entry, Running)
                loop = asyncio.get_running_loop()
                connection, _ = await loop.sock_accept(ready)
                with connection:
                    command_pid = int(await loop.sock_recv(connection, 64))
                command = reaper.read(command_pid).process
                assert command is not None
                assert command.parent_pid == entry.runner.pid
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reporter:
                    reporter.setblocking(False)
                    await loop.sock_connect(reporter, feedback)
                    evidence = {
                        "pid": entry.runner.pid,
                        "command_pid": command_pid,
                        "root": str(root),
                    }
                    await loop.sock_sendall(
                        reporter, json.dumps(evidence).encode() + b"\n"
                    )
                    assert await loop.sock_recv(reporter, 1) == b"a"
                if exit_fixture:
                    os.kill(os.getpid(), signal.SIGKILL)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as endpoint:
                    endpoint.setblocking(False)
                    await loop.sock_connect(endpoint, entry.socket_path)
                    channel = BoundedChannel(endpoint, context.clock)
                    try:
                        deadline = context.clock.monotonic_ns() + 5_000_000_000
                        attach = AttachRequest(
                            op="attach",
                            request_id="hold",
                            dispatcher_id=workload.dispatcher_id,
                        )
                        await channel.write_typed_frame(
                            FrameType.JSON, attach.model_dump_json().encode(), deadline
                        )
                        _, attached = await channel.read_typed_frame(
                            deadline, {FrameType.JSON.value: 4096}
                        )
                        read_delivery(attached, "hold", "attached")
                        os.kill(command_pid, signal.SIGUSR1)
                        while True:
                            try:
                                await runtime.quiescence(handle, context)
                            except KoraProtocolError as error:
                                if error.code != "workload_busy":
                                    raise
                            else:
                                break
                            await asyncio.sleep(0)
                        assert not recorded_exited(reaper, entry.runner)
                        assert any(
                            resource.kind is ResourceKind.LOCAL_RUNTIME_DOMAIN
                            and resource.live_owned_process_count == 1
                            for resource in await authority.observe(None)
                        )
                    finally:
                        channel.close()
                while not recorded_exited(reaper, entry.runner):
                    await asyncio.sleep(0)
                await runtime.release(handle, context)
            finally:
                await runtime.close()

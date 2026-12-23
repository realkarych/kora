import asyncio
import secrets
import signal
import sys
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from kora.conformance.capture import Capture, captured
from kora.executor.digests import sha256_digest
from kora.ir.json import JsonObjectField
from kora.ir.vcs_ref_json import canonical_bytes
from kora.observability import CATALOG, LoggingSettings
from kora.plugins.runtime.docker import (
    BindingState,
    DockerRuntime,
    DockerRuntimeConfiguration,
    EngineClient,
    build_labels,
    cgroup_v2_absent,
    validate_container_id,
)
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import EvidenceScope
from kora.protocols.identity import Handle
from kora.protocols.runtime import TransferItem, Workload
from kora.protocols.time import SystemClock
from kora.protocols.vcs import CheckoutPlan, WorkspaceTarget
from tests.plugins.runtime.docker.lifecycle import IMAGE, USER, require

COMPONENT = CATALOG.register_component("test.docker_transfer")
SOCKET = "/run/docker.sock"
WORK = """import json
from pathlib import Path
request = Path("/work/request.json")
payload = request.read_bytes()
Path("/work/result.json").write_bytes(payload)
Path("/work/stdout").write_bytes(b"out:echo " + payload)
Path("/work/stderr").write_bytes(b"err:" + payload)
if json.loads(payload)["tamper"]:
    request.chmod(0o600)
    request.write_bytes(b"!" + payload[1:])
    request.chmod(0o400)
"""


async def chunks(data: bytes) -> AsyncIterator[bytes]:
    yield data[:5]
    yield data[5:]


async def read(stream: AsyncIterator[bytes]) -> bytes:
    return b"".join([piece async for piece in stream])


async def refused(stream: AsyncIterator[bytes], code: str) -> None:
    try:
        await anext(stream, None)
    except KoraProtocolError as error:
        require(error.code == code, f"expected {code}, got {error.code}")
        return
    raise RuntimeError("unverified transfer accepted")


def discard_reservation(runtime: DockerRuntime, attempt: str) -> None:
    records = runtime.registry.find_by_attempt(
        attempt_id=attempt, execution_domain_id=runtime.execution_domain_id
    )
    if not records:
        return
    (record,) = records
    name = record.key.volume_name()
    volume = runtime.engine.inspect_volume(name)
    if volume is None:
        return
    labels = build_labels(
        domain=runtime.execution_domain_id,
        attempt=attempt,
        request_digest=record.key.request_digest,
        nonce=record.nonce,
    )
    require(
        record.state == BindingState.CREATING
        and record.container_id is None
        and record.volume_id == name
        and volume.get("Name") == name
        and volume.get("Labels") == labels
        and volume.get("Driver") == "local"
        and volume.get("Options") in (None, {}),
        "unverified reservation",
    )
    runtime.engine.remove_volume(name, force=False)
    require(runtime.engine.inspect_volume(name) is None, "reservation survived")


async def release(runtime: DockerRuntime, handle: Handle, ctx: ProtocolContext) -> None:
    container = validate_container_id(handle.data["container_id"])
    await runtime.release(handle, ctx)
    (record,) = runtime.registry.find_by_attempt(
        attempt_id=handle.attempt_id, execution_domain_id=runtime.execution_domain_id
    )
    require(
        record.state == BindingState.CLEANED
        and record.container_id == container
        and runtime.engine.inspect_container(container) is None
        and runtime.engine.inspect_volume(record.volume_id) is None,
        "incomplete cleanup",
    )
    await refused(runtime.transfer_out(handle, "result.json", ctx), "transfer_refused")
    await refused(runtime.read_log(handle, "stdout", 0, ctx), "transfer_refused")


async def exercise(runtime: DockerRuntime, diag: Capture, tamper: bool) -> None:
    attempt = secrets.token_hex(16)
    request = JsonObjectField({"probe": secrets.token_hex(16), "tamper": tamper})
    payload = canonical_bytes(request)
    digest = sha256_digest(payload)
    ctx = ProtocolContext(
        namespace_id="probe",
        run_id=attempt,
        attempt_id=attempt,
        logger=diag.diagnostics.logger(COMPONENT),
        secrets=None,
        secret_admission=None,
        request_digest=digest,
        deadline=None,
        clock=SystemClock(),
        activity=NoActivity(),
    )
    workload = Workload(
        attempt_id=attempt,
        execution_domain_id=runtime.execution_domain_id,
        dispatcher_id=attempt,
        execution_request=request,
        execution_request_digest=digest,
        kind="command",
        resolved_config=JsonObjectField({}),
        workspace=WorkspaceTarget(root="/work", host_path=None),
        checkout=CheckoutPlan(steps=(), required_tools=(), credentials={}, files=()),
        publish=None,
        plan_executor="worker_host",
        env={},
        secret_refs={},
        harness_credentials={},
        artifact_inputs={},
        resources=(),
        limits=JsonObjectField({}),
        deadline=None,
        session_spec=None,
        dispatcher_process=None,
    )
    item = TransferItem(
        kind="input", name="request.json", size=len(payload), sha256=digest
    )
    handle = None
    terminated = False
    try:
        handle = await runtime.submit(workload, ctx)
        container = validate_container_id(handle.data["container_id"])
        await runtime.transfer_in(handle, item, chunks(payload), ctx)
        require((await runtime.status(handle, ctx)).state == "queued", "early start")
        await runtime.start(handle, ctx)
        cgroup_root = Path(runtime.config.cgroup_root)
        async with asyncio.timeout(20):
            while True:
                status = await runtime.status(handle, ctx)
                if status.state == "exited" and cgroup_v2_absent(
                    container, cgroup_root
                ):
                    break
                require(status.state in ("running", "exited"), "candidate lost")
                await asyncio.sleep(0.05)
        require(status.exit_code == 0, "candidate failed")
        await refused(runtime.read_log(handle, "stdout", 0, ctx), "transfer_refused")
        evidence = await runtime.quiescence(handle, ctx)
        terminated = True
        require(
            evidence.scope == EvidenceScope.CONTAINER_CGROUP_V2
            and evidence.container is not None
            and evidence.container.container_id == container
            and evidence.container.cgroup_absent
            and not evidence.container.oom_killed,
            "termination unconfirmed",
        )
        result = runtime.transfer_out(handle, "result.json", ctx)
        stdout = runtime.read_log(handle, "stdout", 4, ctx)
        stderr = runtime.read_log(handle, "stderr", 0, ctx)
        if tamper:
            await refused(result, "integrity_error")
            await refused(stdout, "integrity_error")
            await refused(stderr, "integrity_error")
        else:
            require(await read(result) == payload, "result mismatch")
            require(await read(stdout) == b"echo " + payload, "stdout offset mismatch")
            require(await read(stderr) == b"err:" + payload, "stderr mismatch")
    finally:
        owned = handle if handle is not None else await runtime.lookup(attempt, ctx)
        if owned is None:
            discard_reservation(runtime, attempt)
        elif terminated:
            await release(runtime, owned, ctx)
        elif (await runtime.status(owned, ctx)).state == "queued":
            runtime.discard_unstarted(owned, ctx)
        else:
            await runtime.retire(attempt, timedelta(seconds=1), ctx)


async def main() -> None:
    require(
        sys.argv[1:] == [SOCKET]
        and sys.platform == "linux"
        and Path(SOCKET).is_socket()
        and Path("/sys/fs/cgroup/cgroup.controllers").is_file(),
        "pass /run/docker.sock on the Linux Engine host with cgroup v2",
    )
    engine = EngineClient(SOCKET)
    info = engine.info()
    require(
        info.get("OSType") == "linux"
        and info.get("Containers") == 0
        and info.get("CgroupVersion") == "2"
        and info.get("CgroupDriver") in ("cgroupfs", "systemd"),
        "use an empty disposable Linux Engine",
    )
    task = asyncio.current_task()
    if task is not None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    with (
        TemporaryDirectory(prefix="kora-transfer-") as state,
        captured(COMPONENT, LoggingSettings(), "probe", SystemClock().now) as diag,
    ):
        config = DockerRuntimeConfiguration(
            socket_path=SOCKET,
            state_root=state,
            execution_domain_id=secrets.token_hex(16),
            worker_id="probe",
            incarnation_id=secrets.token_hex(16),
            lease_epoch=1,
            image=f"python@{IMAGE}",
            user=USER,
            entrypoint=("/usr/local/bin/python3.11", "-I", "-c", WORK),
            pids_limit=8,
            memory_bytes=67_108_864,
        )
        runtime = DockerRuntime(config, engine=engine)
        await exercise(runtime, diag, tamper=False)
        await exercise(runtime, diag, tamper=True)
    sys.stdout.write(
        "Docker workspace transfer, tamper rejection and cleanup verified\n"
    )


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Generator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kora.conformance.capture import Capture, captured
from kora.ir.json import JsonObjectField
from kora.observability import LoggingSettings
from kora.plugins.runtime.docker import (
    DockerRuntime,
    DockerRuntimeConfiguration,
    EngineError,
)
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import Handle
from kora.protocols.runtime import TransferItem, Workload
from kora.protocols.time import SystemClock
from kora.protocols.vcs import CheckoutPlan, WorkspaceTarget
from tests.plugins.runtime.docker.memory_engine import InMemoryDockerEngine
from tests.plugins.runtime.docker.test_runtime import (
    CONTAINER_ID,
    IMAGE_DIGEST,
    IMAGE_REF,
    TEST_COMPONENT,
)

REQUEST = b'{"input":"private-sealed-value"}'
DIGEST = "sha256:" + hashlib.sha256(REQUEST).hexdigest()
ITEM = TransferItem(kind="input", name="request.json", size=len(REQUEST), sha256=DIGEST)
RESULT = b'{"observation":"private-output-value"}'
LOG = b"private-log-value\x00" + bytes(65_536)


async def pieces(payload: bytes = REQUEST) -> AsyncIterator[bytes]:
    yield payload[:3]
    yield payload[3:]


class TransferEngine(InMemoryDockerEngine):
    def __init__(self) -> None:
        super().__init__(
            images={IMAGE_REF: {"Id": IMAGE_DIGEST}},
            next_container_id=CONTAINER_ID,
            stop_exit_code=0,
        )
        self.files: dict[str, bytes] = {}
        self.after_get: Callable[[], None] | None = None
        self.after_put: Callable[[], None] | None = None

    def get_work_files(self, container_id: str, user: str) -> dict[str, bytes]:
        self.calls.append(("get", container_id))
        assert user == "65534:65534"
        files = self.files.copy()
        if self.after_get is not None:
            self.after_get()
        return files

    def put_request(self, container_id: str, payload: bytes, user: str) -> None:
        self.calls.append(("put", container_id))
        assert user == "65534:65534"
        self.files = {
            "request.json": payload,
            "result.json": b"",
            "stdout": b"",
            "stderr": b"",
        }
        if self.after_put is not None:
            self.after_put()


@pytest.fixture
def diagnostics() -> Generator[Capture]:
    now = datetime(2026, 12, 19, 21, 0, 10, tzinfo=UTC)
    with captured(TEST_COMPONENT, LoggingSettings(), "inst", lambda: now) as diag:
        yield diag
        records = json.dumps(diag.finish())
        assert "private-" not in records


async def candidate(
    tmp_path: Path, diag: Capture, *, finished: bool = False
) -> tuple[DockerRuntime, TransferEngine, Handle, ProtocolContext]:
    engine = TransferEngine()
    config = DockerRuntimeConfiguration(
        socket_path=str(tmp_path / "engine.sock"),
        state_root=str(tmp_path / "bindings"),
        execution_domain_id="docker-1",
        worker_id="worker-1",
        incarnation_id="inc-1",
        lease_epoch=1,
        image=IMAGE_REF,
        user="65534:65534",
        entrypoint=("/entrypoint",),
        pids_limit=16,
        memory_bytes=64 * 1024 * 1024,
        cgroup_root=str(tmp_path),
    )
    runtime = DockerRuntime(config, engine=engine)
    ctx = ProtocolContext(
        namespace_id="ns-1",
        run_id="run-1",
        attempt_id="attempt-1",
        logger=diag.diagnostics.logger(TEST_COMPONENT),
        secrets=None,
        secret_admission=None,
        request_digest=DIGEST,
        deadline=None,
        clock=SystemClock(),
        activity=NoActivity(),
    )
    workload = Workload(
        attempt_id="attempt-1",
        execution_domain_id=config.execution_domain_id,
        dispatcher_id="dispatcher-1",
        execution_request=JsonObjectField({"input": "private-sealed-value"}),
        execution_request_digest=DIGEST,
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
    handle = await runtime.submit(workload, ctx)
    if finished:
        await runtime.transfer_in(handle, ITEM, pieces(), ctx)
        await runtime.start(handle, ctx)
        engine.files.update({"result.json": RESULT, "stdout": LOG})
        engine.stop_container(CONTAINER_ID)
        await runtime.quiescence(handle, ctx)
    return runtime, engine, handle, ctx


@pytest.mark.asyncio
async def test_prepare_reads_back_and_replays_without_overwriting(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics)

    await runtime.transfer_in(handle, ITEM, pieces(), ctx)
    await runtime.transfer_in(handle, ITEM, pieces(), ctx)
    await runtime.start(handle, ctx)
    with pytest.raises(KoraProtocolError) as error:
        await runtime.transfer_in(handle, ITEM, pieces(), ctx)

    assert error.value.code == "transfer_refused"
    assert engine.files == {
        "request.json": REQUEST,
        "result.json": b"",
        "stdout": b"",
        "stderr": b"",
    }
    assert [call for call in engine.calls if call[0] in ("get", "put")] == [
        ("get", CONTAINER_ID),
        ("put", CONTAINER_ID),
        ("get", CONTAINER_ID),
        ("get", CONTAINER_ID),
        ("get", CONTAINER_ID),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("item", "payload", "code"),
    [
        (ITEM, REQUEST[:-1], "integrity_error"),
        (ITEM, REQUEST + b"x", "integrity_error"),
        (ITEM, b"!" + REQUEST[1:], "integrity_error"),
        (ITEM, b"", "transfer_refused"),
        (
            TransferItem(
                kind="script", name="request.json", size=len(REQUEST), sha256=DIGEST
            ),
            REQUEST,
            "transfer_refused",
        ),
        (
            TransferItem(kind="input", name="stdout", size=len(REQUEST), sha256=DIGEST),
            REQUEST,
            "transfer_refused",
        ),
        (
            TransferItem(
                kind="input", name="request.json", size=1_048_577, sha256=DIGEST
            ),
            REQUEST,
            "transfer_refused",
        ),
        (
            TransferItem(
                kind="input",
                name="request.json",
                size=len(REQUEST),
                sha256=IMAGE_DIGEST,
            ),
            REQUEST,
            "integrity_error",
        ),
    ],
)
async def test_unverified_request_never_reaches_the_volume(
    tmp_path: Path, diagnostics: Capture, item: TransferItem, payload: bytes, code: str
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics)

    with pytest.raises(KoraProtocolError) as error:
        await runtime.transfer_in(handle, item, pieces(payload), ctx)

    assert error.value.code == code
    assert not engine.files
    assert not any(op in ("get", "put") for op, _ in engine.calls)


@pytest.mark.asyncio
async def test_cancellation_releases_the_preparation_slot_without_upload(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics)
    pending = asyncio.Event()

    async def stalled() -> AsyncIterator[bytes]:
        yield REQUEST
        pending.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(runtime.transfer_in(handle, ITEM, stalled(), ctx))
    await pending.wait()
    with pytest.raises(KoraProtocolError) as error:
        await runtime.start(handle, ctx)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await runtime.transfer_in(handle, ITEM, pieces(), ctx)

    assert error.value.code == "workload_busy"
    assert error.value.retryable
    assert engine.calls.count(("put", CONTAINER_ID)) == 1
    assert ("start_container", CONTAINER_ID) not in engine.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", ["occupied", "readback", "start"])
async def test_dirty_volume_never_overwritten_or_started(
    tmp_path: Path, diagnostics: Capture, moment: str
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics)

    def damage() -> None:
        engine.files["request.json"] = b"!" + REQUEST[1:]

    if moment == "occupied":
        damage()
    elif moment == "readback":
        engine.after_put = damage

    if moment == "start":
        await runtime.transfer_in(handle, ITEM, pieces(), ctx)
        damage()
    else:
        with pytest.raises(KoraProtocolError) as error:
            await runtime.transfer_in(handle, ITEM, pieces(), ctx)
        assert error.value.code == (
            "workload_conflict" if moment == "occupied" else "integrity_error"
        )
    with pytest.raises(KoraProtocolError) as refusal:
        await runtime.start(handle, ctx)

    assert refusal.value.code == "integrity_error"
    assert engine.calls.count(("put", CONTAINER_ID)) == (
        0 if moment == "occupied" else 1
    )
    assert ("start_container", CONTAINER_ID) not in engine.calls


@pytest.mark.asyncio
async def test_read_verified_result_and_log_slices_until_release(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics, finished=True)

    result = [part async for part in runtime.transfer_out(handle, "result.json", ctx)]
    stdout = [part async for part in runtime.read_log(handle, "stdout", 3, ctx)]
    stderr = [part async for part in runtime.read_log(handle, "stderr", 0, ctx)]
    eof = [part async for part in runtime.read_log(handle, "stdout", len(LOG), ctx)]
    stream = runtime.read_log(handle, "stdout", 0, ctx)
    first = await anext(stream)
    await runtime.release(handle, ctx)
    with pytest.raises(KoraProtocolError) as released:
        await anext(stream)
    with pytest.raises(KoraProtocolError) as late:
        await anext(runtime.transfer_out(handle, "result.json", ctx))

    assert result == [RESULT]
    assert stdout == [LOG[3:65_539], LOG[65_539:]]
    assert stderr == eof == []
    assert first == LOG[:65_536]
    assert released.value.code == "binding_mismatch"
    assert late.value.code == "transfer_refused"
    assert not engine.volumes
    assert not engine.containers


@pytest.mark.asyncio
async def test_exited_state_alone_cannot_enable_reads(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics)
    await runtime.transfer_in(handle, ITEM, pieces(), ctx)
    await runtime.start(handle, ctx)
    engine.stop_container(CONTAINER_ID)
    engine.calls.clear()

    with pytest.raises(KoraProtocolError) as result:
        await anext(runtime.transfer_out(handle, "result.json", ctx))
    with pytest.raises(KoraProtocolError) as log:
        await anext(runtime.read_log(handle, "stderr", 0, ctx))

    assert result.value.code == log.value.code == "transfer_refused"
    assert not engine.calls


@pytest.mark.asyncio
async def test_no_path_aliases_cross_channel_reads_or_invalid_offsets(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics, finished=True)
    engine.calls.clear()
    names = ["../result.json", "request.json", "stdout", "stderr", "/work/result.json"]
    streams = [runtime.transfer_out(handle, name, ctx) for name in names]
    streams.extend(
        runtime.read_log(handle, "stdout", n, ctx) for n in (-1, True, 67_108_865)
    )

    for stream in streams:
        with pytest.raises(KoraProtocolError, match="transfer_refused"):
            await anext(stream)
    invalid_calls = engine.calls.copy()
    with pytest.raises(KoraProtocolError) as past_end:
        await anext(runtime.read_log(handle, "stdout", len(LOG) + 1, ctx))

    assert not invalid_calls
    assert past_end.value.code == "transfer_refused"
    assert engine.calls.count(("get", CONTAINER_ID)) == 2


@pytest.mark.asyncio
async def test_log_offset_cannot_hide_a_changed_prefix_after_first_read(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics, finished=True)
    await anext(runtime.transfer_out(handle, "result.json", ctx))
    engine.files["stdout"] = b"!" + LOG[1:]

    with pytest.raises(KoraProtocolError) as error:
        await anext(runtime.read_log(handle, "stdout", 1, ctx))

    assert error.value.code == "integrity_error"


@pytest.mark.asyncio
async def test_ambiguous_put_is_not_retried_and_replay_verifies_bytes(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics)

    def fail() -> None:
        raise EngineError("timeout", endpoint="private-transport-detail")

    engine.after_put = fail

    with pytest.raises(KoraProtocolError) as error:
        await runtime.transfer_in(handle, ITEM, pieces(), ctx)
    await runtime.transfer_in(handle, ITEM, pieces(), ctx)

    assert error.value.code == "timeout"
    assert error.value.retryable
    assert "private-" not in str(error.value)
    assert engine.calls.count(("put", CONTAINER_ID)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("after_put", [False, True])
async def test_detect_a_racing_start_on_both_sides_of_upload(
    tmp_path: Path, diagnostics: Capture, after_put: bool
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics)

    def start() -> None:
        engine.start_container(CONTAINER_ID)

    if after_put:
        engine.after_put = start
    else:
        engine.after_get = start

    with pytest.raises(KoraProtocolError) as error:
        await runtime.transfer_in(handle, ITEM, pieces(), ctx)

    assert error.value.code == "invalid_state"
    assert engine.calls.count(("put", CONTAINER_ID)) == int(after_put)
    assert engine.calls.count(("get", CONTAINER_ID)) == 1


@pytest.mark.asyncio
async def test_first_read_checks_the_bytes_against_the_workspace_seal(
    tmp_path: Path, diagnostics: Capture
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics, finished=True)

    def overwrite() -> None:
        engine.files["result.json"] = b"!" + RESULT[1:]

    engine.after_get = overwrite

    with pytest.raises(KoraProtocolError) as error:
        await anext(runtime.transfer_out(handle, "result.json", ctx))

    assert error.value.code == "integrity_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "request", "worker", "context", "digest"])
async def test_invalid_workspace_or_authority_never_returns_a_result(
    tmp_path: Path, diagnostics: Capture, fault: str
) -> None:
    runtime, engine, handle, ctx = await candidate(tmp_path, diagnostics, finished=True)
    if fault == "missing":
        del engine.files["stderr"]
    elif fault == "request":
        engine.files["request.json"] = b"!" + REQUEST[1:]
    elif fault == "worker":
        config = DockerRuntimeConfiguration.model_validate(
            {**runtime.config.model_dump(), "worker_id": "another-worker"}
        )
        runtime = DockerRuntime(config, engine=engine)
    elif fault == "context":
        ctx = replace(ctx, attempt_id="another-attempt")
    else:
        ctx = replace(ctx, request_digest=IMAGE_DIGEST)
    engine.calls.clear()

    with pytest.raises(KoraProtocolError) as error:
        await anext(runtime.transfer_out(handle, "result.json", ctx))

    if fault in ("worker", "context", "digest"):
        assert error.value.code == "binding_mismatch"
        assert not engine.calls
    else:
        assert error.value.code == (
            "integrity_error" if fault == "request" else "transfer_refused"
        )

from base64 import b64encode
from dataclasses import replace
from hashlib import sha256

import httpx
import pytest
from sqlalchemy import func, select, update

from kora.conformance.capture import Capture
from kora.db.tables import artifact_version, attempt, attempt_trace, usage_record
from kora.ir.json import JsonObject, parse_json_object
from kora.models.team_http_worker import WorkerAgentSealRequest
from kora.protocols.attempt_trace import TRACE_VERSION, TraceWriter
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_team_docker_admission import DockerRun, docker_run
from tests.team_authorization.test_team_worker import case

__all__ = [
    "api_capture",
    "case",
    "client",
    "docker_run",
    "preparer",
    "signer",
    "storage_dir",
]

CANDIDATE = b"private-unparsed-answer"


def evidence(fault: str = "") -> JsonObject:
    writer = TraceWriter()
    writer.append("assistant", "candidate", (CANDIDATE,))
    data = writer.finish().payload
    if fault == "secret":
        data = data.replace(CANDIDATE, b"Bearer " + b"x" * (len(CANDIDATE) - 7))
    if fault == "oversized":
        data += bytes(262144)
    return {
        "attempt_trace_version": TRACE_VERSION,
        "attempt_trace": {
            "format_version": TRACE_VERSION,
            "payload_base64": b64encode(data).decode(),
            "digest": sha256(data).hexdigest(),
        },
        "error_class": "artifact_invalid",
    }


def offer(run: DockerRun) -> DockerRun:
    binding = WorkerAgentSealRequest.model_validate(
        {**run.binding.model_dump(), "attempt_trace_version": TRACE_VERSION}
    )
    return replace(run, binding=binding)


@pytest.mark.asyncio
async def test_stale_or_unclosed_failure_cannot_publish(docker_run: DockerRun) -> None:
    run = offer(docker_run)
    sealed = await run.seal()
    await run.result()
    path = run.path + f"/attempts/att_{run.claim.attempt_id}/trace?view=raw_output"
    database = run.case.service.database
    denied: list[httpx.Response] = []

    premature = await run.complete(**evidence())
    closed = await run.heartbeat(run.closure())
    for key, value in (
        ("lease_epoch", run.claim.lease_epoch + 1),
        ("incarnation_id", "other"),
        ("dispatcher_id", "other"),
        ("execution_domain_id", "other"),
        ("request_digest", "0" * 64),
    ):
        denied.append(await run.complete(**{**evidence(), key: value}))
    async with database.read_snapshot() as reader:
        pending = await reader.scalar(select(attempt.c.status))
        trace = await reader.scalar(select(attempt_trace.c.attempt_id))
    completed = await run.complete(**evidence())
    saved = await run.browser.get(path, headers=run.viewer)
    replay = await run.complete(**evidence())

    assert sealed.status_code == 200
    assert sealed.json()["attempt_trace_version"] == TRACE_VERSION
    assert premature.status_code == 409
    assert closed.status_code == 200
    assert all(item.status_code in (403, 404, 409) for item in denied)
    assert pending == "claimed"
    assert trace is None
    assert completed.status_code == 200
    assert completed.json()["outcome"] == "failed"
    assert saved.status_code == 200
    assert saved.json()["content_chunk"] == CANDIDATE.decode()
    assert replay.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["legacy", "secret", "oversized", "image", "revoked", "termination"]
)
async def test_failure_drops_untrusted_evidence_but_settles_usage(
    docker_run: DockerRun, api_capture: Capture, fault: str
) -> None:
    run = docker_run if fault == "legacy" else offer(docker_run)
    database = run.case.service.database
    sealed = await run.seal()
    await run.result()
    closed = await run.heartbeat(run.closure(terminated=fault == "termination"))
    if fault == "image":
        async with database.transaction() as writer:
            recovery = parse_json_object(
                await writer.scalar(select(attempt.c.recovery))
            )
            child(recovery, "worker", "normal_completion", "container")[
                "image_digest"
            ] = "sha256:" + "f" * 64
            await writer.execute(update(attempt).values(recovery=recovery))
    if fault == "revoked":
        await run.case.enable(run.graph_id, False)

    completed = await run.complete(**evidence(fault))
    async with database.read_snapshot() as reader:
        status = await reader.scalar(select(attempt.c.status))
        retained = await reader.scalar(select(attempt_trace.c.attempt_id))
        outputs = await reader.scalar(
            select(func.count()).select_from(artifact_version)
        )
        usage = await reader.scalar(select(func.count()).select_from(usage_record))

    assert sealed.status_code == closed.status_code == 200
    assert ("attempt_trace_version" in sealed.json()) == (fault != "legacy")
    assert completed.status_code == 200
    assert completed.json()["outcome"] == status == "failed"
    assert retained is None
    assert outputs == 0
    assert usage == 1
    assert CANDIDATE not in api_capture.reader.data
    assert b"Bearer xxxxxxxxx" not in api_capture.reader.data

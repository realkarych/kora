from base64 import b64encode
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

import httpx
import pytest
from sqlalchemy import func, select, update

from kora.conformance.capture import Capture
from kora.db.tables import artifact_version, attempt, attempt_trace, usage_record
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.team_http_worker import WorkerAgentSealRequest
from kora.protocols.attempt_trace import TRACE_VERSION, TraceWriter
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.engine.claim_support import read_claim_state, state
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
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


def evidence(fault: str = "", *, result: JsonObject | None = None) -> JsonObject:
    writer = TraceWriter()
    candidate = (
        CANDIDATE
        if result is None
        else canonical_bytes(parse_json_object(result["summary"]))
    )
    writer.append("assistant", "candidate", (candidate,))
    data = writer.finish().payload
    if fault == "secret":
        data = data.replace(CANDIDATE, b"Bearer " + b"x" * (len(CANDIDATE) - 7))
    if fault == "oversized":
        data += bytes(262144)
    report: JsonObject = {
        "attempt_trace_version": TRACE_VERSION,
        "attempt_trace": {
            "format_version": TRACE_VERSION,
            "payload_base64": b64encode(data).decode(),
            "digest": sha256(data).hexdigest(),
        },
    }
    if result is None:
        report["error_class"] = "artifact_invalid"
    else:
        report["result"] = result
    return report


def offer(run: DockerRun) -> DockerRun:
    binding = WorkerAgentSealRequest.model_validate(
        {**run.binding.model_dump(), "attempt_trace_version": TRACE_VERSION}
    )
    return replace(run, binding=binding)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "succeeded"])
async def test_delayed_completion_cannot_supersede_docker_recovery(
    docker_run: DockerRun, outcome: str
) -> None:
    run = offer(docker_run)
    database = run.case.service.database
    sealed = await run.seal()
    assert sealed.status_code == 200
    assert sealed.json()["attempt_trace_version"] == TRACE_VERSION
    result, usage = await run.prepare_result()
    if outcome == "succeeded":
        accepted = await run.report_usage(usage)
        assert accepted.status_code == 200, accepted.text
    closure = run.closure()
    closed = await run.heartbeat(closure)
    assert closed.status_code == 200
    assert "report_result" in closed.json()["permitted_actions"]
    delayed = evidence(result=result if outcome == "succeeded" else None)
    recovered = await run.reclaim_after_expiry()
    claim = recovered.claim
    assert claim.attempt_id == run.claim.attempt_id
    assert run.claim.lease_epoch == 1
    assert claim.lease_epoch == 2
    assert claim.dispatcher_id != run.claim.dispatcher_id
    assert claim.mode == "recover"
    assert claim.permitted_actions == ("observe", "retire")
    clock = run.case.service.clock
    assert isinstance(clock, AuthorityClock)
    clock.moment += timedelta(seconds=1)
    async with database.read_snapshot() as reader:
        before = await read_claim_state(reader)
        prior_usage = (await reader.execute(select(usage_record))).one_or_none()

    refused = await run.complete(**delayed)
    late_usage = await run.report_usage(usage)
    after = await state(database)
    available, reserved = await recovered.capacity()
    retired = await recovered.retire(closure)
    reusable, retained = await recovered.capacity()
    forbidden = await recovered.complete(**delayed)
    async with database.read_snapshot() as reader:
        final = await read_claim_state(reader)
        trace = await reader.scalar(select(attempt_trace.c.attempt_id))
        output = await reader.scalar(select(artifact_version.c.id))
        charged = (await reader.execute(select(usage_record))).one_or_none()

    for response in (refused, late_usage):
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "API008"
    assert after == before
    (saved,) = after["attempt"]
    assert saved["lease_owner"] == claim.current_grant.worker_id
    assert saved["lease_epoch"] == claim.lease_epoch
    assert saved["lease_until"] == claim.lease_until
    assert saved["current_dispatcher_open"] is True
    assert saved["recovery_required"] is True
    assert saved["status"] == "claimed"
    assert not available
    assert reserved.global_attempts == reserved.run_attempts == 1
    assert retired.status_code == 200, retired.text
    assert retired.json()["grant_history_verified"] == claim.grant_history.model_dump(
        mode="json"
    )
    assert "report_result" not in retired.json()["permitted_actions"]
    assert forbidden.status_code == 409, forbidden.text
    assert forbidden.json()["error"]["code"] == "API002"
    assert reusable
    assert retained == reserved
    (outstanding,) = final["attempt"]
    assert outstanding["status"] == "claimed"
    assert outstanding["recovery_required"] is True
    assert outstanding["current_dispatcher_open"] is False
    assert not {"attempt.failed", "attempt.succeeded"} & {
        item["kind"] for item in final["event"]
    }
    assert trace is None
    assert output is None
    assert charged == prior_usage
    if outcome == "succeeded":
        assert charged is not None
        assert charged.dispatcher_id == run.claim.dispatcher_id
        assert saved["usage_coverage"] == usage.coverage.model_dump(mode="json")
    else:
        assert charged is None
        assert saved["usage_coverage"] is None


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

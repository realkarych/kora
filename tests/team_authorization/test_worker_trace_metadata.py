from base64 import b64encode

import pytest
from sqlalchemy import update

from kora.db.tables import attempt_trace
from kora.protocols.attempt_trace import (
    DEFAULT_MAX_TRACE_BYTES,
    TRACE_VERSION,
    TraceWriter,
)
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_team_docker_admission import DockerRun, docker_run
from tests.team_authorization.test_team_worker import case
from tests.team_authorization.test_worker_trace_authority import offer

__all__ = [
    "api_capture",
    "case",
    "client",
    "docker_run",
    "preparer",
    "signer",
    "storage_dir",
]


async def publish(run: DockerRun, writer: TraceWriter) -> str:
    trace = writer.finish()
    sealed = await run.seal()
    await run.result()
    closed = await run.heartbeat(run.closure())
    completed = await run.complete(
        error_class="artifact_invalid",
        attempt_trace={
            "format_version": TRACE_VERSION,
            "payload_base64": b64encode(trace.payload).decode(),
            "digest": trace.digest,
        },
    )
    assert sealed.status_code == closed.status_code == completed.status_code == 200
    return run.path + f"/attempts/att_{run.claim.attempt_id}/trace"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [("turn_count", 1), ("candidate_count", 2), ("source_bytes", 99)],
)
async def test_corrupt_counts_cannot_project_commentary_as_a_candidate(
    docker_run: DockerRun, field: str, value: int
) -> None:
    run = offer(docker_run)
    writer = TraceWriter()
    writer.append("user", "message", [b"question"])
    writer.append("assistant", "message", [b"private-commentary"])
    writer.append("assistant", "candidate", [b"{}"])
    path = await publish(run, writer)
    before = await run.browser.get(path + "?view=raw_output", headers=run.viewer)

    async with run.case.service.database.transaction() as connection:
        await connection.execute(
            update(attempt_trace)
            .where(attempt_trace.c.attempt_id == run.claim.attempt_id)
            .values({field: value})
        )
    pages = [
        await run.browser.get(path + "?view=" + view, headers=run.viewer)
        for view in ("raw_output", "turns")
    ]

    assert before.status_code == 200
    assert before.json()["content_chunk"] == "{}"
    for page in pages:
        assert page.status_code == 503
        assert page.json()["error"]["code"] == "API011"
        assert page.headers["cache-control"] == "no-store"
        assert "private-commentary" not in page.text


@pytest.mark.asyncio
async def test_dropped_candidate_never_reduces_observed_raw_size(
    docker_run: DockerRun,
) -> None:
    run = offer(docker_run)
    writer = TraceWriter()
    writer.append("assistant", "candidate", [b"a" * DEFAULT_MAX_TRACE_BYTES])
    writer.append("assistant", "candidate", [b"b" * 128])
    path = await publish(run, writer)

    outline = await run.browser.get(path, headers=run.viewer)
    sections = outline.json()["sections"]

    assert outline.status_code == 200
    assert sections["turns"]["source_bytes"] == DEFAULT_MAX_TRACE_BYTES + 128
    assert sections["raw_output"]["availability"] == "truncated"
    assert sections["raw_output"]["retained_bytes"] < DEFAULT_MAX_TRACE_BYTES
    assert sections["raw_output"]["source_bytes"] is None

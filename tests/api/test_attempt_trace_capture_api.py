import asyncio
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import Connection, event, func, select
from sqlalchemy.exc import SQLAlchemyError

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.tables import artifact_version, attempt_trace, usage_record
from kora.models.attempt_trace import (
    AttemptTraceOutlineResponse,
    AttemptTracePromptResponse,
    AttemptTraceRawOutputResponse,
    AttemptTraceTurnsResponse,
)
from kora.models.worker_claims import WorkerClaim
from kora.protocols.common import ProtocolContext
from kora.protocols.storage_models import ContentRef
from kora.standalone.agent_artifacts import AgentArtifacts
from tests.api.personal_dag_support import (
    api_capture,
    preparer,
    running_scenario,
    storage_dir,
)
from tests.api.personal_wave2_support import SINGLE_RETRY
from tests.api.test_attempt_trace_api import AGENT, trace_path
from tests.api.test_attempt_trace_retries import RejectedRetry
from tests.db.closing import WriterCutoffLoop

__all__ = ["api_capture", "preparer", "storage_dir"]


MAX_CANDIDATE_PAGES = 8


async def candidate_text(
    client: KoraClient,
    run_id: str,
    attempt_id: str,
    view: Literal["raw_output", "turns"],
) -> str:
    cursor = None
    text = ""
    for _ in range(MAX_CANDIDATE_PAGES):
        page = (
            await client.attempt_trace(
                "default",
                run_id,
                attempt_id,
                view=view,
                limit=1 if view == "turns" else None,
                max_bytes=1024,
                cursor=cursor,
            )
        ).response
        if view == "raw_output":
            assert isinstance(page, AttemptTraceRawOutputResponse)
            assert page.offset_bytes == len(text.encode())
            assert page.candidate_index == 0
            text += page.content_chunk
        else:
            assert isinstance(page, AttemptTraceTurnsResponse)
            (turn,) = page.turns
            if turn.kind == "candidate":
                text += turn.text
        cursor = page.next_cursor
        if cursor is None:
            return text
    raise AssertionError(f"{view} pagination did not finish")


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize("suffix", ["}", ""])
async def test_rejected_candidate_and_retry_have_separate_evidence(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi", "claude"],
    suffix: str,
) -> None:
    flow = RejectedRetry(storage_dir, api_capture, preparer, {}, harness=harness)
    flow.rejected = ' {"private_marker":"' + "🚀" * 520 + '"' + suffix
    source = SINGLE_RETRY.replace(
        "harness=Harness.CODEX", f"harness=Harness.{harness.upper()}"
    )
    async with flow.serve(source) as (client, database):
        states = await flow.finished(database)
        cost = (await client.get_run_cost("default", flow.run_id)).response
        attempts = sorted(cost.nodes[0].attempts, key=lambda item: item.number)
        candidates: list[str] = []
        messages: list[str] = []
        outlines: list[AttemptTraceOutlineResponse] = []

        for item in attempts:
            identity = item.attempt_id
            outline = (
                await client.attempt_trace("default", flow.run_id, identity)
            ).response
            assert isinstance(outline, AttemptTraceOutlineResponse)
            outlines.append(outline)
            prompt = (
                await client.attempt_trace(
                    "default", flow.run_id, identity, view="prompt"
                )
            ).response
            assert isinstance(prompt, AttemptTracePromptResponse)
            assert prompt.prompt_chunk.startswith("b")
            assert prompt.schema_digest == outline.schema_digest
            assert outline.spans[0].duration_ms is not None
            candidates.append(
                await candidate_text(client, flow.run_id, identity, "raw_output")
            )
            messages.append(
                await candidate_text(client, flow.run_id, identity, "turns")
            )
        async with database.read_snapshot() as reader:
            metadata = (await reader.execute(select(attempt_trace))).all()
            artifacts = (
                await reader.execute(
                    select(artifact_version.c.attempt_id, artifact_version.c.type_name)
                )
            ).all()

    assert states == {"b": ("succeeded", 2)}
    assert cost.cost.usd_estimate is None
    if harness == "claude":
        (model,) = cost.cost.models
        assert model.billing_classes == ("subscription",)
        totals = cost.token_totals
        assert (
            totals.input_tokens,
            totals.cached_input_tokens,
            totals.cache_creation_tokens,
            totals.output_tokens,
            totals.reasoning_tokens,
        ) == (100, 40, 60, 20, 4)
    assert candidates == messages == [flow.rejected, '{"text":"accepted"}']
    assert outlines[0].validation_diagnosis is not None
    assert outlines[0].validation_diagnosis.stage == ("schema" if suffix else "parse")
    assert outlines[1].next_recommended_view == "raw_output"
    calls = 1 if harness == "claude" else 0
    assert all(item.turn_count and item.tool_call_count == calls for item in outlines)
    assert len(metadata) == 2
    assert "private_marker" not in str(metadata)
    assert {item.attempt_id for item in artifacts} == {attempts[1].attempt_id[4:]}
    assert sorted(item.type_name for item in artifacts) == [
        "AgentSession",
        "StructuredOutput",
    ]
    assert b"private_marker" not in api_capture.reader.data


@pytest.mark.parametrize(("delay", "expected"), [(3, "present"), (10, "unavailable")])
def test_personal_trace_storage_respects_worker_budget_on_validation_failure(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    delay: int,
    expected: str,
) -> None:
    loop = WriterCutoffLoop()
    staged: list[str] = []

    class Delayed(AgentArtifacts):
        async def save_trace(
            self, ctx: ProtocolContext, claim: WorkerClaim, payload: bytes
        ) -> ContentRef:
            staged.append(claim.attempt_id)
            loop.advance_to(loop.time() + delay)
            return await super().save_trace(ctx, claim, payload)

    async def exercise() -> AttemptTraceOutlineResponse:
        async with running_scenario(
            storage_dir, api_capture, preparer, storage=Delayed
        ) as flow:
            await flow.execute(
                AGENT, {"input": "test"}, {"triage": {"groups": [{}]}}, fails=True
            )
            identity = (await trace_path(flow, "triage")).split("/")[-2]
            outline = (
                await flow.client.attempt_trace("default", flow.run_id, identity)
            ).response
            assert isinstance(outline, AttemptTraceOutlineResponse)
            return outline

    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        outline = runner.run(exercise())

    assert staged == [outline.attempt_id[4:]]
    assert outline.status == "failed"
    assert outline.validation_diagnosis is not None
    assert outline.validation_diagnosis.rule == "required"
    assert outline.sections["prompt"].availability == "present"
    assert outline.sections["validation"].availability == "present"
    assert outline.sections["raw_output"].availability == expected
    assert outline.sections["turns"].availability == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [True, False])
async def test_trace_storage_refusal_never_changes_settlement(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer, failure: bool
) -> None:
    staged: list[str] = []

    class Refused(AgentArtifacts):
        async def save_trace(
            self, ctx: ProtocolContext, claim: WorkerClaim, payload: bytes
        ) -> ContentRef:
            staged.append(claim.attempt_id)
            raise OSError("private-storage-marker")

    async with running_scenario(
        storage_dir, api_capture, preparer, storage=Refused
    ) as flow:
        await flow.execute(
            AGENT,
            {"input": "test"},
            {"triage": {"groups": [{}] if failure else []}},
            fails=failure,
        )
        path = await trace_path(flow, "triage")
        identity = path.split("/")[-2]
        outline = (
            await flow.client.attempt_trace("default", flow.run_id, identity)
        ).response
        cost = (await flow.client.get_run_cost("default", flow.run_id)).response

    assert staged == [identity[4:]]
    assert isinstance(outline, AttemptTraceOutlineResponse)
    assert outline.status == ("failed" if failure else "succeeded")
    assert outline.sections["raw_output"].availability == "unavailable"
    assert cost.token_totals.input_tokens == 50
    assert b"private-storage-marker" not in api_capture.reader.data


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [True, False])
@pytest.mark.parametrize("fault", ["eligibility", "authority", "insert"])
async def test_trace_writer_rollback_settles_exactly_once(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    failure: bool,
    fault: str,
) -> None:
    staged = False
    eligible = False
    interruptions = 0

    class Staged(AgentArtifacts):
        async def save_trace(
            self, ctx: ProtocolContext, claim: WorkerClaim, payload: bytes
        ) -> ContentRef:
            nonlocal staged
            ref = await super().save_trace(ctx, claim, payload)
            staged = True
            return ref

    def interrupt(
        connection: Connection, cursor: object, statement: str, *args: object
    ) -> None:
        nonlocal eligible, interruptions
        if not staged:
            return
        if "run.idempotency_key NOT LIKE" in statement:
            eligible = True
            operation = "eligibility"
        elif (
            eligible
            and "attempt.execution_request" in statement
            and statement.lstrip().startswith("SELECT")
        ):
            operation = "authority"
        elif statement.lstrip().startswith("INSERT INTO attempt_trace "):
            operation = "insert"
        else:
            return
        if operation == fault:
            eligible = False
            interruptions += 1
            raise SQLAlchemyError("private-trace-writer-marker")

    async with running_scenario(
        storage_dir, api_capture, preparer, storage=Staged
    ) as flow:
        engine = flow.database.writer_engine.sync_engine
        event.listen(engine, "after_cursor_execute", interrupt)

        try:
            await flow.execute(
                AGENT,
                {"input": "test"},
                {"triage": {"groups": [{}] if failure else []}},
                fails=failure,
            )
        finally:
            event.remove(engine, "after_cursor_execute", interrupt)
        async with flow.database.read_snapshot() as reader:
            retained = await reader.scalar(select(attempt_trace.c.attempt_id))
            usage = await reader.scalar(select(func.count()).select_from(usage_record))
            outputs = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )
        cost = (await flow.client.get_run_cost("default", flow.run_id)).response

    assert interruptions == 1
    assert retained is None
    assert usage == 1
    assert outputs == (0 if failure else 2)
    assert cost.token_totals.input_tokens == 50
    assert b"private-trace-writer-marker" not in api_capture.reader.data

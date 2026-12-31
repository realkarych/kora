import json
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.routes import RouteName
from kora.conformance.capture import Capture
from kora.db.tables import attempt_trace, run
from kora.engine.attempt_trace import TraceReceipt
from kora.ir.agent_workspace import PersonalHarness
from kora.ir.json import JsonObject
from kora.models.attempt_trace import (
    AttemptTraceOutlineResponse,
    AttemptTracePromptResponse,
    AttemptTraceRawOutputResponse,
    AttemptTraceTurnsResponse,
)
from kora.observability.redaction import MASK
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.storage.content_files import content_path
from kora.protocols.attempt_trace import DEFAULT_MAX_TRACE_BYTES
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import Workflow
from tests.api.run_read_support import authorization, token
from tests.api.support import client_for
from tests.api.test_attempt_trace_candidate_selection import completed_message
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import TURN
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID
from tests.plugins.vcs.test_personal_worktree import checkout

__all__ = ["api_capture", "preparer", "storage_dir"]


def git_workflow(harness: PersonalHarness, revision: str) -> str:
    return f"""from pydantic import BaseModel
from kora.graph import (
    PARAMS, Harness, Input, Runtime, StructuredOutput, VcsRef, graph, node,
)
from kora.policy import Retry


class Status(BaseModel):
    tested: bool


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    step = node.agent(
        "edit", harness=Harness.{harness.upper()}, prompt="Edit",
        repo="site", rev="{revision}", inputs=[Input("data", PARAMS)],
        outputs=[StructuredOutput("summary"), VcsRef("change")],
        output_schema=Status, retry=Retry(max_attempts=2),
    )
    review = node.agent(
        "review", harness=Harness.{harness.upper()}, prompt="Review",
        workspace=step.change, inputs=[Input("change", step.change)],
        output_schema=Status, retry=Retry(max_attempts=2),
    )
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_git_attempts_retain_their_own_prompt_and_candidate(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: PersonalHarness,
) -> None:
    projects, request = checkout(storage_dir.resolve())
    answers: dict[str, list[JsonObject]] = {
        "Edit": [{"invalid": "edit"}, {"tested": True}],
        "Review": [{"invalid": "review"}, {"tested": False}],
    }
    expected = [json.dumps(value) for replies in answers.values() for value in replies]
    flow = Workflow(storage_dir, api_capture, preparer, answers, harness=harness)
    workspaces: list[Path] = []

    def edit(workspace: AgentWorkspace) -> None:
        data = workspace.root / "data"
        if len(workspaces) < 2:
            data.write_text("private patch")
        else:
            assert data.read_text() == "private patch"
        workspaces.append(workspace.root)

    async with flow.serve(
        git_workflow(harness, request.rev), projects=projects, edit=edit
    ) as (client, database):
        states = await flow.finished(database)
        cost = (await client.get_run_cost("default", flow.run_id)).response
        pages = [
            [
                (
                    await client.attempt_trace(
                        "default", flow.run_id, "att_" + claim.attempt_id, view=view
                    )
                ).response
                for view in ("outline", "prompt", "turns", "raw_output")
            ]
            for claim in flow.claims
        ]

    assert states == {"edit": ("succeeded", 2), "review": ("succeeded", 2)}
    assert len(set(workspaces)) == len(pages) == 4
    cost_attempts = {
        attempt.attempt_id: attempt for node in cost.nodes for attempt in node.attempts
    }
    assert set(cost_attempts) == {"att_" + claim.attempt_id for claim in flow.claims}
    assert all(
        attempt.cost.missing_report_attempts == 0 and attempt.cost.models
        for attempt in cost_attempts.values()
    )
    assert (
        sum(
            model.input_tokens
            for attempt in cost_attempts.values()
            for model in attempt.cost.models
        )
        == cost.token_totals.input_tokens
    )
    assert (
        sum(
            model.output_tokens
            for attempt in cost_attempts.values()
            for model in attempt.cost.models
        )
        == cost.token_totals.output_tokens
    )
    assert b"private patch" not in api_capture.reader.data
    digest = sha256(workspaces[1].with_suffix(".patch").read_bytes()).hexdigest()
    for index, (outline, prompt, turns, raw) in enumerate(pages):
        assert isinstance(outline, AttemptTraceOutlineResponse)
        assert isinstance(prompt, AttemptTracePromptResponse)
        assert isinstance(turns, AttemptTraceTurnsResponse)
        assert isinstance(raw, AttemptTraceRawOutputResponse)
        assert outline.harness == harness
        assert outline.status == ("failed" if index % 2 == 0 else "succeeded")
        assert outline.request_state == prompt.request_state == "dispatched"
        assert outline.sections["prompt"].availability == "present"
        assert outline.sections["turns"].availability == turns.availability == "present"
        assert (
            outline.sections["raw_output"].availability == raw.availability == "present"
        )
        assert prompt.prompt_chunk == flow.turns[index]
        if index >= 2:
            assert isinstance(prompt.resolved_inputs, dict)
            change = prompt.resolved_inputs["change"]
            assert isinstance(change, dict)
            assert change["base_commit"] == request.rev
            assert change["patch_sha256"] == digest
        assert raw.content_chunk == expected[index]
        assert [t.text for t in turns.turns if t.kind == "candidate"] == [
            raw.content_chunk
        ]
        for marker in (
            "private command",
            "private shell output",
            "left in the source checkout",
        ):
            assert marker not in turns.model_dump_json()
            assert marker not in prompt.prompt_chunk
            assert marker.encode() not in api_capture.reader.data


@pytest.mark.asyncio
async def test_git_capture_masks_credentials_limits_size_and_excludes_reasoning(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    projects, request = checkout(storage_dir.resolve())
    flow = Workflow(storage_dir, api_capture, preparer, {"Edit": [{}, {}]})
    secret = "ghp_" + "A" * 36
    reasoning = "private-reasoning-marker"
    oversized = "x" * (DEFAULT_MAX_TRACE_BYTES + 1)
    frames = (
        completed_message({"type": "reasoning", "id": "r", "text": reasoning})
        + completed_message(
            {**item(oversized), "id": "progress", "phase": "commentary"}
        )
        + terminal_frame(terminal_params([item(secret)], thread=THREAD_ID, turn=TURN))
    )
    async with flow.serve(
        git_workflow("codex", request.rev),
        projects=projects,
        edit=lambda _: None,
        frames=frames,
    ) as (client, database):
        states = await flow.finished(database)
        claim = flow.claims[0]
        identity = "att_" + claim.attempt_id
        await token(database, claim.namespace_id)
        path = RouteName.ATTEMPT_TRACE.format(
            ns="default", run=flow.run_id, attempt=identity
        )
        views = ("outline", "prompt", "turns", "raw_output")

        outline = (
            await client.attempt_trace("default", flow.run_id, identity)
        ).response
        raw = (
            await client.attempt_trace(
                "default", flow.run_id, identity, view="raw_output"
            )
        ).response
        turns = (
            await client.attempt_trace(
                "default", flow.run_id, identity, view="turns", max_bytes=1024
            )
        ).response
        async with database.read_snapshot() as reader:
            saved = await reader.scalar(
                select(attempt_trace.c.receipt).where(
                    attempt_trace.c.attempt_id == claim.attempt_id
                )
            )
            assert isinstance(saved, str)
            receipt = TraceReceipt.model_validate_json(saved)
        blob = (
            (database.settings.sqlite_path.parent / "artifacts")
            .joinpath(*content_path(receipt.content.address))
            .read_bytes()
        )
        async with client_for(flow.application) as http:
            denied = [
                await http.get(path, params={"view": view}, headers=authorization())
                for view in views
            ]
            foreign = await http.get(
                path.replace("/default/", "/other/"),
                headers=authorization(flow.credential),
            )
            async with database.transaction() as writer:
                await writer.execute(
                    update(run)
                    .where(run.c.id == claim.run_id)
                    .values(
                        retention_version=1,
                        retention={"transcripts": "0d", "artifact_payloads": "forever"},
                    )
                )
            expired = [
                await http.get(
                    path, params={"view": view}, headers=authorization(flow.credential)
                )
                for view in views[1:]
            ]

    assert states["edit"] == ("failed", 2)
    assert isinstance(outline, AttemptTraceOutlineResponse)
    assert isinstance(raw, AttemptTraceRawOutputResponse)
    assert isinstance(turns, AttemptTraceTurnsResponse)
    assert outline.turn_count == 2
    assert outline.sections["raw_output"].availability == raw.availability == "masked"
    assert raw.masked
    assert raw.content_chunk == MASK
    assert turns.truncated
    assert turns.next_cursor
    assert turns.turns[0].truncated
    assert len(turns.turns[0].text.encode()) <= 1024
    section = outline.sections["turns"]
    assert section.source_bytes == len(oversized) + len(secret)
    assert section.retained_bytes
    assert section.retained_bytes < DEFAULT_MAX_TRACE_BYTES
    assert len(blob) <= DEFAULT_MAX_TRACE_BYTES
    for marker in (secret, reasoning):
        assert marker.encode() not in blob
        assert marker.encode() not in api_capture.reader.data
        assert all(
            marker not in page.model_dump_json() for page in (outline, raw, turns)
        )
    assert all(reply.status_code == 403 for reply in denied)
    assert foreign.status_code == 404
    assert all(reply.status_code == 404 for reply in expired)
    assert all(
        reply.json()["error"]["details"]["reason"] == "trace_expired"
        for reply in expired
    )

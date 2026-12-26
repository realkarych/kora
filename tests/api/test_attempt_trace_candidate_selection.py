from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.models.attempt_trace import (
    AttemptTraceTurnsResponse,
    AttemptTraceValidationResponse,
)
from tests.api.personal_dag_support import (
    api_capture,
    preparer,
    running_scenario,
    storage_dir,
)
from tests.api.test_attempt_trace_api import AGENT, trace_path
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import TURN, frame
from tests.plugins.harness.codex.test_selected_startup import THREAD_ID

__all__ = ["api_capture", "preparer", "storage_dir"]


def completed_message(message: dict[str, object]) -> bytes:
    return frame(
        {
            "method": "item/completed",
            "params": {"threadId": THREAD_ID, "turnId": TURN, "item": message},
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("view", "rule", "multiple", "index"),
    [
        ("summary", "invalid_json", True, None),
        ("full", "missing_output", True, None),
        ("full", "missing_output", False, None),
        ("summary", "invalid_json", False, 0),
    ],
)
async def test_validation_does_not_guess_the_last_codex_candidate(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    view: str,
    rule: str,
    multiple: bool,
    index: int | None,
) -> None:
    first = item("{")
    second = {**item("{}"), "id": "second"}
    terminal = terminal_params(
        [first] if view == "summary" else [], view=view, thread=THREAD_ID, turn=TURN
    )
    transcript = (
        completed_message(first)
        + (completed_message(second) if multiple else b"")
        + terminal_frame(terminal)
    )
    async with running_scenario(
        storage_dir, api_capture, preparer, codex_frames=transcript
    ) as flow:
        await flow.execute(AGENT, {"input": "test"}, {"triage": {}}, fails=True)
        path = await trace_path(flow, "triage")
        identity = path.split("/")[-2]

        validation = (
            await flow.client.attempt_trace(
                "default", flow.run_id, identity, view="validation"
            )
        ).response
        turns = (
            await flow.client.attempt_trace(
                "default", flow.run_id, identity, view="turns"
            )
        ).response

    assert isinstance(turns, AttemptTraceTurnsResponse)
    assert [t.text for t in turns.turns if t.kind == "candidate"] == (
        ["{", "{}"] if multiple else ["{"]
    )
    assert isinstance(validation, AttemptTraceValidationResponse)
    assert validation.diagnosis is not None
    assert validation.diagnosis.rule == rule
    assert validation.candidate_index == index

from pathlib import Path
from typing import Literal

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.routes import RouteName
from kora.conformance.capture import Capture
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.models.attempt_trace import AttemptTraceValidationResponse
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_wave2_support import SINGLE_RETRY, Workflow
from tests.api.run_read_support import authorization
from tests.api.support import client_for

__all__ = ["api_capture", "preparer", "storage_dir"]

LENGTH_RETRY = """from kora.graph import (
    PARAMS, Constant, Copy, Input, JsonType, Project, Property,
    Runtime, Schema, graph, node,
)
from kora.policy import Retry, RetryOn


@graph(namespace="default", runtime=Runtime.LOCAL)
def workflow():
    long_note = node.transform(
        "long_note", inputs=[Input("x", PARAMS)],
        op=Project([Constant("text", "123456789012345678901234567890123456")]),
        output_schema=Schema(
            type=JsonType.OBJECT, required=["text"],
            properties=[Property("text", Schema(type=JsonType.STRING, max_length=48))],
        ),
    )
    legacy = node.transform(
        "legacy", inputs=[Input("note", long_note.output)],
        op=Project([Copy("text", "note.text")]),
        output_schema=Schema(
            type=JsonType.OBJECT, required=["text"],
            properties=[Property("text", Schema(type=JsonType.STRING, max_length=16))],
        ),
        retry=Retry(max_attempts=2, retry_on=[RetryOn.ARTIFACT_INVALID]),
    )
"""


@pytest.mark.asyncio
async def test_each_rejected_attempt_retains_its_own_constraint(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    flow = Workflow(storage_dir, api_capture, preparer, {})
    async with flow.serve(LENGTH_RETRY) as (client, database):
        states = await flow.finished(database)
        cost = (await client.get_run_cost("default", flow.run_id)).response
        legacy = next(node for node in cost.nodes if node.node_path == "legacy")

        async with client_for(flow.application) as raw:
            replies = [
                await raw.get(
                    RouteName.ATTEMPT_TRACE.format(
                        ns="default", run=flow.run_id, attempt=item.attempt_id
                    ),
                    params={"view": "validation"},
                    headers=authorization(flow.credential),
                )
                for item in legacy.attempts
            ]

    assert states == {"long_note": ("succeeded", 1), "legacy": ("failed", 2)}
    assert [reply.status_code for reply in replies] == [200, 200]
    traces = [
        AttemptTraceValidationResponse.model_validate_json(reply.content)
        for reply in replies
    ]
    assert {trace.attempt_number for trace in traces} == {1, 2}
    for trace, item in zip(traces, legacy.attempts, strict=True):
        assert trace.attempt_id == item.attempt_id
        assert trace.error_class == "artifact_invalid"
        assert trace.diagnosis is not None
        assert trace.diagnosis.stage == "schema"
        assert trace.diagnosis.rule == "maxLength"
        assert trace.diagnosis.instance_path == "/text"
        assert trace.diagnosis.expected == "string (maxLength 16)"
        assert trace.diagnosis.actual == "string"
        assert "123456" not in trace.model_dump_json()


class RejectedRetry(Workflow):
    rejected: str

    def answer(self, prompt: str) -> tuple[str, None]:
        if len(self.turns) == 1:
            return self.rejected, None
        return '{"text":"accepted"}', None


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi"])
@pytest.mark.parametrize(
    ("rejected", "expected"),
    [
        (
            '{\n"private_parse_marker": }',
            ValidationDiagnosis(stage="parse", rule="invalid_json", line=2, column=25),
        ),
        (
            '["private_parse_marker"]',
            ValidationDiagnosis(
                stage="schema",
                rule="type",
                instance_path="",
                expected="object",
                actual="array",
            ),
        ),
    ],
    ids=["parse", "root-type"],
)
async def test_recovered_run_retains_only_the_failed_attempt_diagnosis(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi"],
    rejected: str,
    expected: ValidationDiagnosis,
) -> None:
    flow = RejectedRetry(storage_dir, api_capture, preparer, {}, harness=harness)
    flow.rejected = rejected
    source = SINGLE_RETRY.replace(
        "harness=Harness.CODEX", f"harness=Harness.{harness.upper()}"
    )
    async with flow.serve(source) as (client, database):
        states = await flow.finished(database)
        cost = (await client.get_run_cost("default", flow.run_id)).response
        attempts = next(node.attempts for node in cost.nodes if node.node_path == "b")

        async with client_for(flow.application) as raw:
            replies = [
                await raw.get(
                    RouteName.ATTEMPT_TRACE.format(
                        ns="default", run=flow.run_id, attempt=attempt.attempt_id
                    ),
                    headers=authorization(flow.credential),
                )
                for attempt in attempts
            ]

    assert states == {"b": ("succeeded", 2)}
    assert [reply.status_code for reply in replies] == [200, 200]
    by_number = {reply.json()["attempt_number"]: reply.json() for reply in replies}
    assert by_number[1]["error_class"] == "artifact_invalid"
    assert by_number[1]["validation_diagnosis"] == expected.model_dump(mode="json")
    assert by_number[1]["sections"]["validation"]["availability"] == "present"
    assert by_number[2]["status"] == "succeeded"
    assert by_number[2]["error_class"] is None
    assert by_number[2]["validation_diagnosis"] is None
    assert by_number[2]["sections"]["validation"]["availability"] == "unavailable"
    assert "private_parse_marker" not in "".join(reply.text for reply in replies)
    assert b"private_parse_marker" not in api_capture.reader.data

from pathlib import Path
from typing import Literal

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import captured
from kora.ir.json import JsonObject
from kora.models.worker_claims import WorkerClaim
from kora.observability import LoggingSettings
from kora.observability.catalog import RESERVED_KEYS
from kora.plugins.harness.codex.chatgpt_errors import ChatGPTFailure
from kora.plugins.harness.codex.personal import TurnStage
from kora.protocols.time import SystemClock
from kora.standalone.personal_diagnostics import (
    ArtifactIssue,
    log_artifact_issue,
    log_harness_failure,
)
from tests.api.personal_dag_support import preparer, running_scenario, storage_dir
from tests.api.personal_wave2_support import SINGLE_RETRY, Workflow
from tests.plugins.harness.codex.test_app_server_output import terminal_frame
from tests.plugins.harness.codex.test_app_server_turn import frame
from tests.plugins.harness.codex.test_coding import observed

__all__ = ["preparer", "storage_dir"]

MARKER = "private_graph_marker"
ISSUE = "standalone.personal_artifact_invalid"
HARNESS = "standalone.personal_harness_failed"
CODEX = "standalone.personal_codex_refused"

MISSING = """
    link = node.transform(
        "link", inputs=[Input("required", select(PARAMS, "decision"))],
        op=Project([Copy("text", "required")]), output_schema=Note,
    )
"""

AGENT = """
    triage = node.agent(
        "triage", harness=Harness.CODEX, prompt="triage",
        inputs=[Input("initial", select(PARAMS, "input"))],
        output_schema=Schema(
            type=JsonType.OBJECT, required=["groups"],
            properties=[
                Property("groups", Schema(
                    type=JsonType.ARRAY,
                    items=Schema(
                        type=JsonType.OBJECT, required=["topic"],
                        properties=[
                            Property("topic", Schema(
                                type=JsonType.STRING, enum=["billing", "delivery"]
                            )),
                        ],
                    ),
                )),
            ],
        ),
    )
"""

ROUTE = """
    find = node.transform(
        "find", inputs=[Input("p", PARAMS)],
        op=Project([Copy("ids", "p.ids")]), output_schema=Ids,
    )
    link = node.transform(
        "link", inputs=[Input("m", find.output)],
        op=Project([Constant("text", "linked")]), output_schema=Note,
    )
    witness = node.transform(
        "witness", inputs=[Input("m", find.output)],
        op=Project([Constant("text", "observed")]), output_schema=Note,
    )
    review = node.transform(
        "review", inputs=[Input("m", find.output)],
        op=Project([Constant("text", "reviewed")]), output_schema=Note,
    )
    branch(
        "choose", inputs=[Input("choice", find.output)],
        when="size(inputs.choice.ids) == 1",
        then=(link, witness), otherwise=review,
    )
    audit = node.transform(
        "audit", trigger_rule=TriggerRule.ONE_SUCCESS,
        inputs=[
            Input("a", optional(link.output)),
            Input("b", optional(witness.output)),
            Input("c", optional(review.output)),
        ],
        op=Project([Coalesce("text", ["a.text", "b.text"])]), output_schema=Note,
    )
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "params", "answers", "reason"),
    [
        (MISSING, {"other": MARKER}, {}, "missing_field"),
        (ROUTE, {"ids": []}, {}, "coalesce_requires_one_input"),
        (ROUTE, {"ids": [MARKER]}, {}, "coalesce_requires_one_input"),
        (
            AGENT,
            {"input": MARKER},
            {"triage": {"groups": [{"topic": MARKER}]}},
            "output_schema_enum",
        ),
        (
            AGENT,
            {"input": MARKER},
            {"triage": {"groups": [{MARKER: MARKER}]}},
            "output_schema_required",
        ),
    ],
)
async def test_artifact_cause_is_private_and_correlated_at_default_level(
    storage_dir: Path,
    preparer: DeploymentPreparer,
    body: str,
    params: JsonObject,
    answers: dict[str, JsonObject],
    reason: str,
) -> None:
    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        async with running_scenario(storage_dir, capture, preparer) as scenario:
            client = scenario.client

            await scenario.execute(body, params, answers, fails=True)
            page = (await client.list_run_events("default", scenario.run_id)).response
            outputs = (
                await client.list_run_artifacts("default", scenario.run_id)
            ).response
        records = capture.finish()

    failures = [item for item in page.items if item.kind.endswith(".failed")]
    assert [item.kind for item in failures] == [
        "run.failed",
        "node.failed",
        "attempt.failed",
    ]
    assert {item.reason for item in failures} == {"artifact_invalid"}
    assert not any(item.attempt_id == failures[-1].attempt_id for item in outputs.items)
    assert reason not in page.model_dump_json()
    assert MARKER not in page.model_dump_json()
    assert MARKER.encode() not in capture.reader.data
    (record,) = [entry for entry in records if entry["event"] == ISSUE]
    assert record["reason"] == reason
    assert record["run_id"] == scenario.run_id
    assert record["attempt_id"] == failures[-1].attempt_id
    assert "node_path" not in record
    assert "field" not in record


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ids", "reason"),
    [
        (["x"] * 254, "values_limit_256"),
        ([MARKER.ljust(4074, "x")], "bytes_limit_4096"),
    ],
)
async def test_branch_limit_is_private_and_correlated_at_default_level(
    storage_dir: Path,
    preparer: DeploymentPreparer,
    ids: list[str],
    reason: str,
) -> None:
    params: JsonObject = {"ids": [*ids]}
    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        async with running_scenario(storage_dir, capture, preparer) as scenario:
            client = scenario.client

            await scenario.execute(ROUTE, params, {}, fails=True)
            page = (await client.list_run_events("default", scenario.run_id)).response
        records = capture.finish()

    assert [
        (item.kind, item.reason) for item in page.items if item.kind.endswith(".failed")
    ] == [
        ("run.failed", "cel_bound_exceeded"),
        ("node.failed", "cel_bound_exceeded"),
    ]
    assert not any(item.kind == "branch.selected" for item in page.items)
    assert reason not in page.model_dump_json()
    assert MARKER.encode() not in capture.reader.data
    assert not any(entry["event"] == ISSUE for entry in records)
    (record,) = [entry for entry in records if entry["event"] == "engine.branch.failed"]
    assert record["reason"] == reason
    assert record["run_id"] == scenario.run_id
    assert "field" not in record
    assert "node_path" not in record


@pytest.mark.asyncio
async def test_valid_single_port_and_null_do_not_log_failure(
    storage_dir: Path, preparer: DeploymentPreparer
) -> None:
    body = MISSING.replace(
        "output_schema=Note", "output_schema=Schema(type=JsonType.OBJECT)"
    ).replace('Copy("text", "required")', 'Coalesce("text", ["required"])')
    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        async with running_scenario(storage_dir, capture, preparer) as scenario:
            output = await scenario.execute(body, {"decision": None}, {})
        records = capture.finish()

    assert output == {"text": None}
    assert not any(entry["event"] == ISSUE for entry in records)


def test_artifact_warning_rejects_bad_context_and_masks_registered_text() -> None:
    attempt = "0" * 26
    run = "1" * 26
    invalid_run = WorkerClaim.model_construct(run_id=MARKER, attempt_id=attempt)
    invalid_attempt = WorkerClaim.model_construct(run_id=run, attempt_id=MARKER)
    valid = WorkerClaim.model_construct(run_id=run, attempt_id=attempt)
    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        capture.scope.register(ArtifactIssue.ENUM.value)

        log_artifact_issue(invalid_run, ArtifactIssue.TYPE)
        log_artifact_issue(invalid_attempt, ArtifactIssue.TYPE)
        log_artifact_issue(valid, ArtifactIssue.ENUM)
        records = capture.finish()

    (warning,) = [entry for entry in records if entry["event"] == ISSUE]
    assert warning["reason"] == "[redacted]"
    assert MARKER.encode() not in capture.reader.data
    assert ArtifactIssue.ENUM.value.encode() not in capture.reader.data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "frames", "stage"),
    [
        ("pi", b"", "stream_incomplete"),
        ("pi", b'{"type":"message_end","message":', "stream_incomplete"),
        ("pi", b'{"type":"private_graph_marker"}\n', "protocol_response_invalid"),
        (
            "codex",
            observed({"type": MARKER, "id": MARKER, "text": MARKER}, started=True),
            "protocol_item_invalid",
        ),
        ("codex", observed({"type": "sleep", "id": MARKER}), "protocol_item_invalid"),
        (
            "codex",
            observed({"type": "mcpToolCall", "server": MARKER, "tool": MARKER}),
            "turn_failed",
        ),
        ("codex", terminal_frame({"turn": MARKER}), "protocol_response_invalid"),
        ("codex", None, None),
        ("pi", None, None),
    ],
)
async def test_personal_harness_stage_is_private_and_once_per_failed_attempt(
    storage_dir: Path,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi"],
    frames: bytes | None,
    stage: str | None,
) -> None:
    source = SINGLE_RETRY.replace(
        "Harness.CODEX", f"Harness.{harness.upper()}"
    ).replace('prompt="b"', 'prompt="Check the shipment manifest"')
    answers: dict[str, list[JsonObject]] = {
        "Check the shipment manifest": [{"text": MARKER}, {"text": MARKER}]
    }
    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        flow = Workflow(storage_dir, capture, preparer, answers, harness=harness)

        async with flow.serve(source, frames=frames) as (client, database):
            states = await flow.finished(database)
            page = (await client.list_run_events("default", flow.run_id)).response
        records = capture.finish()

    warnings = [record for record in records if record["event"] == HARNESS]
    failures = [item for item in reversed(page.items) if item.kind == "attempt.failed"]
    assert MARKER.encode() not in capture.reader.data
    assert MARKER not in page.model_dump_json()
    if stage is None:
        assert states == {"b": ("succeeded", 1)}
        assert not warnings
        assert not failures
        return
    assert states == {"b": ("failed", 2)}
    assert [item.reason for item in failures] == ["harness_error", "harness_error"]
    assert stage not in page.model_dump_json()
    assert [(r["run_id"], r["attempt_id"], r["stage"]) for r in warnings] == [
        (flow.run_id, item.attempt_id, stage) for item in failures
    ]
    assert all(
        record.keys() == RESERVED_KEYS | {"run_id", "attempt_id", "stage"}
        for record in warnings
    )


def test_harness_warning_requires_valid_claim_identifiers() -> None:
    run, attempt = "1" * 26, "0" * 26
    invalid_run = WorkerClaim.model_construct(run_id=MARKER, attempt_id=attempt)
    invalid_attempt = WorkerClaim.model_construct(run_id=run, attempt_id=MARKER)

    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        log_harness_failure(invalid_run, TurnStage.TURN_FAILED)
        log_harness_failure(invalid_attempt, TurnStage.TURN_FAILED)
        records = capture.finish()

    assert not any(record["event"] == HARNESS for record in records)
    assert MARKER.encode() not in capture.reader.data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frames", "reason"),
    [
        (
            frame({"method": "account/updated", "params": {"authMode": MARKER}}),
            "chatgpt_login_required",
        ),
        (
            frame({"method": "model/rerouted", "params": {"threadId": MARKER}}),
            "chatgpt_thread_refused",
        ),
        (
            observed({"type": "mcpToolCall", "server": MARKER, "tool": MARKER}),
            "chatgpt_tools_refused",
        ),
    ],
)
async def test_codex_refusals_log_only_a_correlated_enum_after_completion(
    storage_dir: Path, preparer: DeploymentPreparer, frames: bytes, reason: str
) -> None:
    answers: dict[str, list[JsonObject]] = {"b": [{"text": MARKER}, {"text": MARKER}]}
    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        flow = Workflow(storage_dir, capture, preparer, answers)

        async with flow.serve(SINGLE_RETRY, frames=frames) as (client, database):
            states = await flow.finished(database)
            page = (await client.list_run_events("default", flow.run_id)).response
        records = capture.finish()

    failures = [item for item in reversed(page.items) if item.kind == "attempt.failed"]
    details = [record for record in records if record["event"] == CODEX]
    assert states == {"b": ("failed", 2)}
    assert [item.reason for item in failures] == ["harness_error", "harness_error"]
    assert [(r["run_id"], r["attempt_id"], r["reason"]) for r in details] == [
        (flow.run_id, item.attempt_id, reason) for item in failures
    ]
    assert all(
        record.keys() == RESERVED_KEYS | {"run_id", "attempt_id", "reason"}
        for record in details
    )
    assert MARKER.encode() not in capture.reader.data
    assert reason not in page.model_dump_json()
    assert MARKER not in page.model_dump_json()


def test_codex_refusal_uses_only_verified_ids_and_masks_registered_text() -> None:
    invalid = WorkerClaim.model_construct(run_id=MARKER, attempt_id="0" * 26)
    claim = WorkerClaim.model_construct(run_id="1" * 26, attempt_id="0" * 26)
    with captured("api", LoggingSettings(), "graph-test", SystemClock().now) as capture:
        capture.scope.register(ChatGPTFailure.CONFIG.value)

        log_harness_failure(invalid, TurnStage.TURN_FAILED, ChatGPTFailure.TOOLS)
        log_harness_failure(claim, TurnStage.TURN_FAILED, ChatGPTFailure.CONFIG)
        records = capture.finish()

    (detail,) = [record for record in records if record["event"] == CODEX]
    assert detail["reason"] == "[redacted]"
    assert MARKER.encode() not in capture.reader.data
    assert ChatGPTFailure.CONFIG.value.encode() not in capture.reader.data

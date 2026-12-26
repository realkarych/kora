from hashlib import sha256

import pytest

from kora.api.routes import RouteName
from kora.conformance.capture import Capture
from kora.ir.json import JsonValue
from kora.models.attempt_trace import (
    AttemptTraceOutlineResponse,
    AttemptTracePromptResponse,
    AttemptTraceValidationResponse,
)
from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)
from tests.api.run_read_support import authorization
from tests.api.support import client_for
from tests.api.test_personal_graph_diagnostics import AGENT, MISSING

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]
CANARY = "private-attempt-input"
MISSING_AGENT = AGENT.replace(
    'Input("initial", select(PARAMS, "input"))',
    'Input("scan", select(PARAMS, "scan"))',
)


async def trace_path(flow: Scenario, name: str) -> str:
    cost = (await flow.client.get_run_cost("default", flow.run_id)).response
    item = next(node for node in cost.nodes if node.node_path == name)
    return RouteName.ATTEMPT_TRACE.format(
        ns="default", run=flow.run_id, attempt=item.attempts[0].attempt_id
    )


@pytest.mark.asyncio
async def test_agent_failure_exposes_only_verified_fields(
    scenario: Scenario, api_capture: Capture
) -> None:
    await scenario.execute(
        AGENT,
        {"input": CANARY},
        {"triage": {"groups": [{"topic": "rejected-value"}]}},
        fails=True,
    )
    path = await trace_path(scenario, "triage")
    headers = authorization(scenario.credential)

    async with client_for(scenario.application) as client:
        outline = await client.get(path, headers=headers)
        prompt = await client.get(path + "?view=prompt", headers=headers)
        validation = await client.get(path + "?view=validation", headers=headers)
        events = await client.get(
            path.partition("/attempts/")[0] + "/events", headers=headers
        )
        captured = [
            await client.get(path + "?view=" + view, headers=headers)
            for view in ("raw_output", "turns")
        ]

    assert [outline.status_code, prompt.status_code, validation.status_code] == [
        200
    ] * 3
    header = AttemptTraceOutlineResponse.model_validate_json(outline.content)
    page = AttemptTracePromptResponse.model_validate_json(prompt.content)
    diagnosis = AttemptTraceValidationResponse.model_validate_json(
        validation.content
    ).diagnosis
    assert header.status == "failed"
    assert header.error_class == "artifact_invalid"
    assert header.request_state == page.request_state == "dispatched"
    assert header.harness == "codex"
    assert header.instruction_digest == sha256(b"triage").hexdigest()
    assert page.schema_digest == header.schema_digest
    assert page.schema_digest
    assert header.harness_wrapper_note == page.harness_wrapper_note
    assert (
        header.sections["prompt"].digest
        == sha256(page.prompt_chunk.encode()).hexdigest()
    )
    assert header.sections["validation"].availability == "present"
    assert header.turn_count == 1
    assert header.tool_call_count == 0
    assert header.next_recommended_view == "validation"
    assert len(header.spans) == 1
    assert header.spans[0].status == "error"
    assert header.spans[0].duration_ms is not None
    assert diagnosis == header.validation_diagnosis
    assert diagnosis is not None
    assert diagnosis.instance_path == "/groups/0/topic"
    assert diagnosis.rule == "enum"
    assert diagnosis.expected is None
    assert diagnosis.actual == "string"
    assert page.resolved_inputs == {"initial": CANARY}
    assert page.prompt_chunk.startswith("triage")
    assert CANARY in page.prompt_chunk
    assert page.next_cursor is None
    assert not page.resolved_inputs_truncated
    assert all(
        item.headers["cache-control"] == "no-store"
        for item in (outline, prompt, validation, *captured)
    )
    assert all(
        header.sections[key].availability == "present"
        for key in ("turns", "raw_output")
    )
    assert [item.status_code for item in captured] == [200, 200]
    assert "rejected-value" in captured[0].json()["content_chunk"]
    assert captured[1].json()["turns"][0]["text"] == captured[0].json()["content_chunk"]
    assert "validation_diagnosis" not in events.text
    assert "/groups/" not in events.text
    for marker in (CANARY, "rejected-value", "delivery"):
        assert marker not in outline.text + validation.text + events.text
        assert marker.encode() not in api_capture.reader.data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("graph", "step", "error", "port"),
    [
        (MISSING_AGENT, "triage", "harness_error", "scan"),
        (MISSING, "link", "artifact_invalid", "required"),
    ],
)
async def test_missing_selection_precedes_execution(
    scenario: Scenario,
    graph: str,
    step: str,
    error: str,
    port: str,
) -> None:
    await scenario.execute(graph, {"other": CANARY}, {}, fails=True)
    path = await trace_path(scenario, step)
    headers = authorization(scenario.credential)

    async with client_for(scenario.application) as client:
        outline = await client.get(path, headers=headers)
        prompt = await client.get(path + "?view=prompt", headers=headers)

    assert outline.status_code == 200
    header = AttemptTraceOutlineResponse.model_validate_json(outline.content)
    assert header.error_class == error
    assert header.validation_diagnosis is not None
    assert header.validation_diagnosis.stage == "input_selection"
    assert header.validation_diagnosis.rule == "missing_input"
    assert header.validation_diagnosis.instance_path == "/" + port
    assert not scenario.prompts
    assert CANARY not in outline.text + prompt.text
    if step == "triage":
        assert header.request_state == "prepared"
        assert prompt.json()["prompt_chunk"] == "triage"
        assert prompt.json()["resolved_inputs"] is None
    else:
        assert header.request_state == "unavailable"
        assert prompt.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [32, 33])
async def test_prompt_preserves_text_when_resolved_inputs_exceed_preview_depth(
    scenario: Scenario, depth: int
) -> None:
    value: JsonValue = CANARY
    for _ in range(depth - 1):
        value = [value]
    await scenario.execute(AGENT, {"input": value}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    headers = authorization(scenario.credential)

    async with client_for(scenario.application) as client:
        response = await client.get(path + "?view=prompt", headers=headers)

    assert response.status_code == 200
    page = AttemptTracePromptResponse.model_validate_json(response.content)
    assert CANARY in page.prompt_chunk
    assert not page.truncated
    assert page.resolved_inputs == ({"initial": value} if depth == 32 else None)
    assert page.resolved_inputs_truncated is (depth > 32)


@pytest.mark.asyncio
async def test_prompt_utf8_pages_make_progress_and_refuse_tampered_cursor(
    scenario: Scenario,
) -> None:
    text = "🚀" * 1257
    await scenario.execute(AGENT, {"input": text}, {"triage": {"groups": []}})
    path = await trace_path(scenario, "triage")
    headers = authorization(scenario.credential)
    url = path + "?view=prompt&max_bytes=1024"
    pages: list[AttemptTracePromptResponse] = []

    async with client_for(scenario.application) as client:
        complete = await client.get(path + "?view=prompt", headers=headers)
        page_url = url
        for _ in range(8):
            response = await client.get(page_url, headers=headers)
            current = AttemptTracePromptResponse.model_validate_json(response.content)
            pages.append(current)
            if current.next_cursor is None:
                break
            page_url = url + "&cursor=" + current.next_cursor
        cursor = str(pages[0].next_cursor)
        bad = await client.get(
            url + "&cursor=" + cursor[:-1] + ("a" if cursor[-1] != "a" else "b"),
            headers=headers,
        )
        absent = await client.get(path + "?view=validation", headers=headers)

    assert complete.status_code == 200
    assert (
        "".join(page.prompt_chunk for page in pages) == complete.json()["prompt_chunk"]
    )
    assert complete.json()["resolved_inputs"] == {"initial": text}
    assert 4 < len(pages) < 8
    assert all(0 < len(page.prompt_chunk.encode()) <= 1024 for page in pages)
    assert all(
        page.resolved_inputs is None and page.resolved_inputs_truncated
        for page in pages
    )
    assert pages[-1].next_cursor is None
    assert not pages[-1].truncated
    assert all(
        right.offset_bytes == left.offset_bytes + len(left.prompt_chunk.encode())
        for left, right in zip(pages[:-1], pages[1:], strict=True)
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "API003"
    assert cursor not in bad.text
    assert absent.status_code == 404
    assert absent.json()["error"]["details"]["reason"] == "trace_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "amount"), [("transform", 2.5), ("command", 120.5)])
async def test_dynamic_projection_preserves_integer_constraint(
    scenario: Scenario,
    kind: str,
    amount: float,
) -> None:
    graph = f"""
    whole = node.{kind}(
        "whole", inputs=[Input("source", PARAMS)],
        op=Project([Copy("count", "source.amount")]),
        output_schema=Schema(
            type=JsonType.OBJECT, required=["count"],
            properties=[Property("count", Schema(type=JsonType.INTEGER))],
        ),
    )
    """
    await scenario.execute(graph, {"amount": amount}, {}, fails=True)
    path = await trace_path(scenario, "whole")

    async with client_for(scenario.application) as client:
        response = await client.get(
            path + "?view=validation", headers=authorization(scenario.credential)
        )

    assert response.status_code == 200
    result = AttemptTraceValidationResponse.model_validate_json(response.content)
    assert result.error_class == "artifact_invalid"
    assert result.diagnosis
    assert result.diagnosis.instance_path == "/count"
    assert result.diagnosis.rule == "type"
    assert result.diagnosis.expected == "integer"
    assert result.diagnosis.actual == "number"
    assert str(amount) not in response.text
    assert not scenario.prompts


@pytest.mark.asyncio
async def test_trace_binds_named_upstream_summary(scenario: Scenario) -> None:
    graph = """
    first = node.transform(
        "first", inputs=[Input("x", PARAMS)],
        op=Project([Copy("text", "x.value")]), output_schema=Note,
    )
    final = node.agent("final", harness=Harness.CODEX, prompt="finish",
        inputs=[Input("item", first.output)], output_schema=Note)
    """
    await scenario.execute(graph, {"value": CANARY}, {"finish": {"text": "done"}})
    path = await trace_path(scenario, "final")

    async with client_for(scenario.application) as client:
        response = await client.get(
            path + "?view=prompt", headers=authorization(scenario.credential)
        )

    assert response.status_code == 200
    prompt = AttemptTracePromptResponse.model_validate_json(response.content)
    assert prompt.resolved_inputs == {"item": {"text": CANARY}}
    assert prompt.request_state == "dispatched"

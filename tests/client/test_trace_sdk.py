import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

import pytest

from kora.client import ApiError, ClientError, KoraClient
from kora.client.errors import Failure
from kora.ir.json import JsonObject
from kora.models.attempt_trace import TraceView
from tests.client.support import (
    BOUND,
    CREDENTIAL,
    Reader,
    Writer,
    peer,
    read_request,
    reply,
)

RUN = "run_" + "1" * 26
ATTEMPT = "att_" + "2" * 26
PATH = f"/api/v1/namespaces/team/runs/{RUN}/attempts/{ATTEMPT}/trace"
TARGET: JsonObject = {"namespace": "team", "run_id": RUN, "attempt_id": ATTEMPT}
HEADER: JsonObject = {
    **TARGET,
    "node_path": "loop@2.check",
    "node_kind": "agent",
    "attempt_number": 1,
    "subgraph_attempt": 2,
    "status": "failed",
    "error_class": "artifact_invalid",
}
DIAGNOSIS: JsonObject = {
    "stage": "schema",
    "rule": "type",
    "instance_path": "/items/2/count",
    "expected": "integer",
    "actual": "number",
    "line": None,
    "column": None,
}
REQUEST: JsonObject = {
    "request_state": "prepared",
    "instruction_digest": None,
    "schema_digest": None,
    "harness_wrapper_note": "The harness adds instructions.",
}
OUTLINE: JsonObject = {
    **HEADER,
    **REQUEST,
    "view": "outline",
    "harness": "codex",
    "model": None,
    "sections": {
        name: {
            "availability": availability,
            "source_bytes": None,
            "retained_bytes": None,
            "digest": None,
        }
        for name, availability in (
            ("prompt", "present"),
            ("validation", "present"),
            ("raw_output", "unavailable"),
            ("turns", "unavailable"),
        )
    },
    "validation_diagnosis": DIAGNOSIS,
    "spans": [],
    "turn_count": None,
    "tool_call_count": None,
    "next_recommended_view": "validation",
}
PROMPT: JsonObject = {
    **HEADER,
    **REQUEST,
    "view": "prompt",
    "render_profile": "kora.literal-json.v1",
    "prompt_chunk": "private prompt π\x1b[2J",
    "offset_bytes": 0,
    "total_bytes": 2000,
    "truncated": True,
    "next_cursor": "page-2",
    "resolved_inputs": {"count": 42},
    "resolved_inputs_truncated": False,
}
VALIDATION: JsonObject = {
    **HEADER,
    "view": "validation",
    "diagnosis": {
        **DIAGNOSIS,
        "stage": "parse",
        "rule": "invalid_json",
        "instance_path": None,
        "expected": None,
        "actual": None,
        "line": 3,
        "column": 5,
    },
    "candidate_index": None,
    "schema_digest": None,
}
RAW: JsonObject = {
    **HEADER,
    "view": "raw_output",
    "availability": "masked",
    "candidate_index": 0,
    "content_chunk": "answer",
    "offset_bytes": 0,
    "total_bytes": 6,
    "truncated": False,
    "masked": True,
    "next_cursor": None,
}
TURNS: JsonObject = {
    **HEADER,
    "view": "turns",
    "availability": "present",
    "turns": [
        {
            "seq": 1,
            "role": "tool",
            "kind": "tool_result",
            "call_id": "call-1",
            "tool_name": "read",
            "is_error": True,
            "text": "private turn",
            "truncated": False,
            "masked": False,
            "timestamp": None,
        }
    ],
    "next_cursor": None,
    "truncated": False,
}
UNAVAILABLE: JsonObject = {
    "error": {
        "code": "API001",
        "message": "No such trace.",
        "location": None,
        "retryable": False,
        "details": {"reason": "trace_unavailable"},
        "request_id": "req_trace",
    }
}


@asynccontextmanager
async def trace_peer(
    *bodies: JsonObject,
) -> AsyncGenerator[tuple[str, list[str]], None]:
    paths: list[str] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        paths.append(request.split(b"\r\n")[0].decode())
        body = bodies[len(paths) - 1]
        response = json.dumps(body).encode()
        if body == UNAVAILABLE:
            reply(writer, response, b"HTTP/1.1 404 Not Found")
        else:
            reply(writer, response)

    async with peer(handle) as api:
        yield api.url, paths


@pytest.mark.asyncio
async def test_completed_candidate_can_continue_at_the_next_candidate() -> None:
    first: JsonObject = {**RAW, "next_cursor": "second"}
    second: JsonObject = {**RAW, "candidate_index": 1}
    async with (
        trace_peer(first, second) as (url, paths),
        KoraClient(url, CREDENTIAL) as client,
    ):
        page = await client.attempt_trace("team", RUN, ATTEMPT, view="raw_output")
        assert page.response.view == "raw_output"
        remaining = await client.attempt_trace(
            "team", RUN, ATTEMPT, view="raw_output", cursor=page.response.next_cursor
        )

    assert page.document == first
    assert remaining.document == second
    assert paths[-1] == f"GET {PATH}?view=raw_output&cursor=second HTTP/1.1"


@pytest.mark.asyncio
async def test_typed_trace_preserves_wire_document_and_encodes_query() -> None:
    bodies = (OUTLINE, PROMPT, TURNS)

    async with (
        trace_peer(*bodies) as (url, paths),
        KoraClient(url, CREDENTIAL) as client,
    ):
        outline = await client.attempt_trace("team", RUN, ATTEMPT)
        prompt = await client.attempt_trace(
            "team", RUN, ATTEMPT, view="prompt", max_bytes=1024
        )
        turns = await client.attempt_trace(
            "team",
            RUN,
            ATTEMPT,
            view="turns",
            cursor="p+2=",
            limit=50,
            max_bytes=262144,
        )

    assert paths == [
        f"GET {PATH}?view=outline HTTP/1.1",
        f"GET {PATH}?view=prompt&max_bytes=1024 HTTP/1.1",
        f"GET {PATH}?view=turns&cursor=p%2B2%3D&limit=50&max_bytes=262144 HTTP/1.1",
    ]
    assert outline.document == OUTLINE
    assert outline.response.view == "outline"
    assert outline.response.sections["turns"].availability == "unavailable"
    assert prompt.response.view == "prompt"
    assert prompt.response.resolved_inputs == {"count": 42}
    assert prompt.document == PROMPT
    assert turns.response.view == "turns"
    assert turns.response.turns[0].is_error
    assert "private" not in repr(prompt.response) + repr(turns.response)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("namespace", "../private"),
        ("run_id", "../private"),
        ("attempt_id", "../private"),
        ("attempt_id", "att_" + "8" * 26),
        ("view", "private"),
        ("cursor", "private"),
        ("limit", 0),
        ("limit", 1),
        ("limit", 51),
        ("limit", True),
        ("max_bytes", 1023),
        ("max_bytes", 262145),
        ("max_bytes", "2048"),
    ],
)
async def test_bad_selectors_never_reach_transport(field: str, value: object) -> None:
    arguments: dict[str, object] = {**TARGET, field: value}

    async with trace_peer() as (url, paths), KoraClient(url, CREDENTIAL) as client:
        with pytest.raises(ApiError) as caught:
            await client.attempt_trace(
                cast(str, arguments["namespace"]),
                cast(str, arguments["run_id"]),
                cast(str, arguments["attempt_id"]),
                view=cast(TraceView, arguments.get("view", "outline")),
                cursor=cast("str | None", arguments.get("cursor")),
                limit=cast("int | None", arguments.get("limit")),
                max_bytes=cast("int | None", arguments.get("max_bytes")),
            )

    assert not paths
    error = caught.value
    assert (error.status, error.code) == (422, "API003")
    assert json.loads(error.content)["error"]["details"]["field_path"] == field
    assert b"private" not in error.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"namespace": "elsewhere"},
        {"attempt_id": "att_" + "3" * 26},
        {"run_id": "run_" + "4" * 26},
        {"unexpected": True},
        {"prompt_chunk": ""},
        {"next_cursor": "previous"},
        {"next_cursor": "x" * 257},
        {"resolved_inputs": {"private": "repeated"}},
        {"total_bytes": 1024 + len(str(PROMPT["prompt_chunk"]).encode())},
        {"next_cursor": None, "truncated": False},
        {"prompt_chunk": "π" * 513},
        {"offset_bytes": True},
        {"view": "validation"},
    ],
)
async def test_invalid_page_is_withheld(change: JsonObject) -> None:
    document: JsonObject = {
        **PROMPT,
        "offset_bytes": 1024,
        "resolved_inputs": None,
        "resolved_inputs_truncated": True,
        **change,
    }

    async with trace_peer(document) as (url, _), KoraClient(url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as caught:
            await client.attempt_trace(
                "team", RUN, ATTEMPT, view="prompt", cursor="previous", max_bytes=1024
            )

    assert caught.value.reason is Failure.SCHEMA
    assert "private prompt" not in str(caught.value)


@pytest.mark.asyncio
async def test_absent_evidence_preserves_refusal() -> None:
    evidence = UNAVAILABLE

    async with (
        trace_peer(evidence) as (url, _),
        KoraClient(url, CREDENTIAL) as client,
    ):
        with pytest.raises(ApiError) as caught:
            await client.attempt_trace("team", RUN, ATTEMPT, view="raw_output")

    assert caught.value.status == 404
    assert caught.value.body == UNAVAILABLE


@pytest.mark.asyncio
async def test_cancelled_trace_read_releases_single_connection() -> None:
    started = asyncio.Event()
    disconnected = asyncio.Event()

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        if started.is_set():
            reply(writer, json.dumps(OUTLINE).encode())
        else:
            started.set()
            await asyncio.wait_for(reader.read(), BOUND)
            disconnected.set()

    async with (
        peer(handle) as api,
        KoraClient(api.url, CREDENTIAL, max_connections=1) as client,
    ):
        pending = asyncio.create_task(client.attempt_trace("team", RUN, ATTEMPT))
        await asyncio.wait_for(started.wait(), BOUND)

        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        await asyncio.wait_for(disconnected.wait(), BOUND)
        recovered = await client.attempt_trace("team", RUN, ATTEMPT)

    assert recovered.document == OUTLINE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"node_path": "bad path"},
        {"attempt_number": 0},
        {"schema_digest": "invalid"},
        {"sections": {}},
        {
            "spans": [
                {
                    "span_id": ATTEMPT,
                    "parent_span_id": None,
                    "kind": "attempt",
                    "name": "check",
                    "status": "error",
                    "started_at": "2026-02-30T12:00:00Z",
                    "ended_at": None,
                    "duration_ms": None,
                }
            ]
        },
        {"validation_diagnosis": {"stage": "schema", "rule": "type"}},
        {"validation_diagnosis": {**DIAGNOSIS, "rule": "unexpected"}},
        {"validation_diagnosis": {**DIAGNOSIS, "expected": "private"}},
        {"validation_diagnosis": {**DIAGNOSIS, "instance_path": "not-a-pointer"}},
    ],
)
async def test_invalid_outline_is_withheld(change: JsonObject) -> None:
    document: JsonObject = {**OUTLINE, **change}

    async with trace_peer(document) as (url, _), KoraClient(url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as caught:
            await client.attempt_trace("team", RUN, ATTEMPT)

    assert caught.value.reason is Failure.SCHEMA
    assert "private" not in str(caught.value)

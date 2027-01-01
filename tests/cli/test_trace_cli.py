import asyncio
import json
import shlex
from dataclasses import dataclass

import pytest

from kora.__main__ import main
from kora.cli.output import failure_message
from kora.ir.json import JsonObject, JsonValue
from kora.ir.node import ErrorClass, ExecutionFailureReason
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.client.test_trace_sdk import (
    ATTEMPT,
    OUTLINE,
    PATH,
    PROMPT,
    RAW,
    RUN,
    TURNS,
    UNAVAILABLE,
    VALIDATION,
    trace_peer,
)

OTHER = "att_" + "3" * 26
VERSION = "gv_" + "4" * 26
EVENTS = f"/api/v1/namespaces/team/runs/{RUN}/events"
COMMAND = ["trace", RUN, "--namespace", "team"]


def environment(url: str) -> dict[str, str]:
    return {"KORA_URL": url, "KORA_TOKEN": CREDENTIAL}


def events(*items: tuple[str, str | None], cursor: str | None = None) -> JsonObject:
    instant = "2026-12-18T09:00:00.000000Z"
    rows: list[JsonValue] = [
        {
            "id": "event_" + str(7 - index) * 26,
            "kind": kind,
            "actor": {"kind": "system", "component": "scheduler"},
            "at": instant,
            "run_id": RUN,
            "node_instance_id": None,
            "attempt_id": attempt,
        }
        for index, (kind, attempt) in enumerate(items)
    ]
    return {
        "graph": "test",
        "graph_version_id": VERSION,
        "graph_version_number": 1,
        "items": rows,
        "observed_at": instant,
        "next_cursor": cursor,
    }


@pytest.mark.asyncio
async def test_failure_discovery_follows_older_pages_and_explains_the_field() -> None:
    head = events(("run.failed", None), ("attempt.cancelled", OTHER), cursor="older")
    tail = events(("attempt.failed", ATTEMPT), ("attempt.failed", OTHER))

    async with trace_peer(head, tail, OUTLINE) as (url, paths):
        result = await kora(COMMAND, environment(url))

    assert result.code == 0
    assert paths == [
        f"GET {EVENTS} HTTP/1.1",
        f"GET {EVENTS}?cursor=older HTTP/1.1",
        f"GET {PATH}?view=outline HTTP/1.1",
    ]
    for phrase in (
        ATTEMPT,
        "loop@2.check",
        "request_state: prepared",
        "turns: unavailable",
        "stage=schema rule=type",
        "instance_path: /items/2/count",
        "expected: integer",
        "actual: number",
    ):
        assert phrase in result.stdout.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
@pytest.mark.parametrize("error_class", ["config_error", "harness_error"])
async def test_remote_claude_trace_omits_personal_sign_in_advice(
    harness: str, error_class: str
) -> None:
    body: JsonObject = {
        **OUTLINE,
        "harness": harness,
        "error_class": error_class,
        "request_state": "unknown",
        "validation_diagnosis": None,
    }

    async with trace_peer(body) as (url, paths):
        result = await kora([*COMMAND, "--attempt", ATTEMPT], environment(url))

    assert result.code == 0
    assert len(paths) == 1
    assert error_class.encode() in result.stdout
    assert b"claude auth status" not in result.stdout
    assert b"standalone.personal_harness_failed" not in result.stdout


@pytest.mark.asyncio
async def test_success_uses_latest_attempt_instead_of_earlier_failure() -> None:
    history = events(
        ("run.succeeded", None),
        ("attempt.succeeded", ATTEMPT),
        ("attempt.failed", OTHER),
    )
    body: JsonObject = {
        **OUTLINE,
        "status": "succeeded",
        "error_class": None,
        "validation_diagnosis": None,
    }

    async with trace_peer(history, body) as (url, paths):
        result = await kora([*COMMAND, "--json"], environment(url))

    assert result.code == 0
    assert result.stderr == b""
    assert json.loads(result.stdout) == body
    assert paths[-1] == f"GET {PATH}?view=outline HTTP/1.1"


@pytest.mark.asyncio
async def test_no_attempt_explains_how_to_find_one() -> None:
    history = events(("run.started", None))

    async with trace_peer(history) as (url, paths):
        result = await kora([*COMMAND, "--json"], environment(url))

    assert result.code == 1
    assert paths == [f"GET {EVENTS} HTTP/1.1"]
    error = json.loads(result.stdout)["error"]
    assert error["details"]["reason"] == "no_attempt"
    assert f"kora events {RUN} --namespace team" in error["message"]


@pytest.mark.asyncio
async def test_prompt_hint_pins_scope_and_quotes_untrusted_text() -> None:
    args = [*COMMAND, "--attempt", ATTEMPT, "--view", "prompt", "--max-bytes", "1024"]
    body: JsonObject = {**PROMPT, "next_cursor": "page;2"}

    async with trace_peer(body, UNAVAILABLE) as (url, paths):
        result = await kora(args, environment(url))
        text = result.stdout.decode()
        hint = text.partition("Continue with ")[2]
        following = await kora([*shlex.split(hint)[1:], "--json"], environment(url))

    assert result.code == 0
    assert "private prompt π" in text
    assert "\x1b" not in text
    assert "Resolved inputs" in text
    assert "--cursor 'page;2'" in hint
    assert paths == [
        f"GET {PATH}?view=prompt&max_bytes=1024 HTTP/1.1",
        f"GET {PATH}?view=prompt&cursor=page%3B2&max_bytes=1024 HTTP/1.1",
    ]
    assert following.code == 1
    assert json.loads(following.stdout) == UNAVAILABLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (VALIDATION, ("invalid_json", "line: 3", "column: 5")),
        (RAW, ("candidate 0", "masked=True", "answer")),
        (TURNS, ("tool_result", "call-1", "private turn", "error=True")),
    ],
)
async def test_explicit_attempt_renders_sections(
    body: JsonObject, expected: tuple[str, ...]
) -> None:
    args = [*COMMAND, "--attempt", ATTEMPT, "--view", str(body["view"])]

    async with trace_peer(body) as (url, paths):
        result = await kora(args, environment(url))

    assert result.code == 0
    assert len(paths) == 1
    assert all(item in result.stdout.decode() for item in expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--attempt", "../private"),
        ("--limit", "0"),
        ("--limit", "1"),
        ("--view", "private"),
        ("--max-bytes", "private"),
        ("--cursor", "private"),
    ],
)
async def test_invalid_trace_options_precede_settings(flag: str, value: str) -> None:
    args = [*COMMAND, flag, value, "--json"]

    result = await kora(args, {})

    assert result.code == 2
    assert json.loads(result.stdout)["error"]["code"] == "API003"
    assert b"private" not in result.stdout + result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "cancelled"])
async def test_accepted_terminal_run_never_suggests_waiting_again(status: str) -> None:
    args = ["trigger", "test", "--namespace", "team", "--wait"]
    accepted = {
        "outcome": "accepted",
        "status": "pending",
        "run_id": RUN,
        "graph_version_id": VERSION,
    }
    conflict = {
        "error": {
            "code": "API002",
            "message": "No successful result.",
            "location": None,
            "retryable": False,
            "request_id": "req_trace",
            "details": {
                "reason": f"run_{status}",
                "next_action": "check_runs_or_events",
            },
        }
    }

    async def handle(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        if request.startswith(b"POST "):
            reply(writer, json.dumps(accepted).encode())
        elif b"/events " in request:
            reply(writer, json.dumps(events((f"run.{status}", None))).encode())
        else:
            reply(writer, json.dumps(conflict).encode(), b"HTTP/1.1 409 Conflict")

    async with peer(handle) as api:
        human = await kora(args, environment(api.url))
        machine = await kora([*args, "--json"], environment(api.url))

    assert human.code == machine.code == 1
    hint = json.loads(machine.stdout)["error"]["details"]["recovery_hint"]
    assert f"kora trace {RUN} --namespace team" in hint
    assert hint in human.stderr.decode()
    assert "--wait" not in hint


@pytest.mark.asyncio
async def test_attempt_discovery_rejects_a_repeated_cursor() -> None:
    page = events(("run.started", None), cursor="stuck")

    async with trace_peer(page, page) as (url, paths):
        result = await kora([*COMMAND, "--json"], environment(url))

    assert result.code == 1
    assert json.loads(result.stdout)["error"]["code"] == "CLT003"
    assert len(paths) == 2


@pytest.mark.asyncio
async def test_embedded_trace_uses_the_supplied_environment(
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = ["trace", RUN, "--attempt", ATTEMPT, "--json"]
    async with trace_peer(OUTLINE) as (url, paths):
        env = {**environment(url), "KORA_NAMESPACE": "team"}

        code = await asyncio.to_thread(main, args, env)
        output = capsys.readouterr()

    assert code == 0
    assert paths == [f"GET {PATH}?view=outline HTTP/1.1"]
    assert output.err == ""
    assert json.loads(output.out) == OUTLINE


@pytest.mark.asyncio
@pytest.mark.parametrize("has_attempt", [True, False])
async def test_trace_explains_a_failed_branch_without_an_attempt(
    has_attempt: bool,
) -> None:
    history = events(("run.failed", None), ("node.failed", None))
    rows = history["items"]
    assert isinstance(rows, list)
    assert isinstance(rows[1], dict)
    rows[1].update(node_path="choose", reason="cel_bound_exceeded")
    body: JsonObject = {**OUTLINE, "status": "succeeded", "error_class": None}
    if has_attempt:
        earlier = events(("attempt.succeeded", ATTEMPT))["items"]
        assert isinstance(earlier, list)
        rows.extend(earlier)

    async with trace_peer(history, body) as (url, paths):
        result = await kora(COMMAND, environment(url))

    text = (result.stdout + result.stderr).decode()
    assert result.code == (0 if has_attempt else 1)
    assert len(paths) == (2 if has_attempt else 1)
    assert "Run status: failed" in text
    assert "choose failed without an attempt" in text
    assert "cel_bound_exceeded" in text
    assert ("Attempt status: succeeded" in text) is has_attempt


COMMAND_OUTLINE: JsonObject = {
    **OUTLINE,
    "node_path": "verify",
    "node_kind": "command",
    "status": "failed",
    "error_class": "command_failed",
    "request_state": "unavailable",
    "harness": None,
    "model": None,
    "sections": {
        name: {
            "availability": "unavailable",
            "source_bytes": None,
            "retained_bytes": None,
            "digest": None,
        }
        for name in ("prompt", "validation", "raw_output", "turns")
    },
    "validation_diagnosis": None,
    "next_recommended_view": None,
}


@dataclass(frozen=True)
class EventRow:
    kind: str
    attempt_id: str | None = None
    node_path: str | None = None
    reason: str | None = None
    node_instance_id: str | None = None


def event_page(*specs: EventRow, cursor: str | None = None) -> JsonObject:
    page = events(*((spec.kind, spec.attempt_id) for spec in specs), cursor=cursor)
    rows = page["items"]
    assert isinstance(rows, list)
    for row, spec in zip(rows, specs, strict=True):
        assert isinstance(row, dict)
        if spec.node_instance_id is not None:
            row["node_instance_id"] = spec.node_instance_id
        if spec.node_path is not None:
            row["node_path"] = spec.node_path
        if spec.reason is not None:
            row["reason"] = spec.reason
    return page


def test_failure_message_distinguishes_nonzero_exit_from_generic_command_failed() -> (
    None
):
    nonzero = failure_message(ExecutionFailureReason.NONZERO_EXIT)
    generic = failure_message(ErrorClass.COMMAND_FAILED)

    assert "failure_reason: nonzero_exit" in nonzero
    assert "The step process exited with a nonzero status." in nonzero
    assert "Command steps do not record output in attempt trace." in nonzero
    assert "The command exited" not in nonzero
    assert "command profile" not in nonzero
    assert "kora events" not in nonzero
    assert "kora artifacts" not in nonzero
    assert generic == "  failure_reason: command_failed"


@pytest.mark.asyncio
async def test_trace_outline_explains_command_nonzero_exit_only_when_confirmed() -> (
    None
):
    agent_outline: JsonObject = {
        **OUTLINE,
        "node_path": "review",
        "node_kind": "agent",
        "status": "failed",
        "error_class": "harness_error",
        "request_state": "unknown",
        "validation_diagnosis": None,
        "next_recommended_view": None,
    }
    older = "att_" + "5" * 26
    confirmed = event_page(
        EventRow("run.failed"),
        EventRow("node.failed", ATTEMPT, "verify", "command_failed"),
        EventRow("attempt.failed", ATTEMPT, "verify", "nonzero_exit"),
    )
    agent_nonzero = event_page(
        EventRow("run.failed"),
        EventRow("node.failed", ATTEMPT, "review", "harness_error"),
        EventRow("attempt.failed", ATTEMPT, "review", "nonzero_exit"),
    )
    mismatch = event_page(
        EventRow("run.failed"),
        EventRow("node.failed", ATTEMPT, "verify", "worker_shutdown"),
        EventRow("attempt.failed", ATTEMPT, "verify", "nonzero_exit"),
    )
    stale = event_page(
        EventRow("run.failed"),
        EventRow("node.failed", ATTEMPT, "verify", "command_failed"),
        EventRow("attempt.failed", ATTEMPT, "verify", "command_failed"),
        EventRow("attempt.failed", older, "verify", "nonzero_exit"),
    )

    async with trace_peer(
        confirmed,
        COMMAND_OUTLINE,
        agent_nonzero,
        agent_outline,
        mismatch,
        COMMAND_OUTLINE,
        stale,
        COMMAND_OUTLINE,
        COMMAND_OUTLINE,
    ) as (url, _):
        env = environment(url)
        with_reason = await kora(COMMAND, env)
        with_agent = await kora(COMMAND, env)
        with_mismatch = await kora(COMMAND, env)
        with_stale = await kora(COMMAND, env)
        direct = await kora([*COMMAND, "--attempt", ATTEMPT], env)

    confirmed_text = with_reason.stdout.decode()
    agent_text = with_agent.stdout.decode()
    mismatch_text = with_mismatch.stdout.decode()
    stale_text = with_stale.stdout.decode()
    direct_text = direct.stdout.decode()
    assert (
        with_reason.code
        == with_agent.code
        == with_mismatch.code
        == with_stale.code
        == direct.code
        == 0
    )
    assert "verify (command)" in confirmed_text
    assert "error_class: command_failed" in confirmed_text
    assert "Command exited with nonzero_exit; output is not recorded" in confirmed_text
    assert "Check the command profile, review the code" in confirmed_text
    assert (
        "reproduce manually in isolation using the recorded revision" in confirmed_text
    )
    assert "review (agent)" in agent_text
    assert "error_class: harness_error" in agent_text
    assert "command profile" not in agent_text
    assert "Command output is not recorded" not in agent_text
    for neutral in (mismatch_text, stale_text, direct_text):
        assert "verify (command)" in neutral
        assert "error_class: command_failed" in neutral
        assert "Command output is not recorded in attempt trace." in neutral
        assert "nonzero_exit" not in neutral
        assert "command profile" not in neutral


@pytest.mark.asyncio
async def test_trace_outline_neutral_on_cross_page_conflict_and_retry() -> None:
    first_node = "node_" + "1" * 26
    second_node = "node_" + "2" * 26
    older = "att_" + "5" * 26
    conflict_page_1 = event_page(
        EventRow("run.failed"),
        EventRow("node.failed", None, "other", "harness_error", first_node),
        EventRow("node.failed", None, "verify", "worker_shutdown", second_node),
        cursor="page-2",
    )
    conflict_page_2 = event_page(
        EventRow("node.failed", ATTEMPT, "verify", "command_failed", second_node),
        EventRow("attempt.failed", ATTEMPT, "verify", "nonzero_exit", second_node),
    )
    attempt_only_page_2 = event_page(
        EventRow("attempt.failed", ATTEMPT, "verify", "nonzero_exit", second_node),
    )
    retry_incomplete = event_page(
        EventRow("run.failed"),
        EventRow("node.failed", ATTEMPT, "verify", "command_failed", second_node),
        EventRow("attempt.failed", older, "verify", "nonzero_exit", second_node),
        cursor="unused-page",
    )

    async with trace_peer(
        conflict_page_1,
        conflict_page_2,
        COMMAND_OUTLINE,
        conflict_page_1,
        attempt_only_page_2,
        COMMAND_OUTLINE,
        retry_incomplete,
        COMMAND_OUTLINE,
    ) as (url, paths):
        env = environment(url)
        cross_page_conflict = await kora(COMMAND, env)
        cross_page_attempt_only = await kora(COMMAND, env)
        incomplete_retry = await kora(COMMAND, env)

    for result in (cross_page_conflict, cross_page_attempt_only, incomplete_retry):
        text = result.stdout.decode()
        assert result.code == 0
        assert "verify (command)" in text
        assert "error_class: command_failed" in text
        assert "Command output is not recorded in attempt trace." in text
        assert "nonzero_exit" not in text
        assert "command profile" not in text
    assert paths == [
        f"GET {EVENTS} HTTP/1.1",
        f"GET {EVENTS}?cursor=page-2 HTTP/1.1",
        f"GET {PATH}?view=outline HTTP/1.1",
        f"GET {EVENTS} HTTP/1.1",
        f"GET {EVENTS}?cursor=page-2 HTTP/1.1",
        f"GET {PATH}?view=outline HTTP/1.1",
        f"GET {EVENTS} HTTP/1.1",
        f"GET {PATH}?view=outline HTTP/1.1",
    ]


def _span(
    span_id: str,
    *,
    kind: str = "attempt",
    parent_span_id: str | None = None,
    status: str = "ok",
    duration_ms: int | None = 42,
    started_at: str | None = "2026-12-18T09:00:00.000000Z",
    ended_at: str | None = "2026-12-18T09:00:00.042000Z",
) -> JsonObject:
    return {
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "kind": kind,
        "name": "verify",
        "status": status,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_ms": duration_ms,
    }


EMPTY_SECTIONS: dict[str, JsonValue] = {
    name: {
        "availability": "unavailable",
        "source_bytes": None,
        "retained_bytes": None,
        "digest": None,
    }
    for name in ("prompt", "validation", "raw_output", "turns")
}

PLAIN_COMMAND_OUTLINE: JsonObject = {
    **COMMAND_OUTLINE,
    "status": "succeeded",
    "error_class": None,
    "harness_wrapper_note": None,
    "instruction_digest": None,
    "schema_digest": None,
    "sections": EMPTY_SECTIONS,
    "turn_count": None,
    "tool_call_count": None,
    "spans": [],
}


@pytest.mark.asyncio
async def test_plain_command_outline_shows_duration_and_preserves_json_and_hints() -> (
    None
):
    succeeded: JsonObject = {
        **PLAIN_COMMAND_OUTLINE,
        "spans": [
            _span("root", duration_ms=0),
            _span("child", kind="validation", parent_span_id="root", duration_ms=15),
        ],
    }
    cancelled: JsonObject = {
        **PLAIN_COMMAND_OUTLINE,
        "status": "cancelled",
        "spans": [_span("root", status="cancelled", duration_ms=18)],
    }
    failed_nonzero: JsonObject = {
        **PLAIN_COMMAND_OUTLINE,
        "status": "failed",
        "error_class": "command_failed",
        "spans": [_span("root", status="error", duration_ms=73)],
    }
    confirmed = event_page(
        EventRow("run.failed"),
        EventRow("node.failed", ATTEMPT, "verify", "command_failed"),
        EventRow("attempt.failed", ATTEMPT, "verify", "nonzero_exit"),
    )

    async with trace_peer(
        succeeded,
        succeeded,
        cancelled,
        confirmed,
        failed_nonzero,
        failed_nonzero,
    ) as (url, _):
        env = environment(url)
        ok_text = await kora([*COMMAND, "--attempt", ATTEMPT], env)
        ok_json = await kora([*COMMAND, "--attempt", ATTEMPT, "--json"], env)
        cancelled_text = await kora([*COMMAND, "--attempt", ATTEMPT], env)
        nonzero_text = await kora(COMMAND, env)
        neutral_failed = await kora([*COMMAND, "--attempt", ATTEMPT], env)

    for result in (ok_text, ok_json, cancelled_text, nonzero_text, neutral_failed):
        assert result.code == 0
    assert json.loads(ok_json.stdout) == succeeded
    ok_out = ok_text.stdout.decode()
    assert "Attempt duration: 0 ms" in ok_out
    assert (
        "Command output is not recorded in attempt trace. "
        "Check saved artifacts if any are available." in ok_out
    )
    assert "unavailable" not in ok_out
    cancel_out = cancelled_text.stdout.decode()
    assert "Attempt status: cancelled" in cancel_out
    assert "Attempt duration: 18 ms" in cancel_out
    assert "Check saved artifacts if any are available." in cancel_out
    assert "unavailable" not in cancel_out
    nonzero_out = nonzero_text.stdout.decode()
    assert "Attempt duration: 73 ms" in nonzero_out
    assert "Command exited with nonzero_exit; output is not recorded" in nonzero_out
    assert "Check saved artifacts" not in nonzero_out
    assert "unavailable" not in nonzero_out
    failed_out = neutral_failed.stdout.decode()
    assert "Attempt duration: 73 ms" in failed_out
    assert (
        "Command output is not recorded in attempt trace. "
        "Check kora events for the recorded failure reason." in failed_out
    )
    assert "Check saved artifacts" not in failed_out
    assert "unavailable" not in failed_out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spans",
    [
        [],
        [_span("root", duration_ms=None)],
        [_span("child", parent_span_id="parent", duration_ms=25)],
        [_span("other", kind="validation", duration_ms=25)],
        [_span("first", duration_ms=10), _span("second", duration_ms=20)],
        [_span("first", duration_ms=10), _span("second", duration_ms=None)],
    ],
)
async def test_plain_command_outline_reports_unrecorded_or_ambiguous_duration(
    spans: list[JsonObject],
) -> None:
    body: JsonObject = {**PLAIN_COMMAND_OUTLINE, "spans": list(spans)}

    async with trace_peer(body) as (url, paths):
        result = await kora([*COMMAND, "--attempt", ATTEMPT], environment(url))

    text = result.stdout.decode()
    assert result.code == 0
    assert paths == [f"GET {PATH}?view=outline HTTP/1.1"]
    assert "Attempt duration: not recorded" in text
    assert " ms" not in text
    assert "unavailable" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch",
    [
        {"node_kind": "agent"},
        {"node_kind": "unknown"},
        {"request_state": "unknown"},
        {"harness": "codex"},
        {"model": "example"},
        {"instruction_digest": "a" * 64},
        {"schema_digest": "b" * 64},
        {"harness_wrapper_note": "Wrapper note."},
        {"turn_count": 1},
        {"tool_call_count": 2},
        {"next_recommended_view": "prompt"},
        {
            "sections": {
                **EMPTY_SECTIONS,
                "validation": {
                    "availability": "present",
                    "source_bytes": None,
                    "retained_bytes": None,
                    "digest": None,
                },
            },
            "validation_diagnosis": OUTLINE["validation_diagnosis"],
        },
        {
            "sections": {
                **EMPTY_SECTIONS,
                "raw_output": {
                    "availability": "expired",
                    "source_bytes": None,
                    "retained_bytes": None,
                    "digest": None,
                },
            }
        },
        {
            "sections": {
                **EMPTY_SECTIONS,
                "prompt": {
                    "availability": "unavailable",
                    "source_bytes": 12,
                    "retained_bytes": None,
                    "digest": None,
                },
            }
        },
    ],
)
async def test_non_empty_or_non_command_outline_keeps_full_text_sections(
    patch: JsonObject,
) -> None:
    body: JsonObject = {**PLAIN_COMMAND_OUTLINE, **patch}

    async with trace_peer(body) as (url, _):
        result = await kora([*COMMAND, "--attempt", ATTEMPT], environment(url))

    text = result.stdout.decode()
    assert result.code == 0
    assert "request_state:" in text
    assert "prompt:" in text
    assert "Attempt duration:" not in text

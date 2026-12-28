import shlex
from collections.abc import Mapping
from pathlib import Path

from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_path_id
from kora.cli.graphs import report
from kora.cli.output import human_json, invalid_argument, safe_text
from kora.cli.wait import RunTarget, state_option
from kora.client import ClientError, KoraClient
from kora.client.attempt_trace import TraceOptions, trace_issue
from kora.client.errors import Failure
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    NAMESPACE_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import SavedAttemptTrace
from kora.models.attempt_trace import TracePage, ValidationDiagnosis
from kora.models.run_events import AttemptIdentity
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.trace.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora trace finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


class TraceSelection(TraceOptions):
    attempt_id: AttemptIdentity | None = None


async def _discover(client: KoraClient, target: RunTarget, as_json: bool) -> str:
    latest = None
    succeeded = False
    cursor = None
    seen: set[str] = set()
    while True:
        page = (
            await client.list_run_events(target.namespace, target.run_id, cursor=cursor)
        ).response
        succeeded |= any(event.kind == "run.succeeded" for event in page.items)
        for event in page.items:
            if event.attempt_id is None:
                continue
            if succeeded or event.kind in ("attempt.failed", "node.failed"):
                return event.attempt_id
            if latest is None:
                latest = event.attempt_id
        cursor = page.next_cursor
        if cursor is None:
            break
        if cursor in seen:
            raise ClientError(Failure.SCHEMA)
        seen.add(cursor)
    if latest is not None:
        return latest
    invalid_argument(
        f"No attempt recorded yet. Check kora events {target.arguments()} "
        "and retry with --attempt when an attempt ID appears.",
        as_json,
        exit_code=1,
        code="API001",
        details={"reason": "no_attempt", "run_id": target.run_id},
    )


def _diagnosis(diagnosis: ValidationDiagnosis | None) -> list[str]:
    if diagnosis is None:
        return ["No validation diagnosis recorded."]
    lines = [f"Validation: stage={diagnosis.stage} rule={safe_text(diagnosis.rule)}"]
    if diagnosis.instance_path is not None:
        lines.append(
            f"  instance_path: {safe_text(diagnosis.instance_path) or '(root)'}"
        )
    if diagnosis.expected is not None:
        lines.append(f"  expected: {safe_text(diagnosis.expected)}")
    if diagnosis.actual is not None:
        lines.append(f"  actual: {diagnosis.actual}")
    if diagnosis.line is not None:
        lines.append(f"  line: {diagnosis.line}")
    if diagnosis.column is not None:
        lines.append(f"  column: {diagnosis.column}")
    return lines


def _summary(
    result: SavedAttemptTrace, options: TraceOptions, directory: Path | None
) -> str:
    trace = result.response
    lines = [
        f"{trace.namespace}  {trace.run_id}  {trace.attempt_id}  {trace.status}",
        f"{safe_text(trace.node_path)} ({safe_text(trace.node_kind)})  "
        f"attempt {trace.attempt_number}  subgraph round {trace.subgraph_attempt}",
    ]
    if trace.error_class is not None:
        lines.append(f"error_class: {safe_text(trace.error_class)}")
    if trace.view == "outline" or trace.view == "prompt":
        lines.append(f"request_state: {trace.request_state}")
        if trace.harness_wrapper_note:
            lines.append(safe_text(trace.harness_wrapper_note))
    if trace.view == "outline":
        if trace.harness == "claude" and trace.error_class == "config_error":
            lines.append(
                "For Personal, check Claude Code sign-in with claude auth status."
            )
        for name, status in trace.sections.items():
            lines.append(f"{name}: {status.availability}")
        if trace.validation_diagnosis is not None:
            lines.extend(_diagnosis(trace.validation_diagnosis))
    elif trace.view == "validation":
        lines.extend(_diagnosis(trace.diagnosis))
    elif trace.view == "prompt":
        lines.append(f"prompt_chunk ({trace.offset_bytes}/{trace.total_bytes} bytes):")
        lines.append(human_json(trace.prompt_chunk))
        if trace.resolved_inputs_truncated:
            lines.append("Resolved inputs truncated.")
        elif trace.resolved_inputs is not None:
            lines.append(f"Resolved inputs: {human_json(trace.resolved_inputs)}")
    elif trace.view == "raw_output":
        lines.append(
            f"Raw output candidate {trace.candidate_index} ({trace.availability}, "
            f"masked={trace.masked}, "
            f"offset {trace.offset_bytes}/{trace.total_bytes} bytes):"
        )
        lines.append(human_json(trace.content_chunk))
    else:
        lines.append(f"Turns: {trace.availability}")
        for turn in trace.turns:
            lines.append(
                f"{turn.seq} {turn.role} {turn.kind}  "
                f"tool={human_json(turn.tool_name)} call_id={human_json(turn.call_id)} "
                f"error={turn.is_error} masked={turn.masked} truncated={turn.truncated}"
            )
            lines.append(human_json(turn.text))
    if isinstance(trace, TracePage):
        if trace.truncated:
            lines.append("Truncated.")
        if trace.next_cursor:
            command = (
                f"kora trace {trace.run_id} --attempt {trace.attempt_id} "
                f"--namespace {trace.namespace}{state_option(directory)} "
                f"--view {trace.view} --cursor {shlex.quote(trace.next_cursor)}"
            )
            if options.limit is not None:
                command += f" --limit {options.limit}"
            if options.max_bytes is not None:
                command += f" --max-bytes {options.max_bytes}"
            lines.append(f"Continue with {command}")
    return "\n".join(lines)


def _number(value: str | None) -> int | str | None:
    if value and len(value) <= 6 and value.isascii() and value.isdecimal():
        return int(value)
    return value


def trace_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    attempt: str | None,
    view: str,
    cursor: str | None,
    limit: str | None,
    max_bytes: str | None,
    namespace: str | None,
    as_json: bool,
) -> None:
    check_path_id("run_id", run_id, as_json)
    check_namespace(
        namespace if namespace is not None else environment.get(NAMESPACE_VARIABLE),
        as_json,
    )
    try:
        options = TraceSelection.model_validate(
            {
                "attempt_id": attempt,
                "view": view,
                "cursor": cursor,
                "limit": _number(limit),
                "max_bytes": _number(max_bytes),
            }
        )
    except ValidationError as error:
        issue = trace_issue(error)
        invalid_argument(issue.message, as_json, details=issue.details)

    directory = None

    async def call() -> SavedAttemptTrace:
        nonlocal directory
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        directory = settings.state_dir
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            selected = options.attempt_id or await _discover(
                client, RunTarget(run_id, ns, directory), as_json
            )
            return await client.attempt_trace(
                ns,
                run_id,
                selected,
                view=options.view,
                cursor=options.cursor,
                limit=options.limit,
                max_bytes=options.max_bytes,
            )

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: _summary(result, options, directory),
        lambda result: result.document,
        api_hints={
            "API005": "Reading an attempt trace requires transcript access.",
            "API001.trace_expired": "The retention period for this evidence has ended.",
            "API001.trace_unavailable": "Inspect the outline for available sections.",
        },
    )

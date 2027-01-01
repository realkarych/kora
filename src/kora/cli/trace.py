import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_path_id
from kora.cli.graphs import report
from kora.cli.output import failure_message, human_json, invalid_argument, safe_text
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
from kora.ir.node import ErrorClass, EventReason, ExecutionFailureReason
from kora.models.attempt_trace import (
    AttemptTraceOutlineResponse,
    TracePage,
    TraceSpanSummary,
    ValidationDiagnosis,
)
from kora.models.run_events import AttemptIdentity, RunEvent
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


@dataclass
class RunContext:
    status: str | None = None
    failure: RunEvent | None = None
    attempt_reason: EventReason | None = None

    def lines(self) -> list[str]:
        lines = [f"Run status: {self.status}"] if self.status else []
        if self.failure is not None:
            lines.append(
                f"Node {self.failure.node_path or '?'} failed without an attempt."
            )
            if self.failure.failure_reason is not None:
                lines.append(failure_message(self.failure.failure_reason))
        return lines


_COMMAND_STEP_REASONS = (
    None,
    ErrorClass.COMMAND_FAILED,
    ExecutionFailureReason.NONZERO_EXIT,
)
_MAX_CONFLICT_NODES = 64


def _command_attempt_reason(
    events: Sequence[RunEvent],
    event: RunEvent,
    conflicting_nodes: set[str],
    conflict_overflow: bool,
) -> EventReason | None:
    if conflict_overflow:
        return None
    if conflicting_nodes and (
        event.node_instance_id is None or event.node_instance_id in conflicting_nodes
    ):
        return None
    attempt_fail = next(
        (
            item
            for item in events
            if item.kind == "attempt.failed" and item.attempt_id == event.attempt_id
        ),
        None,
    )
    step_fail = next(
        (
            item
            for item in events
            if item.kind == "node.failed" and item.attempt_id == event.attempt_id
        ),
        None,
    )
    if (
        attempt_fail is None
        or step_fail is None
        or step_fail.failure_reason not in _COMMAND_STEP_REASONS
    ):
        return None
    return attempt_fail.failure_reason


async def _discover(
    client: KoraClient, target: RunTarget, as_json: bool, context: RunContext
) -> str:
    latest = None
    cursor = None
    seen: set[str] = set()
    conflicting_nodes: set[str] = set()
    conflict_overflow = False
    while True:
        page = (
            await client.list_run_events(target.namespace, target.run_id, cursor=cursor)
        ).response
        for event in page.items:
            if event.kind in ("run.succeeded", "run.failed", "run.cancelled"):
                context.status = event.kind.removeprefix("run.")
            if (
                event.kind == "node.failed"
                and event.attempt_id is None
                and context.failure is None
            ):
                context.failure = event
            if (
                event.kind == "node.failed"
                and event.failure_reason not in _COMMAND_STEP_REASONS
            ):
                if event.node_instance_id is None:
                    conflict_overflow = True
                elif event.node_instance_id not in conflicting_nodes:
                    if len(conflicting_nodes) >= _MAX_CONFLICT_NODES:
                        conflict_overflow = True
                    else:
                        conflicting_nodes.add(event.node_instance_id)
        for event in page.items:
            if event.attempt_id is None:
                continue
            if context.status == "succeeded" or event.kind in (
                "attempt.failed",
                "node.failed",
            ):
                if event.kind in ("attempt.failed", "node.failed"):
                    context.attempt_reason = _command_attempt_reason(
                        page.items, event, conflicting_nodes, conflict_overflow
                    )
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
    if context.failure is not None:
        invalid_argument(
            "\n".join(context.lines()),
            as_json,
            exit_code=1,
            code="API001",
            details={
                "reason": "no_attempt",
                "run_id": target.run_id,
                "node_path": context.failure.node_path,
                "failure_reason": context.failure.failure_reason,
            },
        )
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


def _plain_command_outline(trace: AttemptTraceOutlineResponse) -> bool:
    return (
        trace.node_kind == "command"
        and trace.request_state == "unavailable"
        and trace.harness is None
        and trace.model is None
        and trace.instruction_digest is None
        and trace.schema_digest is None
        and trace.harness_wrapper_note is None
        and trace.validation_diagnosis is None
        and trace.turn_count is None
        and trace.tool_call_count is None
        and trace.next_recommended_view is None
        and all(
            status.availability == "unavailable"
            and status.source_bytes is None
            and status.retained_bytes is None
            and status.digest is None
            for status in trace.sections.values()
        )
    )


def _attempt_duration_ms(spans: Sequence[TraceSpanSummary]) -> int | None:
    roots = [
        span for span in spans if span.kind == "attempt" and span.parent_span_id is None
    ]
    if len(roots) != 1:
        return None
    return roots[0].duration_ms


def _command_failure_hint(context: RunContext) -> str:
    if context.attempt_reason is ExecutionFailureReason.NONZERO_EXIT:
        return (
            "Command exited with nonzero_exit; output is not recorded in "
            "attempt trace. Check the command profile, review the code, "
            "and reproduce manually in isolation using the recorded "
            "revision if present."
        )
    return (
        "Command output is not recorded in attempt trace. "
        "Check kora events for the recorded failure reason."
    )


def _summary(
    result: SavedAttemptTrace,
    options: TraceOptions,
    directory: Path | None,
    context: RunContext,
) -> str:
    trace = result.response
    lines = [
        f"{trace.namespace}  {trace.run_id}",
        *context.lines(),
        f"{trace.attempt_id}  Attempt status: {trace.status}",
        f"{safe_text(trace.node_path)} ({safe_text(trace.node_kind)})  "
        f"attempt {trace.attempt_number}  subgraph round {trace.subgraph_attempt}",
    ]
    if trace.error_class is not None:
        lines.append(f"error_class: {safe_text(trace.error_class)}")
    if trace.view == "outline" and _plain_command_outline(trace):
        duration_ms = _attempt_duration_ms(trace.spans)
        lines.append(
            f"Attempt duration: {duration_ms} ms"
            if duration_ms is not None
            else "Attempt duration: not recorded"
        )
        if trace.status == "failed" and trace.error_class == "command_failed":
            lines.append(_command_failure_hint(context))
        else:
            lines.append(
                "Command output is not recorded in attempt trace. "
                "Check saved artifacts if any are available."
            )
    elif trace.view == "outline":
        lines.append(f"request_state: {trace.request_state}")
        if trace.harness_wrapper_note:
            lines.append(safe_text(trace.harness_wrapper_note))
        if (
            directory is not None
            and trace.harness == "claude"
            and (
                trace.error_class == "config_error"
                or (
                    trace.error_class == "harness_error"
                    and trace.request_state == "unknown"
                )
            )
        ):
            lines.append(
                "Check Claude Code sign-in with claude auth status using the same "
                "executable, user and home directory as the service. "
                "Keep the output private."
            )
        elif (
            directory is not None
            and trace.harness in ("codex", "pi")
            and trace.error_class in ("config_error", "harness_error")
        ):
            client = "Codex" if trace.harness == "codex" else "Pi"
            lines.append(
                "Check the private service.log for standalone.personal_harness_failed "
                f"and verify {client} sign-in and local configuration."
            )
        elif (
            trace.node_kind == "command"
            and trace.status == "failed"
            and trace.error_class == "command_failed"
        ):
            lines.append(_command_failure_hint(context))
        for name, status in trace.sections.items():
            lines.append(f"{name}: {status.availability}")
        if trace.validation_diagnosis is not None:
            lines.extend(_diagnosis(trace.validation_diagnosis))
    elif trace.view == "validation":
        lines.extend(_diagnosis(trace.diagnosis))
    elif trace.view == "prompt":
        lines.append(f"request_state: {trace.request_state}")
        if trace.harness_wrapper_note:
            lines.append(safe_text(trace.harness_wrapper_note))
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
    context = RunContext()

    async def call() -> SavedAttemptTrace:
        nonlocal directory
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        directory = settings.state_dir
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            selected = options.attempt_id or await _discover(
                client, RunTarget(run_id, ns, directory), as_json, context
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
        lambda result: _summary(result, options, directory, context),
        lambda result: result.document,
        api_hints={
            "API005": "Reading an attempt trace requires transcript access.",
            "API001.trace_expired": "The retention period for this evidence has ended.",
            "API001.trace_unavailable": "Inspect the outline for available sections.",
        },
    )

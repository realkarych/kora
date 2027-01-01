import json
import re
from collections.abc import Callable, Iterator, Mapping
from typing import NoReturn

import typer

from kora.client import ApiError
from kora.client.graph_diagnostics import GraphValidationError
from kora.ir.json import JsonValue
from kora.ir.node import ErrorClass, EventReason, ExecutionFailureReason
from kora.observability.policy import truncate

ApiHint = str | Callable[[], str]
MAX_DISPLAYED_FINDINGS = 10
UNSAFE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]"
)


def _escape(match: re.Match[str]) -> str:
    return f"\\u{ord(match[0]):04x}"


def human_json(value: object, *, indent: int | None = None) -> str:
    rendered = json.dumps(value, ensure_ascii=False, indent=indent)
    return "\n".join(UNSAFE.sub(_escape, line) for line in rendered.split("\n"))


def safe_text(text: str) -> str:
    return truncate(UNSAFE.sub(_escape, text[:1024]))


def namespace_option(namespace: str | None) -> str:
    return "" if namespace is None else f" --namespace {safe_text(namespace)}"


def failure_message(reason: EventReason) -> str:
    text = f"  failure_reason: {reason.value}"
    if reason is ExecutionFailureReason.CEL_BOUND_EXCEEDED:
        from kora.cel.cost import DATA_BYTES, DATA_VALUES

        text += (
            f"\n  CEL limits are {DATA_VALUES} values and {DATA_BYTES} bytes. "
            "Reduce the data used by the branch condition."
        )
    elif reason is ErrorClass.CONFIG_ERROR:
        text += (
            "\n  Configuration or client authentication failed. "
            "Inspect kora trace, kora events, and the service log."
        )
    elif reason is ErrorClass.HARNESS_ERROR:
        text += (
            "\n  The agent client could not start, failed, or refused the turn. "
            "Inspect kora trace, kora events, and the service log."
        )
    elif reason is ExecutionFailureReason.NONZERO_EXIT:
        text += (
            "\n  The step process exited with a nonzero status. "
            "Command steps do not record output in attempt trace."
        )
    return text


def _finding_lines(findings: JsonValue) -> Iterator[str]:
    if not isinstance(findings, list):
        return
    for finding in findings[:MAX_DISPLAYED_FINDINGS]:
        if not isinstance(finding, dict):
            continue
        code, message = finding.get("code"), finding.get("message")
        if isinstance(code, str) and isinstance(message, str):
            yield f"  {safe_text(code)}: {safe_text(message)}"


def api_message(error: ApiError, hints: Mapping[str, ApiHint] | None) -> str:
    record = error.body.get("error")
    if not isinstance(record, dict):
        return f"kora: {error.code}: {error}"
    message = record.get("message")
    text = safe_text(message) if isinstance(message, str) else str(error)
    lines = [f"kora: {error.code}: {text}"]
    details = record.get("details")
    hint_key = error.code
    if isinstance(error, GraphValidationError):
        from kora.cli.graph_findings import graph_context

        for issue in error.findings[:MAX_DISPLAYED_FINDINGS]:
            lines.append(f"  {safe_text(issue.code)}: {safe_text(issue.message)}")
            context = graph_context(error.deployment, issue)
            lines.extend(f"    {safe_text(item)}" for item in context)
    elif isinstance(details, dict):
        for key in ("field_path", "rule", "expected", "reason", "next_action"):
            value = details.get(key)
            if isinstance(value, str):
                lines.append(f"  {key}: {safe_text(value)}")
        if error.failure_reason is not None:
            lines.append(failure_message(error.failure_reason))
        reason = details.get("reason")
        if isinstance(reason, str) and hints and f"{error.code}.{reason}" in hints:
            hint_key = f"{error.code}.{reason}"
        lines.extend(_finding_lines(details.get("errors")))
    if hints and hint_key in hints:
        hint = hints[hint_key]
        lines.append(hint if isinstance(hint, str) else hint())
    return "\n".join(lines)


def write_argument_error(
    message: str,
    *,
    details: Mapping[str, object] | None = None,
    code: str = "API003",
    location: str | None = None,
) -> None:
    error: dict[str, object] = {
        "origin": "client",
        "code": code,
        "message": message,
        "location": location,
        "retryable": False,
        "details": details or {},
        "request_id": None,
    }
    typer.echo(json.dumps({"error": error}))


def invalid_argument(
    message: str,
    as_json: bool,
    *,
    exit_code: int = 2,
    details: Mapping[str, object] | None = None,
    code: str = "API003",
    location: str | None = None,
) -> NoReturn:
    if as_json:
        write_argument_error(message, details=details, code=code, location=location)
    else:
        typer.echo(f"kora: {message}", err=True)
    raise typer.Exit(exit_code)

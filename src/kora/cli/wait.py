import asyncio
import shlex
from dataclasses import dataclass
from pathlib import Path

import typer

from kora.cli.output import (
    ApiHint,
    failure_message,
    invalid_argument,
    namespace_option,
    safe_text,
)
from kora.client import ApiError, ClientError, KoraClient
from kora.client.errors import Failure
from kora.client.transport import SavedRunResult
from kora.models.run_events import EventReason, RunEvent

TERMINAL = frozenset({"run.succeeded", "run.failed", "run.cancelled"})


def wait_seconds(wait: bool, timeout: str | None, as_json: bool) -> float | None:
    if timeout is None:
        return 120.0 if wait else None
    if not wait:
        invalid_argument("--timeout requires --wait", as_json)
    try:
        seconds = float(timeout)
    except ValueError:
        seconds = 0.0
    if not 1.0 <= seconds <= 600.0:
        invalid_argument(
            "invalid --timeout (expected 1 to 600 seconds)",
            as_json,
            details={
                "field_path": "timeout",
                "rule": "invalid_timeout",
                "expected": "1 to 600 seconds",
            },
        )
    return seconds


def state_option(directory: Path | None) -> str:
    if directory is None:
        return ""
    path = str(directory)
    displayed = safe_text(path)
    if displayed != path:
        return (
            ' --state-dir "${ORIGINAL_STATE_DIR:?Set ORIGINAL_STATE_DIR '
            'to the original state directory}"'
        )
    return f" --state-dir {shlex.quote(displayed)}"


@dataclass(frozen=True, slots=True)
class RunTarget:
    run_id: str
    namespace: str
    directory: Path | None
    unsuccessful: bool = False

    def arguments(self) -> str:
        return (
            self.run_id
            + namespace_option(self.namespace)
            + state_option(self.directory)
        )

    def recovery(self) -> str:
        run = self.arguments()
        if self.unsuccessful:
            return f"Inspect kora events {run} or kora trace {run}."
        return f"Check kora events {run} or kora result {run} --wait."


class AcceptedRunError(Exception):
    def __init__(self, run: RunTarget, error: ApiError | ClientError) -> None:
        super().__init__(str(error))
        self.run = run
        self.error = error

    def document(self) -> dict[str, object]:
        record: dict[str, object]
        details: dict[str, object]
        if isinstance(self.error, ApiError):
            entry = self.error.body["error"]
            if not isinstance(entry, dict):
                raise ValueError("Invalid API error")
            record = dict(entry)
            values = entry.get("details")
            details = dict(values) if isinstance(values, dict) else {}
        else:
            record = dict(self.error.envelope()["error"])
            details = {"reason": self.error.reason, "outcome": "accepted"}
        details.update(
            run_id=self.run.run_id,
            namespace=self.run.namespace,
            recovery_hint=self.run.recovery(),
        )
        record["details"] = details
        return {"error": record}


def result_hints(
    run_id: str,
    namespace: str | None,
    *,
    waiting: bool = False,
    state_dir: Path | None = None,
) -> dict[str, ApiHint]:
    run = run_id + namespace_option(namespace) + state_option(state_dir)
    hints: dict[str, ApiHint] = {
        "API002.run_in_progress": (
            f"Run is still in progress. Check kora events {run} and retry "
            f"kora result {run} once complete."
        ),
        "API002.run_failed": (
            f"Run failed. Inspect kora events {run}, kora trace {run}, "
            f"kora artifacts {run}, and kora inputs {run}."
        ),
        "API002.run_cancelled": f"Run was cancelled. Inspect kora events {run}.",
        "API001": (
            "Check the run status with kora runs or kora events. "
            "Saved results require a successful run and transcript access."
        ),
        "API011": (
            "Result unavailable. Retry this read. If it persists, check stored "
            "artifacts and any changed command profiles."
        ),
    }
    if waiting:
        hints["API002"] = f"Inspect kora events {run}."
    if state_dir is not None:
        hints["API002.run_failed"] = (
            f"Run failed. Inspect kora events {run} or kora trace {run}."
        )
    return hints


def _same_node(first: RunEvent, second: RunEvent) -> bool:
    if first.attempt_id is not None and second.attempt_id is not None:
        return first.attempt_id == second.attempt_id
    if first.node_instance_id is not None and second.node_instance_id is not None:
        return first.node_instance_id == second.node_instance_id
    return first.node_path is not None and first.node_path == second.node_path


def _node_reason(node: RunEvent, attempts: tuple[RunEvent, ...]) -> EventReason | None:
    if node.failure_reason is not None:
        return node.failure_reason
    for attempt in attempts:
        if attempt.failure_reason is not None and _same_node(node, attempt):
            return attempt.failure_reason
    return None


def _recovered_attempt(attempt: RunEvent, events: tuple[RunEvent, ...]) -> bool:
    for event in events:
        if event is attempt:
            return False
        if event.kind != "node.succeeded":
            continue
        if attempt.node_instance_id is not None and event.node_instance_id is not None:
            if attempt.node_instance_id == event.node_instance_id:
                return True
        elif attempt.node_path is not None and attempt.node_path == event.node_path:
            return True
    return False


def _report_terminal(
    terminal: RunEvent, events: tuple[RunEvent, ...], reported: EventReason | None
) -> None:
    reason = reported or terminal.failure_reason
    node_kind, attempt_kind = (
        ("node.failed", "attempt.failed")
        if terminal.kind == "run.failed"
        else ("node.cancelled", "attempt.cancelled")
    )
    node_events = tuple(
        event
        for event in events
        if event.kind == node_kind and event.node_path is not None
    )
    attempt_events = tuple(
        event
        for event in events
        if event.kind == attempt_kind and event.node_path is not None
    )
    chosen = None
    chosen_reason = None
    if node_events:
        if reason is not None:
            fallback = None
            for event in node_events:
                event_reason = _node_reason(event, attempt_events)
                if event_reason == reason:
                    chosen = event
                    chosen_reason = event_reason
                    break
                if event_reason is None and fallback is None:
                    fallback = event
            if chosen is None and fallback is not None:
                chosen = fallback
        else:
            for event in node_events:
                event_reason = _node_reason(event, attempt_events)
                if event_reason is not None:
                    chosen = event
                    chosen_reason = event_reason
                    break
            if chosen is None:
                chosen = node_events[0]
    else:
        fallback = None
        for event in attempt_events:
            if _recovered_attempt(event, events):
                continue
            event_reason = event.failure_reason
            if reason is not None:
                if event_reason == reason:
                    chosen = event
                    chosen_reason = event_reason
                    break
                if event_reason is None and fallback is None:
                    fallback = event
            else:
                if event_reason is not None:
                    chosen = event
                    chosen_reason = event_reason
                    break
                if fallback is None:
                    fallback = event
        if chosen is None and fallback is not None:
            chosen = fallback
            chosen_reason = fallback.failure_reason
    if reason is None:
        reason = chosen_reason
    path = terminal.node_path or (chosen.node_path if chosen else None)
    if reported is None and reason is not None:
        typer.echo(failure_message(reason), err=True)
    if path is not None:
        typer.echo(f"  node_path: {path}", err=True)


async def wait_for_result(
    client: KoraClient,
    namespace: str,
    run_id: str,
    seconds: float,
    as_json: bool,
    *,
    graph_version: str | None = None,
    state_dir: Path | None = None,
) -> SavedRunResult:
    target = RunTarget(run_id, namespace, state_dir)
    try:
        async with asyncio.timeout(seconds):
            delay = 0.25
            while True:
                page = (await client.list_run_events(namespace, run_id)).response
                if graph_version is not None and page.graph_version_id != graph_version:
                    raise ClientError(Failure.SCHEMA)
                terminal = next(
                    (event for event in page.items if event.kind in TERMINAL), None
                )
                if terminal is not None:
                    if terminal.kind != "run.succeeded":
                        target = RunTarget(
                            run_id, namespace, state_dir, unsuccessful=True
                        )
                    try:
                        result = await client.get_run_result(namespace, run_id)
                    except (
                        ApiError,
                        ClientError,
                        TimeoutError,
                        asyncio.CancelledError,
                    ) as error:
                        if not as_json and terminal.kind != "run.succeeded":
                            _report_terminal(
                                terminal,
                                page.items,
                                error.failure_reason
                                if isinstance(error, ApiError)
                                else None,
                            )
                        raise
                    if (
                        terminal.kind != "run.succeeded"
                        or result.response.graph_version_id != page.graph_version_id
                    ):
                        raise ClientError(Failure.SCHEMA)
                    return result
                await asyncio.sleep(delay)
                delay = min(1.0, 2 * delay)
    except (TimeoutError, ClientError, ApiError) as error:
        if isinstance(error, ApiError) or (
            isinstance(error, ClientError) and error.reason is not Failure.DEADLINE
        ):
            if graph_version is not None:
                raise AcceptedRunError(target, error) from None
            raise
        invalid_argument(
            f"Timed out waiting for {run_id}. {target.recovery()}",
            as_json,
            exit_code=1,
            code="CLT002",
            details={
                "reason": "wait_timeout",
                "run_id": run_id,
                "namespace": namespace,
            },
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        typer.echo(f"Stopped waiting for {run_id}. {target.recovery()}", err=True)
        raise

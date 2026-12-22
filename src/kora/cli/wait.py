import asyncio
import shlex
from dataclasses import dataclass
from pathlib import Path

import typer

from kora.cli.output import ApiHint, invalid_argument, namespace_option, safe_text
from kora.client import ApiError, ClientError, KoraClient
from kora.client.errors import Failure
from kora.client.transport import SavedRunResult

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
    return f" --state-dir {safe_text(shlex.quote(str(directory)))}"


@dataclass(frozen=True, slots=True)
class RunTarget:
    run_id: str
    namespace: str
    directory: Path | None

    def arguments(self) -> str:
        return (
            self.run_id
            + namespace_option(self.namespace)
            + state_option(self.directory)
        )

    def recovery(self) -> str:
        run = self.arguments()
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
            f"Run failed. Inspect kora events {run}, kora artifacts {run}, "
            f"and kora inputs {run}."
        ),
        "API002.run_cancelled": f"Run was cancelled. Inspect kora events {run}.",
        "API001": (
            "Check the run status with kora runs or kora events. "
            "Saved results require a successful run and transcript access."
        ),
    }
    if waiting:
        hints["API002"] = f"Inspect kora events {run}."
    if state_dir is not None:
        hints["API002.run_failed"] = f"Run failed. Inspect kora events {run}."
    return hints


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
                    (event.kind for event in page.items if event.kind in TERMINAL), None
                )
                if terminal is not None:
                    result = await client.get_run_result(namespace, run_id)
                    if (
                        terminal != "run.succeeded"
                        or result.response.graph_version_id != page.graph_version_id
                    ):
                        raise ClientError(Failure.SCHEMA)
                    return result
                await asyncio.sleep(delay)
                delay = min(1.0, 2 * delay)
    except (TimeoutError, ClientError) as error:
        if isinstance(error, ClientError) and error.reason is not Failure.DEADLINE:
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

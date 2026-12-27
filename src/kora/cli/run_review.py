import json
import sys
from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_path_id
from kora.cli.graphs import report
from kora.cli.output import invalid_argument
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ReviewResult
from kora.models.run_review import REVIEW_BYTES, ReviewCommand
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.run_review.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora eval review finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def review_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    action: bool,
    as_json: bool,
) -> None:
    check_path_id("run_id", run_id, as_json)
    check_namespace(namespace, as_json)
    try:
        command = (
            ReviewCommand.decode(sys.stdin.buffer.read(REVIEW_BYTES + 1))
            if action
            else None
        )
    except (OSError, ValueError):
        invalid_argument("Expected a review command within 64 KiB.", as_json)

    async def call() -> ReviewResult:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            if command is None:
                return await client.get_run_review(ns, run_id)
            return await client.review_run(ns, run_id, command)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        lambda result: json.dumps(result.document, indent=2),
        lambda result: result.document,
    )

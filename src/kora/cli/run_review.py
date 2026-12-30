import json
import sys
from collections.abc import Mapping

from pydantic import MISSING

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace, check_path_id
from kora.cli.first_use import local_only
from kora.cli.graphs import report
from kora.cli.output import invalid_argument
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ReviewResult
from kora.models.run_review import (
    REVIEW_BYTES,
    Assess,
    ReviewCommand,
    ReviewInputError,
    ReviewReceipt,
    RunReview,
)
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
    except OSError:
        invalid_argument("Cannot read the review command from stdin.", as_json)
    except ReviewInputError as error:
        field = ".".join(map(str, error.finding.path or ()))
        invalid_argument(
            error.finding.message,
            as_json,
            location=field,
            details={"field_path": field, "reason": error.finding.message},
        )

    async def call() -> ReviewResult:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        ns = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            if command is None:
                return await client.get_run_review(ns, run_id)
            return await client.review_run(ns, run_id, command)

    def summary(result: ReviewResult) -> str:
        text = json.dumps(result.document, indent=2)
        view = result.response
        if not local_only(environment):
            return text
        if (
            isinstance(view, RunReview)
            and (
                view.checker == "ci_decision.v1"
                or view.checker is MISSING
                and view.graph == "ci_decision"
                and not view.outcomes
            )
            and view.can_review
            and not view.judge_enabled
        ):
            text += "\nPersonal judge is off."
        elif (
            isinstance(view, ReviewReceipt)
            and view.entry is not None
            and (assessment := view.entry.assessment) is not None
            and assessment.checker == "ci_decision.v1"
            and assessment.judge == "unavailable"
            and assessment.model is None
            and command is not None
            and isinstance(command.operation, Assess)
            and command.operation.expected != "change"
        ):
            text += "\nPersonal judge was unavailable. If disabled, enable it."
        else:
            return text
        text += (
            " Restart with kora down, then KORA_PERSONAL_JUDGE=1 kora setup. "
            "Set judge=true in a new assess action."
        )
        return text

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        summary,
        lambda result: result.document,
    )

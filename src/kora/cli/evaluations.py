import sys
from collections.abc import Mapping

from pydantic import TypeAdapter

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace
from kora.cli.graphs import report
from kora.cli.output import invalid_argument, namespace_option
from kora.client.documents import NAMESPACE
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import EvaluationAction, EvaluationListing
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.evaluations import (
    COMMAND_BYTES,
    EvaluationCommand,
    Observation,
    PlanId,
)
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.evaluations.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora eval operation finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


PLAN_RECOVERY = (
    "Ask the graph owner to check the worker and graph account. "
    "If the account changed, request a new plan and confirmation."
)


def run_checks(side: str, row: Observation, namespace: str) -> list[str]:
    if row.run_id is None:
        return []
    target = row.run_id + namespace_option(namespace)
    lines = ["  " + "  ".join((side, row.run_id, *row.attempts))]
    if row.outcome == "failed":
        lines.append(
            f"    Check kora events {target} --json. For harness_error, ask the "
            "worker owner to verify the recorded reply for this prompt and input."
        )
    elif row.outcome in ("unavailable", "missing", "changed"):
        if row.cost is None:
            lines.append(f"    Usage could not be verified. Check kora cost {target}.")
        lines.append(
            f"    Check kora result {target} and kora artifacts {target}. "
            "Ask the storage owner to verify summary and session integrity "
            "and retention."
        )
    return lines


def summary(result: EvaluationListing) -> str:
    status = result.response
    lines = [f"Recorded staging  v{status.selected_number}  revision {status.revision}"]
    detail = status.report
    if detail:
        counts = detail.scores
        lines.extend(
            (
                f"{detail.plan.id}  {detail.state}  {detail.report_digest}",
                f"Passed  A {counts.baseline}/{counts.planned}  "
                f"B {counts.candidate}/{counts.planned}  "
                f"complete pairs {counts.complete}",
                f"Regressions {counts.regressions}  fixes {counts.fixed}",
                "Blocked by " + ", ".join(detail.blockers)
                if detail.blockers
                else "Eligible for manual decision",
            )
        )
        for pair in detail.pairs:
            lines.append(
                f"{pair.case_id}  repeat {pair.repeat}  "
                f"{pair.baseline.outcome} -> {pair.candidate.outcome}  {pair.change}"
            )
            lines.extend(run_checks("A", pair.baseline, detail.plan.namespace))
            lines.extend(run_checks("B", pair.candidate, detail.plan.namespace))
        if "stale" in detail.blockers:
            lines.append(PLAN_RECOVERY)
        if detail.actions:
            lines.append("Available actions  " + ", ".join(detail.actions))
    else:
        lines.extend(
            f"{item.plan_id}  {item.state}  {item.plan_digest}"
            + (f"  {item.operator_action}" if item.operator_action else "")
            for item in status.items
        )
        if any(
            item.state == "confirmed" and item.operator_action is None
            for item in status.items
        ):
            lines.append(
                "If you are an Operator and start is unavailable, refresh the listing. "
                + PLAN_RECOVERY
            )
    return "\n".join(lines)


def reports_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    graph: str,
    namespace: str | None,
    plan: str | None,
    as_json: bool,
) -> None:
    check_namespace(namespace, as_json)
    if not NAMESPACE.fullmatch(graph):
        invalid_argument("Invalid graph name.", as_json)
    if plan is not None:
        try:
            TypeAdapter(PlanId).validate_python(plan)
        except ValueError:
            invalid_argument("Invalid plan identifier.", as_json)

    async def call() -> EvaluationListing:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.evaluations(
                read_namespace(environment, namespace), graph, plan=plan
            )

    report(
        diagnostics, FINISHED, call, as_json, summary, lambda result: result.document
    )


def action_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    graph: str,
    namespace: str | None,
    as_json: bool,
) -> None:
    check_namespace(namespace, as_json)
    if not NAMESPACE.fullmatch(graph):
        invalid_argument("Invalid graph name.", as_json)
    try:
        command = EvaluationCommand.model_validate(
            decode_strict_json(
                sys.stdin.buffer.read(COMMAND_BYTES + 1), COMMAND_BYTES, 12
            )
        )
    except (OSError, ValueError):
        invalid_argument(
            "Expected one evaluation command as JSON (up to 32 KiB).", as_json
        )

    async def call() -> EvaluationAction:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        async with settings.client(diagnostics) as client:
            return await client.evaluation_action(
                read_namespace(environment, namespace), graph, command
            )

    def receipt(result: EvaluationAction) -> str:
        item = result.response
        return (
            f"Recorded staging  {item.action}  {item.plan_id}  "
            f"revision {item.revision}  selected {item.selected}"
        )

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        receipt,
        lambda result: result.document,
        unknown_hint="Retry the identical JSON with the same action key.",
    )

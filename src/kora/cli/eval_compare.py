import sys
from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_namespace
from kora.cli.graphs import report
from kora.cli.output import invalid_argument
from kora.client.documents import NAMESPACE
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import ComparedEvals
from kora.models.eval_compare import INVALID_REQUEST, REQUEST_BYTES, EvalCompareRequest
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.eval_compare.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora eval compare finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _summary(result: ComparedEvals) -> str:
    comparison = result.response
    counts = comparison.counts
    lines = [
        f"{comparison.graph}  {comparison.baseline_version_id} -> "
        f"{comparison.candidate_version_id}",
        f"Passed  baseline {counts.baseline_passed}/{counts.total}  "
        f"candidate {counts.candidate_passed}/{counts.total}",
        f"Fixed {counts.fixed}  regressed {counts.regressed}  "
        f"still passing {counts.still_passing}  still failing {counts.still_failing}  "
        f"incomplete {counts.incomplete}",
    ]
    for case in comparison.cases:
        lines.append(
            f"{case.id}  {case.baseline} -> {case.candidate}  {case.change}  "
            f"{case.baseline_run_id} -> {case.candidate_run_id}"
        )
    return "\n".join(lines)


def compare_command(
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
        request = EvalCompareRequest.decode(sys.stdin.buffer.read(REQUEST_BYTES + 1))
    except (OSError, ValueError):
        invalid_argument(INVALID_REQUEST, as_json)

    async def call() -> ComparedEvals:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.compare_evals(resolved, graph, request)

    report(
        diagnostics,
        FINISHED,
        call,
        as_json,
        _summary,
        lambda result: result.document,
        api_hints={"API005": "Comparison requires transcript access."},
    )

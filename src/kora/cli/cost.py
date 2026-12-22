import json
from collections.abc import Mapping

from kora.cli.app import CLI_COMPONENT
from kora.cli.filters import check_path_id
from kora.cli.graphs import report
from kora.client.settings import (
    CLI_CREDENTIAL_VARIABLE,
    read_client_settings,
    read_namespace,
)
from kora.client.transport import SavedRunCost
from kora.ir.cost import ModelCost, RunCost, TokenField
from kora.models.run_cost import TokenTotals
from kora.observability import CATALOG, EventSpec, FieldKind, Level, ProcessDiagnostics

FINISHED = CATALOG.register(
    EventSpec(
        "cli.cost.finished",
        CLI_COMPONENT,
        Level.DEBUG,
        "kora cost finished",
        {"outcome": FieldKind.STRING, "code": FieldKind.STRING},
    )
)


def _price(cost: RunCost | ModelCost, *, unsettled: bool = False) -> str:
    if (
        isinstance(cost, RunCost)
        and unsettled
        and not cost.models
        and cost.completeness == "complete"
    ):
        return "Cost not yet recorded"
    suffix = (
        " (in progress; unsettled)"
        if isinstance(cost, RunCost) and unsettled and cost.models
        else ""
    )
    if cost.pricing_status == "not_billable":
        if cost.completeness == "partial" and (
            isinstance(cost, ModelCost)
            or not (
                cost.missing_report_attempts
                or cost.attribution_gap_attempts
                or cost.observation_gap_attempts
            )
        ):
            return "partial (subscription — tokens recorded, no USD estimate)" + suffix
        amount = "subscription (no USD estimate)"
    elif cost.usd_estimate is not None:
        amount = f"estimated USD {cost.usd_estimate}"
    elif cost.known_usd_estimate is not None:
        amount = f"USD unknown (known subtotal USD {cost.known_usd_estimate})"
    else:
        amount = "USD unknown"
    return f"{amount}, {cost.completeness} coverage{suffix}"


def _tokens(row: ModelCost | TokenTotals) -> str:
    def count(field: TokenField, value: int) -> str:
        if field in row.unknown_token_fields:
            return f"at least {value}" if value else "unknown"
        return str(value)

    return (
        f"fresh {count('input_tokens', row.input_tokens)}, "
        f"cached {count('cached_input_tokens', row.cached_input_tokens)}, "
        f"cache writes {count('cache_creation_tokens', row.cache_creation_tokens)}, "
        f"output {count('output_tokens', row.output_tokens)} "
        f"(includes reasoning {count('reasoning_tokens', row.reasoning_tokens)})"
    )


def _details(cost: RunCost, prefix: str) -> list[str]:
    lines: list[str] = []
    if cost.observed_at is not None:
        lines.append(f"{prefix}Observed (oldest): {cost.observed_at.isoformat()}")
    if cost.missing_report_attempts:
        lines.append(f"{prefix}Missing reports {cost.missing_report_attempts}")
    if cost.attribution_gap_attempts or cost.observation_gap_attempts:
        lines.append(
            f"{prefix}Attribution gaps {cost.attribution_gap_attempts}, "
            f"observation gaps {cost.observation_gap_attempts}"
        )
    for row in cost.models:
        lines.append(
            f"{prefix}{json.dumps(row.model)} ({', '.join(row.billing_classes)}, "
            f"{', '.join(row.bases)})  {_price(row)}"
        )
        lines.append(f"{prefix}  {_tokens(row)}")
    return lines


def _summary(saved: SavedRunCost) -> str:
    tree = saved.response
    attempts = [attempt for node in tree.nodes for attempt in node.attempts]
    unsettled = any(attempt.unsettled for attempt in attempts)
    total = _price(tree.cost, unsettled=unsettled)
    if (
        unsettled
        and not tree.cost.models
        and tree.cost.completeness == "complete"
        and all(attempt.status in {"created", "claimed"} for attempt in attempts)
    ):
        total = "No attempts have started yet — cost not yet recorded"
    lines = [
        f"{tree.run_id} at {tree.cost.as_of.isoformat()}",
        f"Run total  {total}",
        f"  Tokens  {_tokens(tree.token_totals)}",
        *_details(tree.cost, "  "),
    ]
    if not attempts:
        lines.insert(
            0,
            "No attempts recorded. If the run is still pending or running, "
            "zero is an interim estimate.",
        )
    for node in tree.nodes:
        node_price = _price(
            node.cost, unsettled=any(item.unsettled for item in node.attempts)
        )
        lines.append(f"  Step {node.node_path}  {node_price}")
        for item in node.attempts:
            cause = f" ({item.cancel_cause})" if item.cancel_cause else ""
            state = ", unsettled" if item.unsettled else ""
            lines.append(
                f"    {item.node_path} #{item.number} {item.status}{cause}{state}  "
                f"{item.attempt_id}  {_price(item.cost, unsettled=item.unsettled)}"
            )
            lines.extend(_details(item.cost, "      "))
    return "\n".join(lines)


def cost_command(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    run_id: str,
    namespace: str | None,
    as_json: bool,
) -> None:
    check_path_id("run_id", run_id, as_json)

    async def call() -> SavedRunCost:
        settings = read_client_settings(environment, CLI_CREDENTIAL_VARIABLE)
        resolved_namespace = read_namespace(environment, namespace)
        async with settings.client(diagnostics) as client:
            return await client.get_run_cost(resolved_namespace, run_id)

    report(
        diagnostics, FINISHED, call, as_json, _summary, lambda result: result.document
    )

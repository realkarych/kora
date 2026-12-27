import csv
import re
import sys
from decimal import Decimal, localcontext

from kora.ir.cost import RunCost
from kora.ir.json import parse_json_object
from kora.ir.vcs_ref_json import MAX_JSON_DEPTH, decode_strict_json
from kora.models.run_cost import COST_BYTES, RunCostTree

CLI_BYTES = 4 * COST_BYTES
FINISHED = {"succeeded", "failed", "cancelled", "lost"}


def check_totals(parent: RunCost, children: list[RunCost]) -> None:
    if any(child.as_of != parent.as_of for child in children):
        raise ValueError
    if {m.model for m in parent.models} != {
        m.model for child in children for m in child.models
    }:
        raise ValueError
    known = [
        Decimal(child.known_usd_estimate)
        for child in children
        if child.models and child.known_usd_estimate is not None
    ]
    if parent.known_usd_estimate is None:
        if known:
            raise ValueError
    elif parent.models and not known:
        raise ValueError
    else:
        with localcontext() as context:
            context.prec = 64
            if sum(known, Decimal(0)) != Decimal(parent.known_usd_estimate):
                raise ValueError


def cost_row(
    task: str, tree: RunCostTree, terminal: str | None
) -> tuple[str, str, str, str, str]:
    if terminal is not None and terminal != tree.run_id:
        raise ValueError
    check_totals(tree.cost, [node.cost for node in tree.nodes])
    identifiers: list[str] = []
    numbers: dict[str, set[int]] = {}
    costs = [tree.cost]
    settled = True
    for node in tree.nodes:
        check_totals(node.cost, [item.cost for item in node.attempts])
        costs.append(node.cost)
        for item in node.attempts:
            identifiers.append(item.attempt_id)
            seen = numbers.setdefault(item.node_instance_id, set())
            if item.number in seen:
                raise ValueError
            seen.add(item.number)
            settled &= item.status in FINISHED and not item.unsettled
            costs.append(item.cost)
    if len(set(identifiers)) != len(identifiers) or any(
        len(seen) != max(seen) for seen in numbers.values()
    ):
        raise ValueError
    amount = tree.cost.known_usd_estimate
    if amount is None:
        coverage = "unknown"
    elif (
        terminal
        and identifiers
        and settled
        and all(
            cost.completeness == "complete" and cost.pricing_status == "estimated"
            for cost in costs
        )
    ):
        coverage = "complete"
    else:
        coverage = "partial"
    return task, tree.run_id, " ".join(identifiers), amount or "", coverage


def main() -> int:
    args = sys.argv[1:]
    if len(args) not in (1, 3) or (len(args) == 3 and args[1] != "--terminal"):
        sys.stderr.write("Usage: cost_row.py TASK [--terminal RUN_ID] < cost.json\n")
        return 2
    if not re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_-]{0,79}", args[0]):
        sys.stderr.write("Invalid local task ID.\n")
        return 2
    try:
        raw = sys.stdin.buffer.read(CLI_BYTES + 1)
        document = decode_strict_json(raw, CLI_BYTES, MAX_JSON_DEPTH)
        tree = RunCostTree.model_validate(
            parse_json_object(document, max_bytes=COST_BYTES)
        )
        row = cost_row(args[0], tree, args[2] if len(args) == 3 else None)
    except (ValueError, OSError):
        sys.stderr.write("Check the saved cost response, run ID and attempt history.\n")
        return 2
    csv.writer(sys.stdout, lineterminator="\n").writerow(row)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

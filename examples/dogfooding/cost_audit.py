import os
import re
import stat
from datetime import datetime
from pathlib import Path

from examples.outcomes.cost_row import CLI_BYTES, FINISHED, cost_row
from examples.outcomes.report import Invalid, require, rows, usd
from kora.ir.json import parse_json_object
from kora.ir.vcs_ref_json import MAX_JSON_DEPTH, decode_strict_json
from kora.models.run_cost import COST_BYTES, RunCostTree

MAX_EXPORTS = 128
MAX_BYTES = 32 * COST_BYTES


def read_export(path: str, remaining: int) -> tuple[RunCostTree, int]:
    with open(
        path,
        "rb",
        opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
    ) as stream:
        require(
            stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "expected regular file"
        )
        raw = stream.read(min(remaining, CLI_BYTES) + 1)
    require(len(raw) <= remaining, "cost exports exceed size limit")
    document = decode_strict_json(raw, CLI_BYTES, MAX_JSON_DEPTH)
    tree = RunCostTree.model_validate(parse_json_object(document, max_bytes=COST_BYTES))
    return tree, remaining - len(raw)


def check_run(
    tree: RunCostTree, row: dict[str, str], assigned: datetime, cutoff: datetime
) -> None:
    snapshot = tree.cost.as_of.replace(tzinfo=None)
    require(assigned <= snapshot <= cutoff, "cost outside worksheet interval")
    paths: dict[str, str] = {}
    joined = 0
    require(len({n.node_path for n in tree.nodes}) == len(tree.nodes), "duplicate step")
    for node in tree.nodes:
        for item in node.attempts:
            joined += max(1, len(item.cost.models))
            require(not item.unsettled and item.status in FINISHED, "unsettled attempt")
            require(
                re.sub(r"\[[0-9]+\]", "", item.node_path) == node.node_path
                and paths.setdefault(item.node_instance_id, item.node_path)
                == item.node_path,
                "inconsistent attempt path",
            )
    require(joined <= 2048, "cost exceeds row limit")
    require(len(set(paths.values())) == len(paths), "duplicate node instance path")
    _, _, attempts, amount, coverage = cost_row(row["task"], tree, row["run"])
    require(set(attempts.split()) == set(row["attempts"].split()), "attempt mismatch")
    require(coverage == row["coverage"], "cost coverage mismatch")
    if amount:
        require(usd(amount) == usd(row["known_usd"]), "known USD mismatch")


def audit(
    directory: Path, exports: Path, assigned: dict[str, datetime], cutoff: datetime
) -> int:
    expected: dict[str, dict[str, str]] = {}
    with rows(
        directory / "runs.csv", "task,run,attempts,known_usd,coverage"
    ) as records:
        for row in records:
            if row["task"] not in assigned:
                continue
            run = row["run"]
            if re.fullmatch(r"external-.+", run):
                continue
            require(run.startswith("run_"), "expected Kora run or external- alias")
            require(len(expected) < MAX_EXPORTS, "too many Kora runs")
            require(run not in expected, "duplicate run")
            expected[run] = row

    count = len(expected)
    require(count > 0, "no Kora runs to check")
    remaining = MAX_BYTES
    try:
        with os.scandir(exports) as entries:
            for entry in entries:
                require(bool(expected), "extra cost export")
                require(entry.is_file(follow_symlinks=False), "expected regular file")
                tree, remaining = read_export(entry.path, remaining)
                if tree.run_id not in expected:
                    raise Invalid("unexpected or duplicate cost export")
                row = expected.pop(tree.run_id)
                check_run(tree, row, assigned[row["task"]], cutoff)
    except Invalid:
        raise
    except (OSError, ValueError):
        raise Invalid("check cost exports and attempt history") from None
    require(not expected, "missing cost export")
    return count

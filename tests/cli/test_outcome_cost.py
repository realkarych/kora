import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_cost_route import cost_tree
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.run_cost import read_attempt_costs
from kora.ir.cost import MAX_MONEY
from kora.models.run_cost import AttemptCost, NodeCost, RunCostTree
from kora.models.run_result import RunResult
from kora.protocols.time import SystemClock
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_readme_examples import personal
from tests.cli.test_outcome_pilot import EXAMPLE, read, save, snapshot
from tests.db.seed import START
from tests.engine.approval_cost_support import (
    cost_attempt,
    cost_case,
    cost_usage,
    coverage,
)

__all__ = ["api_capture", "preparer", "storage_dir"]


def prepare_row(
    directory: Path, payload: bytes, *args: str
) -> subprocess.CompletedProcess[bytes]:
    saved = directory / "cost.json"
    saved.write_bytes(payload)
    with saved.open("rb") as source:
        return subprocess.run(
            [sys.executable, "-I", "-B", EXAMPLE / "cost_row.py", *args],
            cwd=directory,
            env={"PATH": ""},
            stdin=source,
            capture_output=True,
            check=False,
            timeout=10,
        )


def test_journal_accepts_the_full_kora_price_without_rounding(tmp_path: Path) -> None:
    directory = shutil.copytree(EXAMPLE / "sample", tmp_path / "journal")
    path = directory / "runs.csv"
    rows = read(path)
    run = next(row for row in rows if row["task"] == "issue113")
    run["known_usd"] = str(MAX_MONEY)
    save(path, rows)

    report = snapshot(directory)

    assert report["tasks"]["issue113"]["known_usd"] == str(MAX_MONEY)
    assert report["usual"]["known_usd"] == "100000000000019.9999999999"
    assert report["usual"]["within_budget"] is False


@pytest.mark.asyncio
async def test_saved_cli_cost_from_recorded_checkout_run_stays_unpriced(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    graph = EXAMPLE.parent / "ci-decision" / "graph.py"
    signature = "AssertionError: expected ready, got pending"
    answer = json.dumps({"next_action": "inspect_test", "quote": signature})
    async with (
        personal(
            storage_dir, api_capture, preparer, [answer], clock=SystemClock()
        ) as app,
        running_worker(app.service),
    ):
        result = RunResult.model_validate_json(
            await app.cli(
                "run",
                str(graph),
                "--idempotency-key",
                "outcome-pilot",
                "--param",
                'job="e2e-checkout"',
                "--param",
                "log=" + json.dumps("test_order_ready_banner " + signature),
                "--json",
            )
        )
        saved = await app.cli("cost", result.run_id, "--json")

    row = prepare_row(tmp_path, saved, "issue101", "--terminal", result.run_id)

    assert len(app.turns) == 1
    assert row.returncode == 0
    assert row.stderr == b""
    assert (
        row.stdout
        == f"issue101,{result.run_id},{result.attempt_id},,unknown\n".encode()
    )
    assert (tmp_path / "cost.json").read_bytes() == saved
    assert not (tmp_path / "runs.csv").exists()


@pytest.mark.asyncio
async def test_paid_retry_and_discard_are_charged_once_in_report(
    tmp_path: Path, database: Database
) -> None:
    directory = shutil.copytree(EXAMPLE / "sample", tmp_path / "journal")
    case = await cost_case(database)
    async with database.transaction() as writer:
        node, failed = await cost_attempt(
            writer, case, "private[0]", status="failed", saved_coverage=coverage()
        )
        _, retry = await cost_attempt(
            writer,
            case,
            "private[0]",
            node_id=node,
            number=2,
            saved_coverage=coverage(),
        )
        _, discarded = await cost_attempt(
            writer, case, "private[1]", status="cancelled", saved_coverage=coverage()
        )
        await cost_usage(writer, failed, "private-model", amount="0.25")
        await cost_usage(writer, retry, "private-model", amount="0.75")
        await cost_usage(writer, discarded, "private-model", amount="0.0000000001")
        attempts = await read_attempt_costs(writer, case.namespace_id, case.run_id)
    run = "run_" + case.run_id
    saved = cost_tree(run, START, attempts).model_dump_json().encode()
    tasks = read(directory / "tasks.csv")
    task = next(row for row in tasks if row["task"] == "issue124")
    task.update(run_count="1", attempt_count="3")
    save(directory / "tasks.csv", tasks)

    draft = prepare_row(tmp_path, saved, "issue124")
    final = prepare_row(tmp_path, saved, "issue124", "--terminal", run)
    with (directory / "runs.csv").open("ab") as output:
        output.write(final.stdout)
    report = snapshot(directory)

    expected = f"issue124,{run},att_{failed} att_{retry} att_{discarded},1.0000000001,"
    assert draft.returncode == final.returncode == 0
    assert draft.stdout == (expected + "partial\n").encode()
    assert final.stdout == (expected + "complete\n").encode()
    assert draft.stderr == final.stderr == b""
    assert report["usual"]["known_usd"] == "31.0000000001"
    assert report["usual"]["attempts"] == 6
    assert report["usual"]["usd_complete"] is True


@pytest.mark.asyncio
async def test_missing_report_keeps_only_the_priced_subtotal(
    tmp_path: Path, database: Database
) -> None:
    case = await cost_case(database)
    async with database.transaction() as writer:
        _, failed = await cost_attempt(writer, case, "first", status="failed")
        _, paid = await cost_attempt(writer, case, "second", saved_coverage=coverage())
        await cost_usage(writer, paid, amount="0.25")
        attempts = await read_attempt_costs(writer, case.namespace_id, case.run_id)
    run = "run_" + case.run_id
    tree = cost_tree(run, START, attempts)

    row = prepare_row(
        tmp_path, tree.model_dump_json().encode(), "case1", "--terminal", run
    )

    assert row.returncode == 0
    assert row.stdout == f"case1,{run},att_{failed} att_{paid},0.25,partial\n".encode()


def zero_tree(*, unsettled: bool = False, number: int = 1) -> RunCostTree:
    empty = cost_tree("run_" + "1" * 26, START, ())
    attempt = AttemptCost(
        node_instance_id="node_" + "2" * 26,
        node_path="private",
        attempt_id="att_" + "3" * 26,
        number=number,
        status="cancelled",
        cancel_cause="cancel",
        unsettled=unsettled,
        cost=empty.cost,
    )
    node = NodeCost(node_path="private", cost=empty.cost, attempts=(attempt,))
    return empty.model_copy(update={"nodes": (node,)})


@pytest.mark.parametrize(
    ("tree", "expected"),
    [
        (cost_tree("run_" + "1" * 26, START, ()), "partial"),
        (zero_tree(unsettled=True), "partial"),
        (zero_tree(), "complete"),
    ],
)
def test_only_confirmed_settled_attempts_can_finalize_zero(
    tmp_path: Path, tree: RunCostTree, expected: str
) -> None:
    payload = tree.model_dump_json().encode()
    attempts = tree.nodes[0].attempts[0].attempt_id if tree.nodes else ""

    row = prepare_row(tmp_path, payload, "issue1", "--terminal", tree.run_id)

    assert row.returncode == 0
    assert row.stdout == f"issue1,{tree.run_id},{attempts},0,{expected}\n".encode()


@pytest.mark.parametrize(
    ("failure", "args"),
    [
        ("wrong-run", ("issue1", "--terminal", "run_" + "2" * 26)),
        ("bad-task", ("=private",)),
        ("unknown-field", ("issue1",)),
        ("duplicate-key", ("issue1",)),
        ("duplicate-attempt", ("issue1",)),
        ("missing-attempt", ("issue1",)),
        ("invalid-price", ("issue1",)),
    ],
)
def test_invalid_evidence_produces_no_csv_or_sensitive_diagnostics(
    tmp_path: Path, failure: str, args: tuple[str, ...]
) -> None:
    tree = zero_tree(number=2 if failure == "missing-attempt" else 1)
    if failure == "duplicate-attempt":
        tree = tree.model_copy(update={"nodes": tree.nodes * 2})
    if failure == "invalid-price":
        invalid = tree.cost.model_copy(update={"known_usd_estimate": "-1"})
        tree = tree.model_copy(update={"cost": invalid})
    payload = tree.model_dump_json().encode()
    if failure == "unknown-field":
        payload = b'{"private":"secret",' + payload[1:]
    if failure == "duplicate-key":
        payload = b'{"run_id":"private",' + payload[1:]

    row = prepare_row(tmp_path, payload, *args)

    assert row.returncode == 2
    assert not row.stdout
    assert 0 < len(row.stderr) < 128
    assert b"private" not in row.stderr
    assert b"secret" not in row.stderr

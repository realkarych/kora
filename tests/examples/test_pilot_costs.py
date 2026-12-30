import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from examples.dogfooding.pilot_ledger import evaluate
from examples.outcomes.cost_row import CLI_BYTES
from examples.outcomes.report import Invalid, instant
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_cost_route import cost_tree
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.run_cost import read_attempt_costs
from kora.ir.json import JsonObject
from kora.models.run_cost import RunCostTree
from kora.protocols.time import SystemClock
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, storage_dir
from tests.api.test_personal_extensions import until
from tests.api.test_readme_examples import personal
from tests.cli.test_outcome_cost import zero_tree
from tests.cli.test_outcome_pilot import read, save
from tests.db.seed import START
from tests.engine.approval_cost_support import (
    cost_attempt,
    cost_case,
    cost_usage,
    coverage,
)
from tests.examples.test_dogfooding import PACK, ledger, start

__all__ = ["api_capture", "preparer", "storage_dir"]

AS_OF = "2026-10-21T00:00:00Z"
CUTOFF = instant(AS_OF)


def worksheet(
    directory: Path,
    tree: RunCostTree,
    price: str = "0,complete",
    *,
    pairs: int = 12,
) -> Path:
    ledger(directory, pairs, merged="2026-01-08T00:00:00Z")
    tasks = read(directory / "tasks.csv")
    ids = [item.attempt_id for node in tree.nodes for item in node.attempts]
    tasks[0].update(attempt_count=str(len(ids) + 1))
    tasks[1].update(
        work_min="75",
        first_pr="12",
        merged_pr="12",
        head="c" * 40,
        verified="c" * 40,
        merge_sha="d" * 40,
        merged=tasks[0]["merged"],
        ci_through=tasks[0]["ci_through"],
        returned_at="none",
    )
    for task in tasks[:2]:
        task.update(
            stress_passed_at="2026-01-09T00:00:00Z", fix_intact="yes", regression="no"
        )
    save(directory / "tasks.csv", tasks)
    (directory / "runs.csv").write_text(
        "task,run,attempts,known_usd,coverage\n"
        f"kora1,{tree.run_id},{' '.join(reversed(ids))},{price}\n"
        "kora1,external-editor,edit,1,complete\n"
        "usual1,run_local,one,3,complete\n"
    )
    exports = directory / "costs"
    exports.mkdir()
    return exports


@pytest.mark.asyncio
async def test_recorded_shipping_triage_cli_export_keeps_usd_unknown(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    quote = "AssertionError: expected dispatch"
    log = f"FAILED tests/test_shipping.py::test_pickup - {quote}"
    params: JsonObject = {"issue": 84, "job": "pickup", "log": log, "rerun": log}
    answer = json.dumps({"cause": "assertion", "quote": quote})
    source = PACK / "ci_triage/graph.py"
    async with personal(
        storage_dir, api_capture, preparer, [answer], clock=SystemClock()
    ) as app:
        run = await start(app.client, storage_dir, "ci_triage", params, source)
        async with running_worker(app.service):
            await until(app.client, run, "run.succeeded")
        saved = await app.cli("cost", run, "--json")
    tree = RunCostTree.model_validate_json(saved)
    exports = worksheet(tmp_path, tree, ",unknown")
    (exports / "shipping.json").write_bytes(saved)
    (tmp_path / "SYNTHETIC.md").touch()

    cutoff = tree.cost.as_of.replace(tzinfo=None) + timedelta(seconds=1)
    report = evaluate(tmp_path, "pilot", cutoff, terminal_costs=exports)
    arm = report["kora"]

    assert report["kora_cost_exports_checked"] == 1
    assert report["source"] == "synthetic_exercise"
    assert report["benefit_blocked"] is True
    assert isinstance(arm, dict)
    assert arm["attempts"] == 3
    assert arm["known_usd"] == "1"
    assert arm["total_usd"] is None


async def retry_tree(database: Database, *, missing: bool) -> RunCostTree:
    case = await cost_case(database)
    async with database.transaction() as writer:
        node, failed = await cost_attempt(
            writer,
            case,
            "dispatch[1]",
            status="failed",
            saved_coverage=None if missing else coverage(),
        )
        _, retry = await cost_attempt(
            writer,
            case,
            "dispatch[1]",
            node_id=node,
            number=2,
            saved_coverage=coverage(),
        )
        if not missing:
            await cost_usage(writer, failed, amount="0.0000000001")
        await cost_usage(writer, retry, amount="0.75")
        attempts = await read_attempt_costs(writer, case.namespace_id, case.run_id)
    return cost_tree("run_" + case.run_id, START, attempts)


@pytest.mark.asyncio
async def test_priced_retry_cannot_hide_missing_report(
    tmp_path: Path, database: Database
) -> None:
    tree = await retry_tree(database, missing=True)
    exports = worksheet(tmp_path, tree, "0.75,complete")
    (exports / "cost.json").write_text(tree.model_dump_json())

    with pytest.raises(Invalid) as error:
        evaluate(tmp_path, "pilot", CUTOFF, terminal_costs=exports)

    assert str(error.value) == "cost coverage mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_failed_attempt_and_retry_count_once(
    tmp_path: Path, database: Database, missing: bool
) -> None:
    tree = await retry_tree(database, missing=missing)
    price = "0.750,partial" if missing else "0.7500000001,complete"
    exports = worksheet(tmp_path, tree, price)
    (exports / "retry.json").write_text(tree.model_dump_json())

    unchecked = evaluate(tmp_path, "pilot", CUTOFF)
    report = evaluate(tmp_path, "pilot", CUTOFF, terminal_costs=exports)
    arm = report["kora"]

    assert unchecked["benefit_blocked"] is True
    assert unchecked["kora_cost_exports_checked"] == 0
    assert unchecked["kora"] == arm
    assert report["source"] == "unverified_worksheet"
    assert report["benefit_blocked"] is missing
    assert isinstance(arm, dict)
    assert arm["total_usd"] == (None if missing else "1.7500000001")
    assert arm["known_usd"] == ("1.750" if missing else "1.7500000001")


@pytest.mark.parametrize("pairs", [4, 12])
def test_cost_match_cannot_promote_practice(tmp_path: Path, pairs: int) -> None:
    tree = zero_tree()
    exports = worksheet(tmp_path, tree, pairs=pairs)
    (exports / "cost.json").write_text(tree.model_dump_json())
    if pairs == 12:
        (tmp_path / "SYNTHETIC.md").touch()

    report = evaluate(
        tmp_path,
        "pilot" if pairs == 12 else "calibration",
        CUTOFF,
        terminal_costs=exports,
    )

    assert report["benefit_blocked"] is True
    assert report["kora_cost_exports_checked"] == 1


@pytest.mark.parametrize(
    ("original", "replacement", "reason"),
    [
        ("external-editor", "fiction", "expected Kora run"),
        ("external-editor", "external-", "expected Kora run"),
        ("external-editor", "run_missing", "missing cost export"),
        ("external-editor", "run_" + "1" * 26, "duplicate run"),
        ("run_" + "1" * 26, "external-job", "no Kora runs"),
        ("run_" + "1" * 26, "run_" + "2" * 26, "unexpected or duplicate"),
        ("att_" + "3" * 26, "other", "attempt mismatch"),
        ("att_" + "3" * 26, "edit", "duplicate attempt"),
        (",0,complete", ",0.000000000001,complete", "known USD mismatch"),
        (",0,complete", ",0,partial", "coverage mismatch"),
        (",0,complete", ",,unknown", "coverage mismatch"),
    ],
)
def test_mixed_inventory_must_match(
    tmp_path: Path, original: str, replacement: str, reason: str
) -> None:
    tree = zero_tree()
    exports = worksheet(tmp_path, tree)
    (exports / "cost.json").write_text(tree.model_dump_json())
    runs = tmp_path / "runs.csv"
    runs.write_text(runs.read_text().replace(original, replacement))

    with pytest.raises(Invalid) as error:
        evaluate(tmp_path, "pilot", CUTOFF, terminal_costs=exports)

    assert reason in str(error.value)


@pytest.mark.parametrize(
    "as_of",
    [
        "2026-10-20T12:00:00Z",
        "2026-10-20T15:00:00+03:00",
        "2026-10-20T05:00:00-07:00",
        "2026-10-21T02:00:00+14:00",
    ],
)
def test_export_cutoff_uses_the_utc_instant(tmp_path: Path, as_of: str) -> None:
    tree = zero_tree()
    exports = worksheet(tmp_path, tree)
    stamp = "2026-10-20T12:00:00Z"
    document = tree.model_dump_json().replace(stamp, as_of)
    (exports / "cost.json").write_text(document)
    earlier = instant("2026-10-20T11:59:59Z")

    report = evaluate(tmp_path, "pilot", instant(stamp), terminal_costs=exports)
    with pytest.raises(Invalid) as error:
        evaluate(tmp_path, "pilot", earlier, terminal_costs=exports)

    assert as_of in document
    assert report["kora_cost_exports_checked"] == 1
    assert str(error.value) == "cost outside worksheet interval"


def test_missing_inventory_prevents_complete_total(tmp_path: Path) -> None:
    tree = zero_tree()
    exports = worksheet(tmp_path, tree)
    (exports / "cost.json").write_text(tree.model_dump_json())
    tasks = read(tmp_path / "tasks.csv")
    tasks[0]["attempt_count"] = ""
    save(tmp_path / "tasks.csv", tasks)

    report = evaluate(tmp_path, "pilot", CUTOFF, terminal_costs=exports)
    arm = report["kora"]

    assert report["benefit_blocked"] is True
    assert isinstance(arm, dict)
    assert arm["total_usd"] is None


@pytest.mark.parametrize(
    "problem",
    [
        "absent",
        "duplicate",
        "unsettled",
        "duplicate-attempt",
        "running",
        "gap",
        "empty",
        "oversize",
        "link",
        "extra-field",
        "duplicate-key",
    ],
)
def test_bad_export_fails_without_private_content(tmp_path: Path, problem: str) -> None:
    tree = zero_tree(
        unsettled=problem == "unsettled", number=2 if problem == "gap" else 1
    )
    if problem == "empty":
        tree = tree.model_copy(update={"nodes": ()})
    exports = worksheet(tmp_path, tree)
    if problem == "duplicate-attempt":
        (node,) = tree.nodes
        duplicate = node.model_copy(update={"attempts": node.attempts * 2})
        tree = tree.model_copy(update={"nodes": (duplicate,)})
    data = tree.model_dump_json().encode()
    if problem == "duplicate":
        (exports / "copy.json").write_bytes(data)
    if problem == "running":
        data = data.replace(b'"cancelled"', b'"running"')
    if problem == "oversize":
        data = data.ljust(CLI_BYTES + 1)
    if problem == "extra-field":
        data = b'{"private":"secret",' + data[1:]
    if problem == "duplicate-key":
        data = b'{"run_id":"private",' + data[1:]
    if problem == "link":
        target = tmp_path / "private.json"
        target.write_bytes(data)
        (exports / "link.json").symlink_to(target)
    elif problem != "absent":
        (exports / "private.json").write_bytes(data)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "examples.dogfooding.pilot_ledger",
            "pilot",
            tmp_path,
            AS_OF,
            "--terminal-costs",
            exports,
        ],
        env={"PATH": ""},
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 2
    assert not result.stdout
    assert result.stderr.startswith(b"Invalid ledger: ")
    assert len(result.stderr) < 128
    assert b"private" not in result.stderr
    assert b"secret" not in result.stderr

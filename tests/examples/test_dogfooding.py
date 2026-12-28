import asyncio
import csv
import json
from hashlib import sha256
from pathlib import Path

import pytest

from examples.dogfooding.ci_triage.check import Diagnosis, check
from examples.dogfooding.contract_fix.check import Evidence, verdict
from examples.dogfooding.pilot_ledger import HEADER, evaluate
from examples.outcomes.report import Invalid, instant
from kora import KoraClient, compile_graph
from kora.__main__ import personal_access
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.extension_files import binding_file, provision
from kora.client.personal import personal_security
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.graph import CompiledGraph
from kora.ir.json import JsonObject, JsonObjectField
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_cancellation import SignalRequest
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.plugins.harness.workspace import AgentWorkspace
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_repositories import PersonalRepositories
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_personal_extensions import until
from tests.api.test_readme_examples import personal
from tests.api.test_report_scenario import recorded_service
from tests.plugins.vcs.git_support import git

__all__ = ["api_capture", "preparer", "storage_dir"]

PACK = Path(__file__).resolve().parents[2] / "examples/dogfooding"
BASE = "f4c5bf40b27fe7e8139aa68e96f01027e7627d45"
FILE = "src/kora/cli/run_list.py"
QUOTE = "AssertionError: expected one run"
LOG = f"FAILED tests/api/test_run_list.py::test_discovery - {QUOTE}"


@pytest.mark.parametrize("name", ["ci_triage", "contract_fix"])
def test_compile_example(name: str) -> None:
    path = PACK / name / "graph.py"

    result = compile_graph(path)

    assert isinstance(result, CompiledGraph), result
    assert (
        sha256(path.with_name("check.py").read_bytes()).hexdigest() in path.read_text()
    )


async def start(
    client: KoraClient,
    home: Path,
    name: str,
    params: JsonObject,
    source: Path,
) -> str:
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph), compiled
    graph = f"kora_{name}"
    request = DeployRequest(
        graph=graph, ir=OpaqueObject(compiled.document), resources=()
    )
    version = (await client.deploy("default", request)).response.graph_version_id
    with personal_security(personal_access()):
        provision(
            home,
            binding_file(version[3:], "check", None),
            (PACK / name / "check.py").read_bytes(),
        )
    launch = TriggerRequest(params=OpaqueObject(params), graph_version=version)
    accepted = (await client.trigger("default", graph, launch, "trial")).response
    assert isinstance(accepted, AcceptedRun)
    return accepted.run_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quote", "reason"),
    [
        (QUOTE, "repeated_failure"),
        ("AssertionError: wrong run", "unsupported_quote"),
    ],
)
async def test_triage(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    quote: str,
    reason: str,
) -> None:
    params: JsonObject = {"issue": 2638, "job": "SQLite", "log": LOG, "rerun": LOG}
    answer = json.dumps({"cause": "assertion", "quote": quote})
    source = PACK / "ci_triage/graph.py"
    async with personal(storage_dir, api_capture, preparer, [answer]) as app:
        run = await start(app.client, storage_dir, "ci_triage", params, source)

        async with running_worker(app.service):
            await until(app.client, run, "run.succeeded")
        result = (await app.client.get_run_result("default", run)).response
        actions = (await app.client.list_run_actions("default", run)).response

    repeated = reason == "repeated_failure"
    assert len(app.turns) == 1
    assert not actions.items
    assert result.output == {
        "cause": "assertion",
        "quote": quote if quote in LOG else "",
        "action": "propose_single_file_fix" if repeated else "escalate",
        "file": "tests/api/test_run_list.py" if repeated else "",
        "reason": reason,
    }


async def wait_review(client: KoraClient, run: str) -> None:
    async with asyncio.timeout(35):
        while True:
            history = (await client.list_run_events("default", run)).response.items
            if any(
                item.kind == "node.waiting" and item.node_path == "human_review"
                for item in history
            ):
                return
            assert not any(
                item.kind in {"run.failed", "run.succeeded"} for item in history
            ), history
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("pass", "checked"),
        ("pytest", "checks_failed"),
    ],
)
async def test_isolated_contract_fix(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    change: str,
    reason: str,
) -> None:
    home = storage_dir
    repo = home / "kora"
    git(home, "init", str(repo))
    (repo / FILE).parent.mkdir(parents=True)
    (repo / FILE).write_text("limit = 0\n")
    git(home, "add", ".", cwd=repo)
    git(home, "commit", "-m", "fixture", cwd=repo)
    revision = git(home, "rev-parse", "HEAD", cwd=repo)
    source = home / "graph.py"
    source.write_text(
        (PACK / "contract_fix/graph.py").read_text().replace(BASE, revision)
    )
    projects = PersonalRepositories.configured(
        json.dumps({"kora": {"path": str(repo), "rev": revision}}),
        "/usr/bin:/bin",
        home,
    )
    edits: list[Path] = []

    def edit(workspace: AgentWorkspace) -> None:
        edits.append(workspace.root)
        (workspace.root / FILE).write_text("limit = 1\n")

    def reply(prompt: str) -> tuple[str, None]:
        assert "runs list" in prompt
        diff = git(home, "diff", "--binary", "HEAD", "--", cwd=edits[0]) + "\n"
        return json.dumps({"patch_sha256": sha256(diff.encode()).hexdigest()}), None

    clock = SystemClock()
    settings, exists = prepare_directory(home)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    params: JsonObject = {
        "issue": 2393,
        "correction": "Restore the limit",
        "file": FILE,
    }
    try:
        service = recorded_service(
            home,
            database,
            clock,
            api_capture,
            reply,
            [],
            asyncio.Queue(),
            projects=projects,
            edit=edit,
        )
        app = service.application(preparer)
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
            running_worker(service),
        ):
            run = await start(client, home, "contract_fix", params, source)

            await until(client, run, "node.waiting")
            (worktree,) = edits
            patch = worktree.with_suffix(".patch").read_text()
            evidence: JsonObject = {
                "patch": patch,
                "ruff": 0,
                "formatting": 0,
                "pyright": 0,
                "pytest": int(change == "pytest"),
                "targets": "tests/api/test_parity.py tests/api/test_run_list.py",
            }
            await client.signal_run(
                "default",
                run,
                SignalRequest(
                    node="verification",
                    event="checked",
                    payload=JsonObjectField(evidence),
                ),
            )
            if reason == "checked":
                await wait_review(client, run)
                await client.signal_run(
                    "default",
                    run,
                    SignalRequest(
                        node="human_review",
                        event="reviewed",
                        payload=JsonObjectField(decision="reject"),
                    ),
                )
            await until(client, run, "run.succeeded")
            result = (await client.get_run_result("default", run)).response
            history = (await client.list_run_events("default", run)).response.items
            actions = (await client.list_run_actions("default", run)).response
    finally:
        await database.close_sqlite_serving()

    assert (repo / FILE).read_text() == "limit = 0\n"
    assert (worktree / FILE).read_text() == "limit = 1\n"
    assert not actions.items
    waits = [e.node_path for e in reversed(history) if e.kind == "node.waiting"]
    if reason == "checked":
        assert waits == ["verification", "human_review"]
        assert result.node_path == "handoff"
        assert result.output == {
            "decision": "reject",
            "patch_sha256": sha256(patch.encode()).hexdigest(),
        }
    else:
        assert waits == ["verification"]
        assert result.node_path == "blocked"
        assert result.output == {"reason": reason}


@pytest.mark.parametrize(
    ("cause", "rerun", "reason"),
    [
        ("assertion", "1 passed", "not_reproduced"),
        ("assertion", LOG + " again", "not_reproduced"),
        ("timeout", LOG, "unsupported_cause"),
        ("unknown", LOG, "inspect_upstream"),
    ],
)
def test_escalate_inconclusive_failure(cause: str, rerun: str, reason: str) -> None:
    result = Diagnosis(cause=cause, quote=QUOTE)

    decision = check({"log": LOG, "rerun": rerun}, result)

    assert decision["action"] == "escalate"
    assert decision["reason"] == reason
    assert not decision["file"]


PATCH = f"""diff --git a/{FILE} b/{FILE}
index 1234567..abcdef0 100644
--- a/{FILE}
+++ b/{FILE}
@@ -1 +1 @@
-limit = 0
+limit = 1
"""
TARGETS = "tests/api/test_parity.py tests/api/test_run_list.py"


@pytest.mark.parametrize(
    ("patch", "targets", "ruff", "formatting", "pyright", "reason"),
    [
        (PATCH, TARGETS, 1, 0, 0, "checks_failed"),
        (PATCH, TARGETS, 0, 1, 0, "checks_failed"),
        (PATCH, TARGETS, 0, 0, 1, "checks_failed"),
        (PATCH, "tests/api/test_parity.py", 0, 0, 0, "wrong_tests"),
        (PATCH + PATCH, TARGETS, 0, 0, 0, "outside_scope"),
        (PATCH + "+extra\n" * 59, TARGETS, 0, 0, 0, "outside_scope"),
        (PATCH.replace(FILE, "other"), TARGETS, 0, 0, 0, "outside_scope"),
    ],
)
def test_evidence_must_match_scope_and_checks(
    patch: str,
    targets: str,
    ruff: int,
    formatting: int,
    pyright: int,
    reason: str,
) -> None:
    evidence = Evidence(
        patch=patch,
        targets=targets,
        ruff=ruff,
        formatting=formatting,
        pyright=pyright,
        pytest=0,
    )

    result = verdict(FILE, sha256(patch.encode()).hexdigest(), evidence)
    changed = verdict(FILE, "a" * 64, evidence)

    assert result == reason
    assert changed == "patch_mismatch"


CUTOFF = instant("2026-01-22T00:00:00Z")


def ledger(
    directory: Path,
    pairs: int,
    *,
    merged: str = "none",
    returned: str = "none",
    through: str = "2026-01-22T00:00:00Z",
    mismatch: bool = False,
) -> None:
    (directory / "groups.csv").write_text(
        "group,setup_min,maintenance_min,budget_usd\nkora,10,5,100\nusual,0,0,100\n"
    )
    (directory / "runs.csv").write_text(
        "task,run,attempts,known_usd,coverage\n"
        "kora1,a,one,2.5,partial\nkora1,b,two,,unknown\nusual1,c,three,,unknown\n"
    )
    with (directory / "tasks.csv").open("w", newline="") as stream:
        writer: csv.DictWriter[str] = csv.DictWriter(
            stream, fieldnames=HEADER.split(",")
        )
        writer.writeheader()
        for pair in range(1, pairs + 1):
            for group in ("kora", "usual"):
                runs = (2 if group == "kora" else 1) if pair == 1 else 0
                task = group + str(pair)
                kind = "ci_triage" if pair % 2 else "contract_fix"
                row = {
                    "pair": str(pair),
                    "group": group,
                    "task": task,
                    "class": "contract_fix" if task == "usual1" and mismatch else kind,
                    "assigned": "2026-01-01T00:00:00Z",
                    "work_min": "10",
                    "review_min": "2",
                    "rejected_min": "3",
                    "rework_min": "4",
                    "post_merge_rework_min": "0",
                    "run_count": str(runs),
                    "attempt_count": str(runs),
                    "merged": "none",
                }
                if task == "kora1" and merged != "none":
                    row.update(
                        first_pr="11",
                        merged_pr="11",
                        head="a" * 40,
                        verified="a" * 40,
                        merge_sha="b" * 40,
                        merged=merged,
                    )
                    if merged == "2026-01-08T00:00:00Z":
                        row.update(
                            ci_through=through,
                            returned_at=returned,
                            post_merge_rework_min="7",
                        )
                writer.writerow(row)


@pytest.mark.parametrize("pairs", [4, 5, 6])
def test_calibration_charges_failures_without_dividing_by_zero(
    tmp_path: Path,
    pairs: int,
) -> None:
    ledger(tmp_path, pairs)

    report = evaluate(tmp_path, "calibration", CUTOFF)
    arm = report["kora"]

    assert report["benefit_blocked"] is True
    assert report["source"] == "unverified_worksheet"
    assert isinstance(arm, dict)
    assert arm["assigned"] == pairs
    assert arm["known_minutes"] == 15 + pairs * 19
    assert arm["accepted"] == arm["acceptance_rate"] == 0
    assert arm["minutes_per_accepted"] is None


def test_pilot_boundary_recurrence_rework_and_unpriced_attempts(tmp_path: Path) -> None:
    ledger(tmp_path, 12, merged="2026-01-08T00:00:00Z", returned="2026-01-22T00:00:00Z")
    (tmp_path / "SYNTHETIC.md").touch()

    report = evaluate(tmp_path, "pilot", CUTOFF)
    kora, usual = report["kora"], report["usual"]

    assert report["source"] == "synthetic_exercise"
    assert report["benefit_blocked"] is True
    assert isinstance(kora, dict)
    assert isinstance(usual, dict)
    assert kora["assigned"] == usual["assigned"] == 12
    assert kora["accepted"] == kora["returned"] == 1
    assert kora["acceptance_rate"] == 1 / 12
    assert kora["recurrence_rate"] == 1
    assert kora["known_post_merge_rework_min"] == 7
    assert kora["minutes_per_accepted"] == 15 + 12 * 19 + 7
    assert kora["partial_price_runs"] == kora["unknown_price_runs"] == 1
    assert kora["known_usd"] == "2.5"
    assert usual["known_usd"] is None
    assert kora["total_usd"] is usual["total_usd"] is None


def test_incomplete_observation_is_not_a_clean_result(tmp_path: Path) -> None:
    ledger(tmp_path, 12, merged="2026-01-08T00:00:00Z", through="2026-01-21T23:59:59Z")

    report = evaluate(tmp_path, "pilot", CUTOFF)
    arm = report["kora"]

    assert isinstance(arm, dict)
    assert arm["accepted"] == 1
    assert arm["recurrence_assessed"] == 0
    assert arm["recurrence_rate"] is None


def test_late_merge_earns_no_acceptance(tmp_path: Path) -> None:
    ledger(tmp_path, 12, merged="2026-01-08T00:00:01Z")

    report = evaluate(tmp_path, "pilot", CUTOFF)
    arm = report["kora"]

    assert isinstance(arm, dict)
    assert arm["accepted"] == 0
    assert arm["minutes_per_accepted"] is None


@pytest.mark.parametrize(("pairs", "mismatch"), [(4, False), (12, True)])
def test_refuse_incomparable_pilot(tmp_path: Path, pairs: int, mismatch: bool) -> None:
    ledger(tmp_path, pairs, mismatch=mismatch)

    with pytest.raises(Invalid) as error:
        evaluate(tmp_path, "pilot", CUTOFF)

    assert str(error.value) == (
        "tasks.csv line 3: invalid or mismatched task class"
        if mismatch
        else "wrong pair count for stage"
    )

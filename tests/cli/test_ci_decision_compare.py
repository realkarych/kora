import asyncio
import json
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.db.tables import graph
from kora.db.team_authentication import TeamDirectory
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject, JsonValue
from kora.ir.structured_json import decode_json
from kora.models.eval_compare import REQUEST_BYTES
from kora.models.graphs import DeployResponse
from kora.models.inbox import InboxPage, InboxReceipt, InboxReview
from kora.protocols.harness import (
    DenialSample,
    OutputCandidate,
    SessionResult,
    UnconfirmedSample,
)
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.runner.usage import UsageLedger
from kora.standalone.team_worker import TeamTurn
from tests.cli.test_rehearsal import CASES, EXAMPLES, OFFLINE, copy_examples
from tests.plugins.authentication.test_oidc import SUBJECT
from tests.team_authorization.conftest import (
    compiled_feedback_graph,
    directory,
    team_harness,
)
from tests.team_authorization.test_team_worker import (
    RecordedSupervisor,
    TeamCase,
    api_capture,
    case,
    client,
    preparer,
    signer,
    storage_dir,
)

__all__ = [
    "api_capture",
    "case",
    "client",
    "compiled_feedback_graph",
    "directory",
    "preparer",
    "signer",
    "storage_dir",
    "team_harness",
]

IMPROVE = Path("ci-decision/improve.py")
CANDIDATE = Path("ci-decision/candidate.py")
HINT = {"hint": "quote_mismatch", "quote": "expected 12, got 10"}
SCRIPT = Path("ci-decision/compare.py")
PROPOSAL = ("--proposal", "unit-tests")
AUDITED_SCRIPT = OFFLINE.replace("sys.argv[1]", "sys.argv.pop(1)")


def compare(
    home: Path, *args: str, payload: str = "", examples: Path = EXAMPLES
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", AUDITED_SCRIPT, examples / SCRIPT, *args],
        cwd=home,
        env={"HOME": str(home), "PATH": ""},
        input=payload,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def answers() -> JsonObject:
    return {
        "unit-tests": {"next_action": "inspect_test", "quote": "expected 12, got 10"},
        "integration-tests": {
            "next_action": "inspect_runner",
            "quote": "Runner lost connection",
        },
        "package": {
            "next_action": "get_upstream_log",
            "quote": "Upstream build failed",
        },
    }


def test_equal_totals_hide_a_regression(tmp_path: Path) -> None:
    home = tmp_path / "empty"
    home.mkdir()

    report = compare(home)

    assert report.returncode == 0, report.stderr
    assert not list(home.iterdir())
    target, runner, package = report.stdout.split("Control ")
    assert "Change fixed" in target
    assert "Change regressed" in runner
    assert "Runner lost connection during tests" in runner
    assert "Change still_failing" in package
    assert "A 1/3" in package
    assert "B 1/3" in package
    assert "Blocked" in package


def test_shorter_literal_quote_reaches_human_review(tmp_path: Path) -> None:
    payload = json.dumps(answers())

    report = compare(tmp_path, *PROPOSAL, payload=payload)

    assert report.returncode == 0, report.stderr
    assert report.stdout.count("Change fixed") == 2
    assert "Change still_passing" in report.stdout
    assert "'expected 12, got 10' (in log)" in report.stdout
    assert "B 3/3" in report.stdout
    assert "Ready for independent review" in report.stdout


def test_already_passing_target_cannot_demonstrate_a_fix(tmp_path: Path) -> None:
    payload = json.dumps(answers())

    report = compare(tmp_path, "--proposal", "integration-tests", payload=payload)

    assert report.returncode == 0, report.stderr
    assert "B 3/3" in report.stdout
    assert "Blocked" in report.stdout


def test_missing_answers_stay_in_denominator(tmp_path: Path) -> None:
    data = answers()
    del data["integration-tests"]
    data["package"] = None

    report = compare(tmp_path, *PROPOSAL, payload=json.dumps(data))

    assert report.returncode == 0, report.stderr
    assert report.stdout.count("Change incomplete") == 2
    assert report.stdout.count("B  missing") == 2
    assert "B 1/3" in report.stdout
    assert "Blocked" in report.stdout


def test_higher_total_cannot_offset_a_regression(tmp_path: Path) -> None:
    data = answers()
    data["integration-tests"] = {"next_action": "inspect_runner", "quote": "private"}

    report = compare(tmp_path, *PROPOSAL, payload=json.dumps(data))

    assert report.returncode == 0, report.stderr
    assert "private" not in report.stdout + report.stderr
    assert "Change regressed" in report.stdout
    assert "B 2/3" in report.stdout
    assert "Blocked" in report.stdout


@pytest.mark.parametrize(
    "invalid",
    [
        '{"unit-tests":null,"unit-tests":null}',
        '{"private":null}',
        '{"unit-tests":{"next_action":"inspect_test","quote":"  "}}',
        '{"unit-tests":{"next_action":"private","quote":"FAILED"}}',
        '{"unit-tests":{"next_action":"inspect_test","quote":"FAILED","A":{}}}',
        pytest.param(
            json.dumps(
                {"unit-tests": {"next_action": "inspect_test", "quote": "x" * 161}}
            ),
            id="oversize-quote",
        ),
        pytest.param("{}" + " " * REQUEST_BYTES, id="oversize-input"),
    ],
)
def test_invalid_proposal_discloses_no_answers(tmp_path: Path, invalid: str) -> None:
    payload = invalid + "\n"

    report = compare(tmp_path, *PROPOSAL, payload=payload)

    assert report.returncode == 1
    assert report.stdout == ""
    assert "Usage" not in report.stderr
    assert "private" not in report.stderr
    assert "Traceback" not in report.stderr


def copy_suite(directory: Path) -> list[JsonValue]:
    copy_examples(directory)
    shutil.copyfile(EXAMPLES / SCRIPT, directory / SCRIPT)
    cases = decode_json((directory / CASES).read_bytes())
    assert isinstance(cases, list)
    return cases


def test_duplicate_jobs_cannot_share_one_answer(tmp_path: Path) -> None:
    cases = copy_suite(tmp_path)
    (tmp_path / CASES).write_text(json.dumps([*cases, cases[0]]))
    payload = json.dumps(answers())

    report = compare(tmp_path, *PROPOSAL, payload=payload, examples=tmp_path)

    assert report.returncode == 1
    assert report.stdout == ""
    assert "distinct job" in report.stderr


def test_no_passing_control_blocks_review(tmp_path: Path) -> None:
    cases = copy_suite(tmp_path)
    (tmp_path / CASES).write_text(json.dumps([cases[0], cases[2]]))
    data = answers()
    del data["integration-tests"]

    report = compare(tmp_path, *PROPOSAL, payload=json.dumps(data), examples=tmp_path)

    assert report.returncode == 0, report.stderr
    assert "B 2/2" in report.stdout
    assert "Blocked" in report.stdout


def test_checkout_target_uses_existing_controls(tmp_path: Path) -> None:
    cases = copy_suite(tmp_path)
    quote = "AssertionError: expected ready, got pending"
    expected = {"next_action": "inspect_test", "quote": quote}
    checkout = {
        "params": {
            "job": "e2e-checkout",
            "log": f"FAILED tests/test_checkout.py::test_order_ready_banner - {quote}",
        },
        "expected": expected,
        "A": {"next_action": "inspect_runner", "quote": "FAILED"},
        "B": expected,
    }
    (tmp_path / CASES).write_text(json.dumps([*cases, checkout]))
    payload = json.dumps({**answers(), "e2e-checkout": expected})

    report = compare(
        tmp_path, "--proposal", "e2e-checkout", payload=payload, examples=tmp_path
    )

    assert report.returncode == 0, report.stderr
    assert "Target 'e2e-checkout'" in report.stdout
    assert "B 4/4" in report.stdout
    assert "Ready for independent review" in report.stdout


def preview(
    home: Path, payload: str, *, examples: Path = EXAMPLES, digest: str | None = None
) -> subprocess.CompletedProcess[str]:
    if digest is None:
        digest = sha256((examples / "ci-decision/graph.py").read_bytes()).hexdigest()
    return subprocess.run(
        [sys.executable, "-I", "-B", examples / CANDIDATE, "--preview", digest],
        cwd=home,
        env={"HOME": str(home), "PATH": "", "TMPDIR": str(home)},
        input=payload,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("hint", "line"),
    [
        (
            "quote_mismatch",
            "For inspect_test, quote both values if the log shows a mismatch.",
        ),
        (
            "prefer_assertion",
            "Do not infer a runner fault from FAILED alone.",
        ),
    ],
)
def test_preview_compiles_only_an_added_instruction(
    tmp_path: Path, hint: str, line: str
) -> None:
    source = (EXAMPLES / "ci-decision/graph.py").read_text()
    expected = source.replace("Quote a short", line + "\nQuote a short")
    digest = sha256(expected.encode()).hexdigest()

    result = preview(tmp_path, json.dumps({**HINT, "hint": hint}))

    assert result.returncode == 0, result.stderr
    assert f"Compiled candidate SHA-256 {digest}" in result.stderr
    assert "Preview only" in result.stderr
    edits = result.stdout.splitlines()[3:]
    assert [edit for edit in edits if edit.startswith(("+", "-"))] == ["+" + line]
    assert HINT["quote"] not in result.stdout
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "changes",
    [
        {"hint": "abstain"},
        {"hint": "private"},
        {"quote": " "},
        {"quote": "Runner lost connection"},
        {"quote": "private"},
        {"check": "private"},
    ],
)
def test_unusable_hint_produces_no_patch(
    tmp_path: Path, changes: dict[str, str]
) -> None:
    payload = json.dumps({**HINT, **changes})

    result = preview(tmp_path, payload)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "private" not in result.stderr
    assert "Traceback" not in result.stderr


def test_stale_graph_cannot_receive_a_hint(tmp_path: Path) -> None:
    payload = json.dumps(HINT)

    result = preview(tmp_path, payload, digest="0" * 64)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "digest" in result.stderr


def test_changed_example_needs_a_new_review(tmp_path: Path) -> None:
    cases = copy_suite(tmp_path)
    for script in (CANDIDATE, IMPROVE):
        shutil.copyfile(EXAMPLES / script, tmp_path / script)
    assert isinstance(cases[0], dict)
    cases[0]["A"] = cases[0]["expected"]
    (tmp_path / CASES).write_text(json.dumps(cases))

    result = preview(tmp_path, json.dumps(HINT), examples=tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "changed example" in result.stderr


class RecordedHint(RecordedSupervisor):
    async def run(
        self,
        payload: bytes,
        grant: GrantBinding,
        history: GrantHistorySnapshot,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> TeamTurn:
        await authorize()
        self.turns += 1
        request = decode_json(payload)
        assert isinstance(request, dict)
        config = request["config"]
        assert isinstance(config, dict)
        assert config["tool_policy"] == {"deny": ["*"]}
        assert request["secret_aliases"] == {}
        assert request["resources"] == []
        rendered = request["rendered"]
        assert isinstance(rendered, dict)
        prompt = rendered["prompt"]
        assert isinstance(prompt, str)
        data = decode_json(prompt.split("Input data (JSON)\n")[1].encode())
        cases = decode_json((EXAMPLES / CASES).read_bytes())
        assert isinstance(cases, list)
        assert isinstance(cases[0], dict)
        assert data == cases[0]["params"]
        assert "Runner lost connection" not in prompt
        assert "Upstream build failed" not in prompt
        result = SessionResult(
            harness="codex",
            installed_version=self.installation.harness.implementation_version,
            session_id=None,
            billing_class="api_key",
            stop_reason="completed",
            terminal_reason=None,
            api_error_status=None,
            error_class=None,
            error_summary=None,
            output=OutputCandidate(source="result_text", value=self.answer),
            output_diagnostic=None,
            usage=(),
            usage_coverage=UsageLedger().coverage(result_seen=True),
            turns=1,
            denials=DenialSample(items=(), total=0),
            denials_complete=True,
            unconfirmed_calls=UnconfirmedSample(items=(), total=0),
            policy_bypass=False,
        )
        return TeamTurn(
            "sha256:" + sha256(payload).hexdigest(),
            "fixture",
            result,
            self.closure(grant, history),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_recorded_suggestion_waits_for_team_review(
    case: TeamCase,
    directory: TeamDirectory,
    decision: str,
) -> None:
    compiled = compile_graph(EXAMPLES / IMPROVE)
    assert isinstance(compiled, CompiledGraph)
    cases = decode_json((EXAMPLES / CASES).read_bytes())
    assert isinstance(cases, list)
    assert isinstance(cases[0], dict)
    assert isinstance(cases[1], dict)
    params = cases[0]["params"]
    runner = RecordedHint(
        case.runner.worker,
        case.runner.installation,
        HINT,
        registry=case.runner.registry,
    )
    team = replace(case, runner=runner)
    name = "improve_ci_decision"
    base = "/api/v1/namespaces/default"
    path = f"{base}/graphs/{name}"
    async with case.service.database.transaction() as writer:
        await writer.execute(
            update(directory.membership)
            .where(directory.membership.c.owner_id == case.colleague)
            .values(approve=True)
        )
    async with team.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        reviewer = await case.login(browser, "colleague")
        deployed = await browser.post(
            path + "/versions",
            json={"graph": name, "ir": compiled.document, "resources": []},
            headers=operator,
        )
        assert deployed.status_code == 201, deployed.text
        version = DeployResponse.model_validate_json(deployed.content).graph_version_id
        async with case.service.database.read_transaction() as reader:
            graph_id = await reader.scalar(
                select(graph.c.id).where(
                    graph.c.namespace_id == case.service.namespace_id
                )
            )
        assert isinstance(graph_id, str)
        await case.enable(graph_id, True)

        control = await browser.post(
            path + "/runs",
            json={"params": cases[1]["params"], "graph_version": version},
            headers=operator | {"idempotency-key": "control"},
        )
        started = await browser.post(
            path + "/runs",
            json={"params": params, "graph_version": version},
            headers=operator | {"idempotency-key": "target"},
        )
        async with asyncio.timeout(30):
            await worker.run_once()
        inbox = base + "/inbox"
        page = await browser.get(inbox, headers=reviewer)
        (item,) = InboxPage.model_validate_json(page.content).items
        detail = await browser.get(f"{inbox}/{item.id}", headers=reviewer)
        review = InboxReview.model_validate_json(detail.content)
        answer = {"decision": decision, "revision": review.revision}
        url = f"{inbox}/{item.id}/respond"
        denied = await browser.post(url, json=answer, headers=operator)
        response = await browser.post(url, json=answer, headers=reviewer)

        assert control.status_code == 422
        assert started.status_code == 201
        assert item.run_id == started.json()["run_id"]
        assert item.graph_version_id == version
        assert runner.turns == 1
        assert review.result.output == HINT
        assert denied.status_code == 403
        assert response.status_code == 200, response.text
        receipt = InboxReceipt.model_validate_json(response.content)
        assert receipt.decision == decision
        assert receipt.run_status == (
            "succeeded" if decision == "approve" else "failed"
        )

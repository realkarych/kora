import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import update

from kora.__main__ import personal_access
from kora.api.application import create_application
from kora.api.graph_deployment_limits import IDENTITY
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.review_checks import CHECKOUT_INPUT
from kora.api.review_contract import Legacy, contract, review_source
from kora.api.run_result_route import RunResultRoute
from kora.client import KoraClient
from kora.client.extension_files import binding_file, provision
from kora.client.personal import personal_security
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.db.tables import graph, graph_version
from kora.db.tables import run as runs
from kora.engine.graph_version_identity import prepare_graph_version_identity
from kora.graph import CompiledGraph, CompileFindings, compile_graph
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_review import ReviewReceipt
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import (
    AuthenticationContext,
    Principal,
    TeamNamespaceGrant,
)
from kora.protocols.eval_cases import ReviewedCase
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)
from tests.api.personal_mcp import tool, tools
from tests.api.support import RequestIds, client_for
from tests.api.test_personal_extensions import LocalService, until, worker
from tests.api.test_run_review import DRAFT, HEADERS, PATH, recorded
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]

TRIAGE = """from pydantic import BaseModel
from kora.graph import PARAMS, Constant, Harness, Input, Project, Runtime, graph, node

class Decision(BaseModel):
    next_action: str
    quote: str

@graph(namespace="default", runtime=Runtime.LOCAL)
def checkout_notes():
"""
TRANSFORM = """
    result = node.transform("triage", inputs=[Input("data", PARAMS)],
        op=Project([Constant("next_action", "inspect_test"),
                    Constant("quote", "AssertionError: expected ready, got pending")]),
        output_schema=Decision)
"""
AGENT = """
    result = node.agent("triage", inputs=[Input("data", PARAMS)],
        prompt="triage", harness=Harness.CODEX, output_schema=Decision)
"""

LATENCY = """from pydantic import BaseModel
from kora import Graph
from kora.graph import PARAMS, Input, Runtime, branch, node

class Data(BaseModel):
    sample_count: int
    p95_ms: int

class Verdict(BaseModel):
    outcome: str

class Report(BaseModel):
    message: str

class Receipt(BaseModel):
    destination: str
    dry_run: bool
    status: str
    intent_digest: str

@Graph(namespace="default", runtime=Runtime.LOCAL, params=Data)
def latency_guard():
    verdict = node.evaluate("assess", inputs=[Input("measurement", PARAMS)],
        output_schema=Verdict, sha256="PIN")
    report = node.step("report", inputs=[Input("verdict", verdict.output)],
        output_schema=Report, sha256="REPORT", effect="read_only")
    publish = node.publish("publish", inputs=[Input("verdict", verdict.output)],
        destination="telegram:latency", output_schema=Receipt)
    branch("route", inputs=[Input("verdict", verdict.output)],
        when="inputs.verdict.outcome == 'pass'", then=publish, otherwise=report)
"""
ASSESS = b"""import json
import sys
data = json.load(sys.stdin)["input"]["measurement"]
outcome = "incomplete" if data["sample_count"] < 100 else (
    "fail" if data["p95_ms"] > 500 else "pass"
)
json.dump({"outcome": outcome}, sys.stdout)
"""
REPORT = b"""import json
import sys
json.load(sys.stdin)
json.dump({"message": "private-canary"}, sys.stdout)
"""
ROUTING = """from pydantic import BaseModel
from kora import Graph
from kora.graph import PARAMS, Input, Review, Runtime, node

class Parcel(BaseModel):
    country: str

class Route(BaseModel):
    lane: str

@Graph(namespace="default", runtime=Runtime.LOCAL, params=Parcel,
    review=Review(task="shipping", step="route", field="lane",
        outcomes=["domestic", "customs", "hold"], refusals=["hold"], baseline="hold"))
def parcel_router():
    _route = node.step("route", inputs=[Input("parcel", PARAMS)],
        output_schema=Route, sha256="PIN", effect="read_only")
"""
ROUTE = b"""import json
import sys
country = json.load(sys.stdin)["input"]["parcel"]["country"]
json.dump({"lane": "customs" if country == "FR" else "hold"}, sys.stdout)
"""


async def record(
    client: KoraClient,
    directory: Path,
    name: str,
    source: str,
    modules: dict[str, bytes],
    params: tuple[JsonObject, ...],
) -> list[str]:
    path = directory / "graph.py"
    if modules:
        source = source.replace(
            "PIN", sha256(next(iter(modules.values()))).hexdigest()
        ).replace("REPORT", sha256(REPORT).hexdigest())
    path.write_text(source)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    request = DeployRequest(
        graph=name, ir=OpaqueObject(compiled.document), resources=()
    )
    version = (await client.deploy("default", request)).response.graph_version_id
    runs: list[str] = []
    with personal_security(personal_access()):
        for node, module in modules.items():
            provision(directory, binding_file(version[3:], node, None), module)
        for index, data in enumerate(params):
            start = TriggerRequest(params=OpaqueObject(data), graph_version=version)
            run = (
                await client.trigger("default", name, start, f"{name}-{index}")
            ).response
            assert isinstance(run, AcceptedRun)
            await until(client, run.run_id, "run.succeeded")
            runs.append(run.run_id)
        for node in modules:
            provision(directory, binding_file(version[3:], node, None), None)
    return runs


def curate(receipt: httpx.Response, expected: str) -> ReviewedCase:
    assert receipt.status_code == 200, receipt.text
    draft = ReviewReceipt.model_validate_json(receipt.content).draft
    assert draft
    assert not draft.reproducible
    assert draft.review
    return ReviewedCase.model_validate_json(
        json.dumps(
            {
                **draft.model_dump(mode="json"),
                "expected": expected,
                "partition": "held_out",
                "reviewer_id": "curator",
                "label_revision": 1,
                "sanitization": "reviewed_clean",
                "reproducible": True,
            }
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["checkout_notes", "ci_decision", "flaky_test"])
@pytest.mark.parametrize(
    ("step", "can_review"),
    [(TRANSFORM, False), (AGENT, True)],
    ids=["transform", "agent"],
)
async def test_ci_review_depends_on_step_and_schema_after_rename(
    scenario: Scenario, name: str, step: str, can_review: bool
) -> None:
    quote = "AssertionError: expected ready, got pending"
    answer: JsonObject = {"next_action": "inspect_test", "quote": quote}
    scenario.answers["triage"] = answer
    [run] = await record(
        scenario.client,
        scenario.path.parent,
        name,
        TRIAGE.replace("checkout_notes", name) + step,
        {},
        ({"job": "checkout", "log": quote},),
    )
    result = (await scenario.client.get_run_result("default", run)).response
    path = PATH.format(run=run)
    headers = {"authorization": "Bearer " + scenario.credential}
    assess = {
        "key": "check",
        "operation": {"action": "assess", "task_id": "T1", "expected": "inspect_test"},
    }

    async with client_for(scenario.application) as client:
        view = await client.get(path, headers=headers)
        checked = await client.post(path, json=assess, headers=headers)
        draft = await client.post(path, json=DRAFT, headers=headers)

    assert result.output == answer
    assert view.status_code == 200, view.text
    assert view.json()["can_review"] is can_review
    if can_review and name != "ci_decision":
        assert view.json()["checker"] == "ci_decision.v1"
    else:
        assert "checker" not in view.json()
    if can_review:
        assert checked.status_code == draft.status_code == 200
        assert checked.json()["entry"]["assessment"]["check"] == "pass"
        assert draft.json()["draft"]["task_class"] == "ci_decision"
    else:
        assert checked.status_code == draft.status_code == 422
        errors = checked.json()["error"]["details"]["errors"]
        assert errors == draft.json()["error"]["details"]["errors"]
        assert errors[0]["path"] == ["graph"]
        assert "can_review" in errors[0]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", [Legacy.CI, Legacy.CHECKOUT])
async def test_review_diagnostics_follow_the_matched_rule(
    scenario: Scenario, rule: Legacy
) -> None:
    source = TRIAGE + AGENT
    params: JsonObject
    if rule is Legacy.CI:
        name = "flaky_test"
        params = {"job": "shipping", "log": "runner unavailable"}
        scenario.answers["triage"] = {
            "next_action": "inspect_runner",
            "quote": "runner unavailable",
        }
        foreign = "change"
    else:
        name = "ci_decision"
        params = CHECKOUT_INPUT
        source = source.replace(
            "next_action: str\n    quote: str",
            "file: str\n    action: str\n    seconds: int",
        )
        scenario.answers["triage"] = {
            "file": "tests/test_checkout.py",
            "action": "sleep",
            "seconds": 2,
        }
        foreign = "inspect_runner"
    matching, unrelated = await record(
        scenario.client,
        scenario.path.parent,
        name,
        source.replace("checkout_notes", name),
        {},
        (params, {"shipment": "private-value"}),
    )
    headers = {"authorization": "Bearer " + scenario.credential}
    assess = {
        "key": "check",
        "operation": {"action": "assess", "task_id": "T1", "expected": foreign},
    }

    async with client_for(scenario.application) as client:
        view = await client.get(PATH.format(run=matching), headers=headers)
        rejected = await client.post(
            PATH.format(run=matching), json=assess, headers=headers
        )
        inputs = await client.post(
            PATH.format(run=unrelated), json=DRAFT, headers=headers
        )

    assert view.json()["outcomes"] == list(rule.outcomes)
    assert rejected.status_code == inputs.status_code == 422
    label = rejected.json()["error"]["details"]["errors"][0]
    assert label["path"] == ["operation", "expected"]
    assert all(value in label["message"] for value in rule.outcomes)
    assert foreign not in label["message"]
    finding = inputs.json()["error"]["details"]["errors"][0]
    assert finding["path"] == ["graph", "params"]
    assert "Review" in finding["message"]
    assert "private-value" not in inputs.text
    for spelling in Legacy:
        assert spelling.value not in label["message"] + finding["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["parcel", "counts", "custom_labels", "invoice"])
async def test_shared_field_names_do_not_offer_an_unusable_tutorial_check(
    scenario: Scenario, shape: str
) -> None:
    params: JsonObject = {"job": "shipping", "log": "held"}
    answer: JsonObject = {"next_action": "dispatch", "quote": "held"}
    graph_source = TRIAGE + AGENT
    if shape == "parcel":
        params = {"shipment": "held"}
    elif shape == "counts":
        graph_source = graph_source.replace("next_action: str", "next_action: int")
        answer["next_action"] = 7
    elif shape == "invoice":
        params = CHECKOUT_INPUT
        graph_source = "from typing import Literal\n" + graph_source.replace(
            "next_action: str\n    quote: str",
            'file: Literal["invoice.csv"]\n    action: str\n    seconds: int',
        )
        answer = {"file": "invoice.csv", "action": "sleep", "seconds": 2}
    else:
        graph_source = "from typing import Literal\n" + graph_source.replace(
            "next_action: str", 'next_action: Literal["dispatch", "hold"]'
        )
    scenario.answers["triage"] = answer
    [run] = await record(
        scenario.client,
        scenario.path.parent,
        "checkout_notes",
        graph_source,
        {},
        (params,),
    )
    headers = {"authorization": "Bearer " + scenario.credential}
    path = PATH.format(run=run)

    async with client_for(scenario.application) as client:
        view = await client.get(path, headers=headers)
        draft = await client.post(path, json=DRAFT, headers=headers)

    assert view.status_code == 200, view.text
    assert not view.json()["can_review"]
    assert not view.json()["judge_enabled"]
    assert "outcomes" not in view.json()
    assert draft.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["improve_ci_decision", "review_checkout_learning", "customs_gate"]
)
async def test_explicit_review_keeps_production_evidence_after_rename(
    scenario: Scenario, name: str
) -> None:
    [run] = await record(
        scenario.client,
        scenario.path.parent,
        name,
        ROUTING.replace("parcel_router", name),
        {"route": ROUTE},
        ({"country": "FR"},),
    )
    headers = {"authorization": "Bearer " + scenario.credential}
    path = PATH.format(run=run)
    command = {
        "key": "assess",
        "operation": {"action": "assess", "task_id": "P9", "expected": "customs"},
    }

    async with client_for(scenario.application) as client:
        view = await client.get(path, headers=headers)
        checked = await client.post(path, json=command, headers=headers)
        draft = await client.post(path, json=DRAFT, headers=headers)

    assert view.status_code == 200, view.text
    assert view.json()["origin"] == "production"
    assert view.json()["can_review"]
    assert checked.status_code == 200, checked.text
    assert checked.json()["entry"]["assessment"]["check"] == "pass"
    assert draft.status_code == 200, draft.text
    assert curate(draft, "customs").task_class == "shipping"


@pytest.mark.asyncio
async def test_declared_review_does_not_turn_improvement_into_production(
    scenario: Scenario,
) -> None:
    [run] = await record(
        scenario.client,
        scenario.path.parent,
        "improve_ci_decision",
        ROUTING.replace("parcel_router", "improve_ci_decision"),
        {"route": ROUTE},
        ({"country": "FR"},),
    )
    async with scenario.database.transaction() as writer:
        await writer.execute(
            update(runs)
            .where(runs.c.id == run.removeprefix("run_"))
            .values(idempotency_key="kora/improvement/example")
        )
    headers = {"authorization": "Bearer " + scenario.credential}
    path = PATH.format(run=run)

    async with client_for(scenario.application) as client:
        view = await client.get(path, headers=headers)
        draft = await client.post(path, json=DRAFT, headers=headers)

    assert view.status_code == 200, view.text
    assert view.json()["origin"] == "unknown"
    assert not view.json()["can_review"]
    assert not view.json()["causes"]
    assert draft.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("task", [Legacy.CI, Legacy.CHECKOUT])
async def test_legacy_review_still_uses_graph_name(
    database: Database, task: Legacy
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id[4:]
    async with database.transaction() as writer:
        await writer.execute(update(graph).values(name=task.value))
    async with database.read_snapshot() as reader:
        item = await review_source(reader, saved.namespace, identity)

        rule = await contract(reader, saved.namespace, item)

    assert item.legacy_encoding
    assert rule is task


@pytest.mark.asyncio
async def test_saved_verdict_detects_regression_after_rename(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    params: tuple[JsonObject, ...] = (
        {"sample_count": 120, "p95_ms": 501},
        {"sample_count": 99, "p95_ms": 100},
    )
    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
        httpx.AsyncClient(
            base_url=url,
            headers={"authorization": "Bearer " + issued.cli_credential},
            trust_env=False,
        ) as http,
    ):
        first, small = await record(
            client,
            storage_dir,
            "latency_guard",
            LATENCY,
            {"assess": ASSESS, "report": REPORT},
            params,
        )
        second, other_small = await record(
            client,
            storage_dir,
            "renamed",
            LATENCY.replace("latency_guard", "renamed"),
            {"assess": ASSESS.replace(b"500", b"600"), "report": REPORT},
            params,
        )
        receipt = (await client.get_run_result("default", second)).response
        path = PATH.format(run=first)
        other = PATH.format(run=second)
        draft = await http.post(path, json=DRAFT)
        example = curate(draft, "fail").model_dump(mode="json")
        control = await http.post(
            PATH.format(run=small),
            json={
                "key": "control",
                "operation": {
                    **child(DRAFT, "operation"),
                    "task_id": "T2",
                    "case_id": "small",
                },
            },
        )
        pairs = [
            {"example": example, "candidate_run_id": second},
            {
                "example": curate(control, "incomplete").model_dump(mode="json"),
                "candidate_run_id": other_small,
            },
        ]
        plan = parse_json_object(
            {"key": "preview", "operation": {"action": "preview", "cases": pairs}}
        )
        assess = {
            "key": "check",
            "operation": {
                "action": "assess",
                "task_id": "T1",
                "expected": "fail",
                "example": example,
            },
        }

        views = [await http.get(route) for route in (path, other)]
        renamed = await http.post(other, json=DRAFT)
        checks = [await http.post(route, json=assess) for route in (path, other)]
        preview = await http.post(path, json=plan)
        cli = await kora(
            ["eval", "review", first, "--namespace", "default", "--action", "--json"],
            {"KORA_URL": url, "KORA_TOKEN": issued.cli_credential},
            stdin=canonical_bytes(plan),
        )
        async with tools(url, issued, "operating") as session:
            mcp = await tool(
                session,
                "kora_run_review",
                {"namespace": "default", "run_id": first, "command": plan},
            )
        assert preview.status_code == 200, preview.text
        digest = preview.json()["entry"]["comparison"]["plan_digest"]
        result = await http.post(
            path,
            json={
                "key": "compare",
                "operation": {
                    "action": "benchmark",
                    "cases": pairs,
                    "plan_digest": digest,
                    "accept_unknown_or_over": True,
                },
            },
        )
        example["review"]["baseline"] = "pass"
        forged = await http.post(
            path,
            json={"key": "changed", "operation": {"action": "preview", "cases": pairs}},
        )

    assert receipt.node_path == "publish"
    assert receipt.output["dry_run"] is True
    assert all(view.json()["can_review"] for view in views)
    assert all(
        view.json()["outcomes"] == ["pass", "fail", "incomplete"] for view in views
    )
    assert curate(renamed, "fail").review == curate(draft, "fail").review
    assert all(row.status_code == 200 for row in checks), [row.text for row in checks]
    assessments = [row.json()["entry"]["assessment"] for row in checks]
    assert [a["check"] for a in assessments] == ["pass", "fail"]
    assert all(a["step"] == "assess" for a in assessments)
    assert result.status_code == 200, result.text
    report = result.json()["entry"]["comparison"]
    assert report["checker"] == assessments[0]["checker"] == assessments[1]["checker"]
    assert cli.code == 0, cli
    assert (
        child(json.loads(cli.stdout), "entry", "comparison")
        == child(mcp, "entry", "comparison")
        == preview.json()["entry"]["comparison"]
    )
    assert [row["change"] for row in report["cases"]] == ["regressed", "still_passing"]
    assert report["live_calls"] == 0
    assert forged.status_code == 422
    assert all("private-canary" not in r.text for r in [*views, *checks, draft, result])


@pytest.mark.asyncio
async def test_recorded_matrix_and_cause_use_the_intermediate_review_rule(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    async with (
        running_app(service.application(preparer)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
        httpx.AsyncClient(
            base_url=url,
            headers={"authorization": "Bearer " + issued.cli_credential},
            trust_env=False,
        ) as http,
    ):
        [run] = await record(
            client,
            storage_dir,
            "latency_guard",
            LATENCY,
            {"assess": ASSESS, "report": REPORT},
            ({"sample_count": 99, "p95_ms": 100},),
        )
        path = PATH.format(run=run)
        example = curate(await http.post(path, json=DRAFT), "incomplete")
        assert example.review
        operation = {
            "action": "matrix_preview",
            "mode": "recorded",
            "plain": True,
            "cases": [example.model_dump(mode="json")],
            "variants": [
                {
                    "variant_id": "current",
                    "version_id": example.version_id,
                    "recordings": [run],
                }
            ],
        }

        preview = await http.post(path, json={"key": "plan", "operation": operation})
        assert preview.status_code == 200, preview.text
        matrix = await http.post(
            path,
            json={
                "key": "compare",
                "operation": {
                    **operation,
                    "action": "matrix_run",
                    "accept_unknown_or_over": True,
                    "plan_digest": preview.json()["entry"]["matrix"]["plan_digest"],
                },
            },
        )
        assessment = await http.post(
            path,
            json={
                "key": "check",
                "operation": {
                    "action": "assess",
                    "task_id": example.task_id,
                    "expected": "pass",
                },
            },
        )
        history = await http.get(path)
        [cause] = history.json()["causes"]
        confirmed = await http.post(
            path,
            json={
                "key": "confirm",
                "operation": {
                    "action": "confirm",
                    "cause_id": cause["cause_id"],
                    "reason": "verified",
                },
            },
        )

    assert matrix.status_code == 200, matrix.text
    report = matrix.json()["entry"]["matrix"]
    assert report["checker"] == example.review.digest
    assert {r["variant_id"]: r["outcome"] for r in report["rows"]} == {
        "code": "fail",
        "current": "pass",
    }
    assert assessment.json()["entry"]["assessment"]["check"] == "fail"
    assert cause["task_class"] == "evaluator"
    assert cause["step"] == "assess"
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["entry"]["sources"] == [run]
    assert "private-canary" not in matrix.text


@pytest.mark.asyncio
async def test_custom_outcomes_openapi_cli_and_mcp(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    prepare_directory(storage_dir)
    service = LocalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)
    assert isinstance(app.application, FastAPI)
    schemas = child(
        parse_json_object(app.application.openapi()), "components", "schemas"
    )
    async with (
        running_app(app) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
        httpx.AsyncClient(
            base_url=url,
            headers={"authorization": "Bearer " + issued.cli_credential},
            trust_env=False,
        ) as http,
        tools(url, issued, "operating") as session,
    ):
        [run] = await record(
            client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"},),
        )
        path = PATH.format(run=run)
        env = {"KORA_URL": url, "KORA_TOKEN": issued.cli_credential}
        args = ["eval", "review", run, "--namespace", "default", "--action", "--json"]
        target: JsonObject = {"namespace": "default", "run_id": run}
        operation: JsonObject = {
            "action": "assess",
            "task_id": "T1",
            "expected": "customs",
        }

        draft = await http.post(path, json=DRAFT)
        cli = await kora(args, env, stdin=canonical_bytes(DRAFT))
        mcp = await tool(session, "kora_run_review", {**target, "command": DRAFT})
        checked = await http.post(path, json={"key": "check", "operation": operation})
        unknown = await http.post(
            path,
            json={"key": "other", "operation": {**operation, "expected": "dispatch"}},
        )
        invalid = await tool(
            session,
            "kora_run_review",
            {
                **target,
                "command": {
                    "key": "other",
                    "operation": {**operation, "expected": "dispatch"},
                },
            },
            error="API003",
        )

    assert "review" in child(schemas, "CaseDraft", "properties")
    assert "enum" not in child(schemas, "Assess", "properties", "expected")
    assert cli.code == 0, cli
    assert draft.json() == json.loads(cli.stdout) == mcp
    case = curate(draft, "customs")
    assert case.task_class == "shipping"
    assert case.review
    assert case.review.refusals == ("hold",)
    assert checked.json()["entry"]["assessment"]["check"] == "pass"
    assert unknown.status_code == 422
    assert child(invalid, "error")["code"] == "API003"
    with pytest.raises(ValidationError):
        ReviewedCase.model_validate(case.model_dump() | {"source": "correct_refusal"})
    assert ReviewedCase.model_validate(
        case.model_dump() | {"source": "correct_refusal", "expected": "hold"}
    ).is_refusal


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('step="route"', 'step="missing"'),
        ('field="lane"', 'field="missing"'),
        ('"customs"', '"sk-private-canary"'),
        ('"customs"', '"hold"'),
        ('refusals=["hold"]', 'refusals=["skip"]'),
        ('baseline="hold"', 'baseline="unknown"'),
    ],
)
def test_invalid_review_rule_is_refused(tmp_path: Path, old: str, new: str) -> None:
    source = tmp_path / "graph.py"
    source.write_text(ROUTING.replace("PIN", "a" * 64).replace(old, new))

    compiled = compile_graph(source)

    assert isinstance(compiled, CompileFindings)
    assert "private-canary" not in str(compiled)


@pytest.mark.asyncio
async def test_team_review_requires_live_grants_and_matching_version_rule(
    database: Database, api_capture: Capture, tmp_path: Path
) -> None:
    saved = await recorded(database)
    clock = AuthorityClock()
    pair = saved.request.cases[0]
    source = tmp_path / "graph.py"
    declaration = (
        ROUTING.split("    _route =")[0].replace(
            "Input, Review", "Harness, Input, Review"
        )
        + """
    _route = node.agent("route", inputs=[Input("data", PARAMS)],
        prompt="Route the parcel", harness=Harness.CODEX, output_schema=Route)
"""
    )
    async with database.transaction() as writer:
        await writer.execute(update(graph).values(name="parcel_router"))
        for number, baseline in enumerate(("hold", "domestic"), start=1):
            source.write_text(
                declaration.replace('baseline="hold"', f'baseline="{baseline}"')
            )
            compiled = compile_graph(source)
            assert isinstance(compiled, CompiledGraph), compiled
            pin = prepare_graph_version_identity(compiled.document, {}, limits=IDENTITY)
            await writer.execute(
                update(graph_version)
                .where(graph_version.c.number == number)
                .values(
                    ir=pin.values.ir,
                    execution_contract=pin.values.execution_contract,
                    value_encoding_version=pin.values.value_encoding_version,
                    ir_digest=pin.digests.ir_digest,
                    execution_contract_digest=pin.digests.execution_contract_digest,
                    deployment_digest=pin.digests.deployment_digest,
                )
            )

    class Team(StaticTokenAuthenticator):
        grant = TeamNamespaceGrant(
            namespace_id=saved.namespace,
            viewer=True,
            operator=True,
            transcripts=True,
            approve=False,
            admin=False,
            editor=False,
        )

        async def authenticate_digest(
            self, digest: str, ctx: AuthenticationContext
        ) -> Principal:
            user = await super().authenticate_digest(digest, ctx)
            return Principal.model_validate(
                user.model_dump() | {"namespaces": (), "team_grants": (self.grant,)}
            )

    team = Team({}, database)
    full = team.grant
    app = create_application(
        team,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_result=RunResultRoute(database, saved.read),
    )
    path = PATH.format(run=pair.baseline_run_id)

    async with client_for(app) as client:
        draft = await client.post(path, json=DRAFT, headers=HEADERS)
        example = curate(draft, "customs").model_dump(mode="json")
        changed = await client.post(
            path,
            json={
                "key": "changed",
                "operation": {
                    "action": "preview",
                    "cases": [
                        {"example": example, "candidate_run_id": pair.candidate_run_id}
                    ],
                },
            },
            headers=HEADERS,
        )
        denied: list[int] = []
        for missing in ("viewer", "operator", "transcripts"):
            team.grant = full.model_copy(update={missing: False})
            denied.append(
                (await client.post(path, json=DRAFT, headers=HEADERS)).status_code
            )
        limited = await client.get(path, headers=HEADERS)
        team.grant = full
        clock.moment += timedelta(days=1)
        expired = await client.post(path, json=DRAFT, headers=HEADERS)

    assert changed.status_code == 422
    assert denied == [404, 403, 403]
    assert not limited.json()["can_review"]
    assert "outcomes" not in limited.json()
    assert expired.status_code == 404
    assert saved.reads == []
    assert "private-canary" not in draft.text

import asyncio
import json
from dataclasses import dataclass, field, replace
from pathlib import Path

import httpx
import pytest

from kora.api.application import create_application
from kora.api.benchmark_provider import Inference, RemoteBenchmark, configured_benchmark
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.review_checks import CHECKOUT_BOUNDARY_INPUT, CHECKOUT_INPUT
from kora.api.run_result_route import RunResultRoute
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.run_result import RunResult
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import (
    RequestIds,
    api_capture,
    application,
    client_for,
    deployment_services,
)
from tests.api.test_live_benchmark import examples, live_app, seed_cases, send
from tests.api.test_run_review import PATH
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.test_usage_acceptance import coverage
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer"]

ROUTER = """from typing import Literal
from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Review, Runtime, graph, node

class Parcel(BaseModel):
    postcode: str
    insured: bool
    weights: list[int]

class Manifest(BaseModel):
    shipment: Parcel
    channel: Literal["air"]

class Decision(BaseModel):
    lane: Literal["express", "hold"]
    policy: Literal["v1"]

@graph(namespace="default", runtime=Runtime.LOCAL, params=Manifest,
    review=Review(task="shipping", step="route", field="lane",
        outcomes=["express", "hold"], refusals=["hold"], baseline="hold"))
def parcel_router():
    _route = node.agent("route", inputs=[Input("manifest", PARAMS)],
        prompt="Choose a lane.", harness=Harness.CODEX, output_schema=Decision)
"""
PARCELS: tuple[JsonObject, ...] = (
    {
        "shipment": {"postcode": "private-canary", "insured": True, "weights": [1, 2]},
        "channel": "air",
    },
    {
        "shipment": {"postcode": "未定", "insured": False, "weights": []},
        "channel": "air",
    },
)


def deployment(directory: Path, name: str, source: str = ROUTER) -> DeployRequest:
    path = directory / "graph.py"
    path.write_text(source.replace("parcel_router", name))
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    ir = OpaqueObject(compiled.document)
    child(ir, "graph", "nodes", "route", "config")["harness"] = HARNESS
    return DeployRequest(graph=name, ir=ir, resources=())


async def deploy_versions(
    db: Database,
    capture: Capture,
    worker: DeploymentPreparer,
    *requests: DeployRequest,
    team: bool = False,
) -> tuple[str, list[str]]:
    async with db.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(db, ns, transcripts=True)
    services = deployment_services(db, worker, HARNESS)
    if team:
        services = replace(
            services,
            selection=replace(services.selection, harness="codex", team_agent=True),
        )
    app = application(db, capture, services)
    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as client:
        versions = [
            (await client.deploy("default", request)).response.graph_version_id
            for request in requests
        ]
    return ns, versions


async def matrix(
    client: httpx.AsyncClient,
    ids: tuple[str, ...],
    versions: list[str],
    labels: tuple[str, ...] = ("express", "hold"),
) -> JsonObject:
    cases = await examples(client, ids, labels=labels)
    return {
        "action": "matrix_preview",
        "mode": "live",
        "plain": True,
        "cases": [case.model_dump(mode="json") for case in cases],
        "variants": [
            {"variant_id": f"v{i}", "version_id": version, "profile": "lean"}
            for i, version in enumerate(versions)
        ],
    }


def run_command(preview: JsonObject, response: httpx.Response) -> JsonObject:
    assert response.status_code == 200, response.text
    return preview | {
        "action": "matrix_run",
        "authorize_spend": True,
        "plan_digest": response.json()["entry"]["matrix"]["plan_digest"],
    }


@dataclass
class Gateway(httpx.AsyncBaseTransport):
    outputs: tuple[JsonObject, ...] = ()
    status: int = 200
    block: bool = False
    calls: list[Inference] = field(default_factory=list[Inference])
    started: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["host"] == "inference.example"
        assert request.headers["authorization"] == "Bearer fake-gateway-token"
        payload = json.loads(request.content)
        packet = Inference.model_validate(payload["request"])
        assert payload["tools"] == []
        assert payload["max_output_tokens"] == 512
        assert payload["request_digest"] == packet.digest
        assert set(payload["request"]) == {
            "nonce",
            "version_id",
            "deployment_digest",
            "profile",
            "prompt",
            "data",
            "output_schema",
        }
        self.calls.append(packet)
        self.started.set()
        if self.block:
            try:
                await asyncio.Future[None]()
            finally:
                self.cancelled.set()
        reply = canonical_bytes(
            {
                "request_digest": packet.digest,
                "model": "small",
                "harness": "pi",
                "output": self.outputs[len(self.calls) - 1],
                "input_tokens": 10,
                "output_tokens": 5,
                "usd_estimate": "0.01",
            }
        )
        return httpx.Response(
            self.status,
            headers={"Content-Type": "application/json"},
            stream=httpx.ByteStream(reply),
        )

    async def resolve(self, host: str, port: int) -> tuple[str, ...]:
        assert (host, port) == ("inference.example", 443)
        return ("8.8.8.8",)

    def provider(self) -> RemoteBenchmark:
        provider = configured_benchmark(
            {
                "KORA_BENCHMARK_URL": "https://inference.example/benchmark",
                "KORA_BENCHMARK_TOKEN": "fake-gateway-token",
                "KORA_BENCHMARK_PROFILES": (
                    '[{"name":"lean","model":"small","harness":"pi",'
                    '"estimated_usd":"0.01"}]'
                ),
            }
        )
        assert provider
        return replace(provider, resolve=self.resolve, transport=self)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["parcel_router", "ci_decision"])
async def test_explicit_live_rule_and_recorded_parity(
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    tmp_path: Path,
    name: str,
) -> None:
    baseline = deployment(tmp_path, name)
    candidate = deployment(
        tmp_path,
        name,
        ROUTER.replace("Choose a lane.", "Review shipment.").replace(
            'Literal["v1"]', 'Literal["v2"]'
        ),
    )
    ns, versions = await deploy_versions(
        database, api_capture, preparer, baseline, candidate
    )
    ids = [
        await seed_cases(database, ns, name, version, PARCELS) for version in versions
    ]
    answers: dict[str, RunResult] = {}
    for row in range(len(PARCELS)):
        for column, version in enumerate(versions):
            identity = ids[column][row]
            lane = "hold" if row or column else "express"
            answers[identity] = RunResult(
                run_id=identity,
                graph_version_id=version,
                node_path="route",
                attempt_id="att_" + identity[4:],
                status="succeeded",
                usage=(),
                usage_coverage=coverage(),
                output=OpaqueObject({"lane": lane, "policy": f"v{column + 1}"}),
            )
    gateway = Gateway(tuple(answer.output for answer in answers.values()))

    async def read(namespace: str, identity: str) -> RunResult:
        assert namespace == ns
        return answers["run_" + identity]

    path = PATH.format(run=ids[0][0])
    async with client_for(
        live_app(database, api_capture, gateway.provider())
    ) as client:
        preview = await matrix(client, ids[0], versions)
        plan = await send(client, path, "plan", preview)
        command = run_command(preview, plan)
        assert not gateway.calls
        assert all(
            cell["issue"] is None
            for cell in plan.json()["entry"]["matrix"]["preflight"]
        )

        result = await send(client, path, "job", command)
        replay = await send(client, path, "job", command)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_result=RunResultRoute(database, read),
    )
    async with client_for(app) as client:
        saved: JsonObject = {
            **preview,
            "mode": "recorded",
            "variants": [
                {
                    "variant_id": f"v{i}",
                    "version_id": version,
                    "recordings": list(ids[i]),
                }
                for i, version in enumerate(versions)
            ],
        }
        prior = await send(client, path, "prior", saved)
        recorded = await send(
            client,
            path,
            "record",
            run_command(saved, prior)
            | {"authorize_spend": False, "accept_unknown_or_over": True},
        )

    assert result.status_code == recorded.status_code == 200, (
        result.text,
        recorded.text,
    )
    assert replay.content == result.content
    report = result.json()["entry"]["matrix"]
    assert report["state"] == "finished"
    assert report["rows"] == recorded.json()["entry"]["matrix"]["rows"]
    assert report["checker"] == recorded.json()["entry"]["matrix"]["checker"]
    assert report["rows"][4]["change"] == "regressed"
    assert report["rows"][5]["change"] == "still_passing"
    assert [score["passed"] for score in report["scores"]] == [1, 2, 1]
    assert [call.data for call in gateway.calls] == [
        p for p in PARCELS for _ in versions
    ]
    assert [call.prompt for call in gateway.calls] == [
        "Choose a lane.",
        "Review shipment.",
    ] * 2
    assert [call.output_schema for call in gateway.calls] == [
        child(request.ir, "graph", "nodes", "route", "config", "output_schema")
        for request in (baseline, candidate)
    ] * 2
    assert all("curator" not in call.model_dump_json() for call in gateway.calls)
    assert "private-canary" not in plan.text + result.text + recorded.text + json.dumps(
        api_capture.finish()
    )


@pytest.mark.asyncio
async def test_preflight_blocks_incompatible_versions_before_any_inference(
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    name = "shipping"
    changed_rule = deployment(
        tmp_path, name, ROUTER.replace('baseline="hold"', 'baseline="express"')
    )
    changed_schema = deployment(
        tmp_path, name, ROUTER.replace('Literal["air"]', 'Literal["sea"]')
    )
    extra_input = deployment(tmp_path, name)
    child(extra_input.ir, "graph", "nodes", "route", "inputs")["copy"] = {
        "type": "StructuredOutput",
        "from": "$params",
    }
    environment = deployment(tmp_path, name)
    child(environment.ir, "graph", "nodes", "route", "config")["env"] = {
        "TOKEN": "env-canary"
    }
    ns, versions = await deploy_versions(
        database,
        api_capture,
        preparer,
        deployment(tmp_path, name),
        changed_rule,
        changed_schema,
        extra_input,
        environment,
        deployment(tmp_path, "unrelated"),
    )
    ids = await seed_cases(database, ns, name, versions[0], PARCELS[:1])
    path = PATH.format(run=ids[0])
    gateway = Gateway()
    async with client_for(
        live_app(database, api_capture, gateway.provider())
    ) as client:
        preview = await matrix(client, ids, versions)

        plan = await send(client, path, "plan", preview)
        result = await send(client, path, "job", run_command(preview, plan))

    issues = [cell["issue"] for cell in plan.json()["entry"]["matrix"]["preflight"]]
    assert issues == [
        None,
        None,
        "unsupported_graph",
        "input_mismatch",
        "unsupported_graph",
        "unsupported_graph",
        "unsupported_graph",
    ]
    assert result.status_code == 409
    assert gateway.calls == []
    assert "env-canary" not in plan.text + result.text + json.dumps(
        api_capture.finish()
    )


@pytest.mark.asyncio
async def test_custom_rule_requires_live_authorization_and_stops_without_retry(
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    name = "distribution"
    ns, versions = await deploy_versions(
        database, api_capture, preparer, deployment(tmp_path, name)
    )
    ids = await seed_cases(database, ns, name, versions[0], PARCELS)
    path = PATH.format(run=ids[0])
    await token(database, ns, "no-transcript-credential")
    gateway = Gateway(block=True)
    async with client_for(
        live_app(database, api_capture, gateway.provider())
    ) as client:
        preview = await matrix(client, ids, versions)
        plan = await send(client, path, "plan", preview)
        command = run_command(preview, plan)

        denied = await client.post(
            path,
            headers=authorization("no-transcript-credential"),
            json={"key": "denied", "operation": command},
        )
        stale = await send(client, path, "stale", command | {"repeats": 2})
        unpaid = await send(
            client, path, "unpaid", command | {"authorize_spend": False}
        )
        assert not gateway.calls
        pending = asyncio.create_task(send(client, path, "job", command))
        try:
            await asyncio.wait_for(gateway.started.wait(), 5)
            stop = await send(
                client, path, "stop", {"action": "stop", "benchmark_key": "job"}
            )
            initial = await asyncio.wait_for(asyncio.shield(pending), 3)
            replay = await send(client, path, "job", command)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    assert denied.status_code == 403
    assert stale.status_code == unpaid.status_code == initial.status_code == 409
    assert stop.status_code == replay.status_code == 200
    report = replay.json()["entry"]["matrix"]
    assert report["state"] == "cancelled"
    assert report["completed"] == 1
    assert len(gateway.calls) == 1
    assert gateway.cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "status", "state", "outcome"),
    [
        ({"lane": "express", "policy": "output-canary"}, 200, "finished", "fail"),
        ({}, 200, "finished", "fail"),
        ({"detail": "output-canary"}, 503, "failed", "incomplete"),
    ],
)
async def test_custom_rule_requires_valid_gateway_output(
    output: JsonObject,
    status: int,
    state: str,
    outcome: str,
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    name = "distribution"
    ns, versions = await deploy_versions(
        database, api_capture, preparer, deployment(tmp_path, name)
    )
    ids = await seed_cases(database, ns, name, versions[0], PARCELS[:1])
    path = PATH.format(run=ids[0])
    gateway = Gateway((output,), status)
    async with client_for(
        live_app(database, api_capture, gateway.provider())
    ) as client:
        preview = await matrix(client, ids, versions)
        plan = await send(client, path, "plan", preview)

        result = await send(client, path, "job", run_command(preview, plan))

    assert result.status_code == 200, result.text
    report = result.json()["entry"]["matrix"]
    assert report["state"] == state
    assert report["rows"][1]["outcome"] == outcome
    assert len(gateway.calls) == 1
    assert "output-canary" not in result.text + json.dumps(api_capture.finish())


@pytest.mark.asyncio
async def test_checkout_keeps_the_exact_boundary_fixture_and_checker(
    database: Database, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    compiled = compile_graph(Path("examples/flaky-test/graph.py"))
    assert isinstance(compiled, CompiledGraph)
    ir = OpaqueObject(compiled.document)
    child(ir, "graph", "nodes", "propose", "config")["harness"] = HARNESS
    request = DeployRequest(graph="flaky_test", ir=ir, resources=())
    ns, versions = await deploy_versions(database, api_capture, preparer, request)
    inputs = (CHECKOUT_INPUT, CHECKOUT_BOUNDARY_INPUT)
    ids = await seed_cases(database, ns, request.graph, versions[0], inputs)
    path = PATH.format(run=ids[0])
    patch: JsonObject = {"file": "tests/test_checkout.py", "seconds": 4}
    gateway = Gateway(
        (patch | {"action": "sleep"}, patch | {"action": "wait_for_update"})
    )
    async with client_for(
        live_app(database, api_capture, gateway.provider())
    ) as client:
        preview = await matrix(client, ids, versions, ("change", "change"))
        plan = await send(client, path, "plan", preview)

        result = await send(client, path, "job", run_command(preview, plan))

    assert result.status_code == 200, result.text
    report = result.json()["entry"]["matrix"]
    assert report["state"] == "finished"
    assert [score["passed"] for score in report["scores"]] == [2, 1]
    assert report["rows"][2]["defect_masked"]
    assert tuple(call.data for call in gateway.calls) == inputs


@pytest.mark.asyncio
async def test_wait_after_reviewed_agent_blocks_the_whole_live_run(
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    name = "shipping"
    source = (
        ROUTER.replace('"manifest"', '"data"')
        + '    node.human_input("review", result=_route, question="Ready?")\n'
    )
    request = deployment(tmp_path, name, source)
    child(request.ir, "graph", "nodes", "route", "config")["harness"] = "codex"
    ns, versions = await deploy_versions(
        database, api_capture, preparer, request, team=True
    )
    ids = await seed_cases(database, ns, name, versions[0], PARCELS[:1])
    path = PATH.format(run=ids[0])
    gateway = Gateway()
    async with client_for(
        live_app(database, api_capture, gateway.provider())
    ) as client:
        preview = await matrix(client, ids, versions)

        plan = await send(client, path, "plan", preview)
        result = await send(client, path, "job", run_command(preview, plan))

    assert (
        plan.json()["entry"]["matrix"]["preflight"][1]["issue"] == "unsupported_graph"
    )
    assert result.status_code == 409
    assert not gateway.calls

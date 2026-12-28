import asyncio
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_version, node_instance
from kora.engine.report_inputs import SummarySource
from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection, check_deployment_document
from kora.ir.document import GraphDocument
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import (
    NamedInputs,
    PersonalDraft,
)
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.pi.personal_stream import MODEL as PI_MODEL
from kora.protocols.time import SystemClock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.agent_records import AgentRecords
from kora.standalone.personal_service import PersonalService
from tests.api.deployment_cases import DEFAULT_POLICY
from tests.api.personal_dag_support import (
    HEADER,
    api_capture,
    preparer,
    running_scenario,
    storage_dir,
)
from tests.api.support import lifespan
from tests.api.test_compare_matches import no_result
from tests.engine.graph_output_cases import child

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_pi_branch_consumes_named_agent_and_transform_outputs(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    body = """
    classify = node.agent(
        "classify", harness=Harness.PI, prompt="classify",
        inputs=[Input("ticket", PARAMS)],
        outputs=[StructuredOutput("decision")], output_schema=Note,
    )
    accepted = node.transform(
        "accepted", inputs=[Input("p", PARAMS)],
        op=Project([Copy("text", "p.text")]), output_schema=Note,
    )
    declined = node.transform(
        "declined", inputs=[Input("p", PARAMS)],
        op=Project([Constant("text", "declined")]), output_schema=Note,
    )
    branch(
        "route", inputs=[Input("result", classify.port)],
        when="inputs.result.text == 'accept'", then=accepted, otherwise=declined,
    )
    audit = node.agent(
        "audit", harness=Harness.PI, prompt="audit",
        trigger_rule=TriggerRule.ONE_SUCCESS,
        inputs=[
            Input("a", optional(accepted.output)),
            Input("b", optional(declined.output)),
        ],
        output_schema=Note,
    )
    """
    params: JsonObject = {"text": "ticket"}
    answers: dict[str, JsonObject] = {
        "classify": {"text": "accept"},
        "audit": {"text": "verified"},
    }
    mixed = storage_dir / "mixed.py"
    mixed.write_text(
        HEADER + body.replace("harness=Harness.PI", "harness=Harness.CODEX", 1)
    )
    compiled = compile_graph(mixed)
    assert isinstance(compiled, CompiledGraph)
    document = GraphDocument.model_validate(compiled.document)

    mismatches = {
        harness: [
            issue.path
            for issue in check_deployment_document(
                document,
                DeploymentSelection(harness, UNENFORCED, personal=True),
                DEFAULT_POLICY,
            ).diagnostics.errors
            if issue.code == "IR018"
        ]
        for harness in ("codex", "pi")
    }
    async with running_scenario(
        storage_dir, api_capture, preparer, harness="pi"
    ) as active:
        result = await active.execute(body, params, answers)

    assert mismatches == {
        "codex": [("graph", "nodes", "audit", "config", "harness")],
        "pi": [("graph", "nodes", "classify", "config", "harness")],
    }
    assert result == answers["audit"]
    assert active.prompts == {"classify": {"ticket": params}, "audit": {"a": params}}
    assert active.states["declined"] == "skipped"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_restart_replays_named_versions_and_rejects_changed_binding(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi"],
) -> None:
    body = """
    tags = node.agent(
        "tags", harness=Harness.CODEX, prompt="tags", inputs=[Input("rows", PARAMS)],
        outputs=[StructuredOutput("batch")], output_schema=Batch,
    )
    unique = node.transform(
        "unique", inputs=[Input("rows", select(tags.port, "items"))],
        op=Merge(mode=MergeMode.CONCAT, dedup_by="customer_id"), output_schema=Batch,
    )
    """.replace("harness=Harness.CODEX", f"harness=Harness.{harness.upper()}")
    first: JsonObject = {"id": "M1", "language": "es", "customer_id": "C1"}
    second: JsonObject = {"id": "M2", "language": "ru", "customer_id": "C1"}
    async with running_scenario(
        storage_dir, api_capture, preparer, harness=harness
    ) as active:
        result = await active.execute(body, {}, {"tags": {"items": [first, second]}})
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    restored = await prepare_database(settings, exists, clock)
    database = Database(settings, observe_sqlite_serving=True)
    reader = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = reader.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", active.credential, asgi_app=app) as client,
        ):
            await reader.recover()
            replay = (await client.get_run_result("default", active.run_id)).response
            async with database.transaction() as writer:
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == active.run_id[4:],
                        node_instance.c.node_path == "unique",
                    )
                    .values(consumed_versions={})
                )

            assert restored.cli_credential is None
            assert replay.output == result == {"items": [first]}
            assert [row.model for row in replay.usage] == [
                PI_MODEL if harness == "pi" else "fixture"
            ]
            await no_result(client, active.run_id, 503)
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_reopen_legacy_single_parameter_requests(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    class LegacyInputs(NamedInputs):
        def rendered(self, prompt: str) -> str:
            return (
                prompt
                + "\n\nInput data (JSON)\n"
                + canonical_bytes(self.params).decode()
            )

    class LegacyRecords(AgentRecords):
        async def prepare_draft(
            self, claim: WorkerClaim, descriptor: ClaimRequestDescriptor | None = None
        ) -> tuple[PersonalDraft | NamedInputs | None, SummarySource | None]:
            inputs, source = await super().prepare_draft(claim, descriptor)
            assert isinstance(inputs, NamedInputs)
            ((name, binding),) = inputs.bindings.items()
            assert isinstance(binding, dict)
            return LegacyInputs(
                inputs.run_id,
                inputs.graph_version_id,
                inputs.node_path,
                inputs.params,
                inputs.bindings,
                [{"name": name, **binding}],
                inputs.values,
            ), source

    params: JsonObject = {"text": "ticket"}
    answer: JsonObject = {"text": "accepted"}
    requests: list[str] = []
    prompts: list[JsonObject] = []
    async with running_scenario(
        storage_dir, api_capture, preparer, records=LegacyRecords
    ) as active:
        active.answers["triage"] = answer
        for name, trigger in (
            ("tickets", ""),
            ("data", "trigger_rule=TriggerRule.ALL_SUCCESS,"),
        ):
            active.path.write_text(
                HEADER + '    triage = node.agent("triage", harness=Harness.CODEX, '
                'prompt="triage", '
                + f'inputs=[Input("{name}", PARAMS)], {trigger}'
                + " output_schema=Note)\n"
            )
            compiled = compile_graph(active.path)
            assert isinstance(compiled, CompiledGraph)
            deploy = DeployRequest(
                graph="workflow", ir=OpaqueObject(compiled.document), resources=()
            )
            version = (await active.client.deploy("default", deploy)).response
            trigger_request = TriggerRequest(
                params=OpaqueObject(params), graph_version=version.graph_version_id
            )
            accepted = (
                await active.client.trigger(
                    "default", "workflow", trigger_request, f"legacy-{name}"
                )
            ).response
            assert isinstance(accepted, AcceptedRun)
            async with asyncio.timeout(90):
                await active.delivered.get()
            requests.append(accepted.run_id)
            prompts.append(active.prompts["triage"])
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    await prepare_database(settings, exists, clock)
    database = Database(settings, observe_sqlite_serving=True)
    service = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", active.credential, asgi_app=app) as client,
        ):
            await service.recover()
            results = [
                (await client.get_run_result("default", run_id)).response.output
                for run_id in requests
            ]
            async with database.transaction() as writer:
                await writer.execute(
                    update(node_instance)
                    .where(node_instance.c.run_id == requests[0][4:])
                    .values(consumed_versions={"tickets": "unexpected"})
                )

            await no_result(client, requests[0], 503)

            assert prompts == [params, params]
            assert results == [answer, answer]
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_reopen_original_feedback_and_weekly_report_trigger_rules(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    examples = Path(__file__).resolve().parents[2] / "examples"
    requests: list[str] = []
    observed: list[JsonObject] = []
    params: JsonObject = {
        "messages": [{"id": "M1", "customer_id": "C1", "text": "Late parcel"}]
    }
    answer: JsonObject = {"groups": [{"topic": "delivery", "message_ids": ["M1"]}]}
    weekly: JsonObject = {
        "topics": [{"topic": "delivery", "customers": 1, "message_ids": ["M1"]}]
    }
    tickets: JsonObject = {f"M{index}": "billing" for index in range(1, 5)}
    cases = (
        ("weekly-report", "one_success", params, answer),
        ("weekly-report", "none_failed_min_one_success", params, answer),
        ("feedback", "all_done", tickets, tickets),
        ("feedback", "none_failed", tickets, tickets),
    )
    async with running_scenario(storage_dir, api_capture, preparer) as active:
        for example, rule, inputs, response in cases:
            compiled = compile_graph(examples / example / "graph.py")
            assert isinstance(compiled, CompiledGraph)
            raw = compiled.document
            node = child(raw, "graph", "nodes", "triage")
            node["trigger_rule"] = rule
            prompt = str(child(node, "config")["prompt"]).splitlines()[0]
            active.answers[prompt] = response
            graph = example.replace("-", "_")
            deploy = DeployRequest(graph=graph, ir=OpaqueObject(raw), resources=())
            version = (await active.client.deploy("default", deploy)).response
            request = TriggerRequest(
                params=OpaqueObject(inputs), graph_version=version.graph_version_id
            )
            accepted = (
                await active.client.trigger(
                    "default", graph, request, f"original-{rule}"
                )
            ).response
            assert isinstance(accepted, AcceptedRun)
            async with asyncio.timeout(90):
                for _ in child(raw, "graph", "nodes"):
                    await active.delivered.get()
            requests.append(accepted.run_id)
            observed.append(active.prompts[prompt])
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    await prepare_database(settings, exists, clock)
    database = Database(settings, observe_sqlite_serving=True)
    service = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)

    try:
        async with (
            lifespan(app),
            KoraClient("http://127.0.0.1", active.credential, asgi_app=app) as client,
        ):
            await service.recover()
            results = [
                (await client.get_run_result("default", run_id)).response.output
                for run_id in requests
            ]

            async with database.transaction() as writer:
                summary = await writer.scalar(
                    select(artifact_version.c.id).where(
                        artifact_version.c.run_id == requests[0][4:],
                        artifact_version.c.output_name == "summary",
                    )
                )
                await writer.execute(
                    update(node_instance)
                    .where(
                        node_instance.c.run_id == requests[0][4:],
                        node_instance.c.node_path == "rank",
                    )
                    .values(consumed_versions={"groups": summary})
                )
            await no_result(client, requests[0], 503)

            assert observed == [params, params, tickets, tickets]
            assert results == [weekly, weekly, tickets, tickets]
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_personal_dag_routes_each_step_to_its_own_agent(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    body = """
    first = node.agent(
        "first", harness=Harness.CODEX, prompt="first",
        inputs=[Input("ticket", PARAMS)], output_schema=Note,
    )
    second = node.agent(
        "second", harness=Harness.PI, prompt="second",
        inputs=[Input("draft", first.summary)], output_schema=Note,
    )
    third = node.agent(
        "third", harness=Harness.CLAUDE, prompt="third",
        inputs=[Input("draft", second.summary)], output_schema=Note,
    )
    """
    answers: dict[str, JsonObject] = {
        "first": {"text": "draft"},
        "second": {"text": "checked"},
        "third": {"text": "done"},
    }
    params: JsonObject = {"text": "ticket"}

    async with running_scenario(
        storage_dir,
        api_capture,
        preparer,
        additional_agents={"pi": storage_dir / "pi", "claude": storage_dir / "claude"},
    ) as active:
        result = await active.execute(body, params, answers)

    assert result == answers["third"]
    assert active.prompts == {
        "first": {"ticket": params},
        "second": {"draft": answers["first"]},
        "third": {"draft": answers["second"]},
    }

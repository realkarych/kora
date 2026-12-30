import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.judge_worker import JudgeInstallation
from kora.api.review_judge import JudgeReply, configured_judge
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import BootstrapResult, initialize
from kora.db.connection import Database
from kora.db.tables import judge_preference, namespace, run_inputs, run_review
from kora.db.tables import run as runs
from kora.engine.agent_node_config import JudgePolicy
from kora.engine.judge import Citation, JudgeRequest, Verdict
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.judge import JudgeSettings
from kora.models.run_review import ReviewCommand
from kora.protocols.judge import Source
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.personal_mcp import tool, tools
from tests.api.run_read_support import authorization, token
from tests.api.support import client_for
from tests.api.test_custom_run_review import ROUTE, ROUTING, curate, record
from tests.api.test_judge_actions import RoutingPeer
from tests.api.test_personal_extensions import LocalService, worker
from tests.api.test_review_judge import CONFIG
from tests.api.test_run_review import DRAFT, PATH
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.test_agent_node_config import POLICY
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer", "storage_dir"]

QUESTION = "Does the selected route meet the delivery requirements?"
CHECK: JsonObject = {"action": "assess", "task_id": "order42", "expected": "customs"}


def change(
    revision: str,
    *,
    key: str = "options",
    output: bool = True,
    inputs: bool = False,
    question: str | None = QUESTION,
) -> JsonObject:
    return {
        "key": key,
        "operation": {
            "action": "judge_settings",
            "revision": revision,
            "enabled": inputs or output,
            "include_output": output,
            "include_input": inputs,
            "criterion": question,
        },
    }


async def settings(client: httpx.AsyncClient, run: str) -> JudgeSettings:
    response = await client.get(PATH.format(run=run))
    assert response.status_code == 200, response.text
    return JudgeSettings.model_validate(response.json()["judge_settings"])


@dataclass
class Trial:
    namespace_id: str
    peer: RoutingPeer
    service: LocalService
    http: httpx.AsyncClient
    client: KoraClient
    issued: BootstrapResult
    url: str


@asynccontextmanager
async def deployed(
    database: Database,
    storage: Path,
    capture: Capture,
    builder: DeploymentPreparer,
    *,
    sources: tuple[Source, ...] = ("step_output", "step_input"),
    peer: RoutingPeer | None = None,
) -> AsyncGenerator[Trial]:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    async with database.read_snapshot() as reader:
        identity = await reader.scalar(
            select(namespace.c.id).where(namespace.c.name == "default")
        )
    assert isinstance(identity, str)
    prepare_directory(storage)
    policy = JudgePolicy(targets=POLICY.targets, sources=sources, limits=POLICY.limits)
    judge = peer or RoutingPeer(policy=policy)
    service = LocalService(
        database,
        storage / "unused",
        clock,
        capture.diagnostics,
        judge_installation=JudgeInstallation({identity: policy}, judge),
    )
    async with (
        running_app(service.application(builder)) as url,
        worker(service),
        KoraClient(url, issued.cli_credential) as client,
        httpx.AsyncClient(
            base_url=url,
            headers={"authorization": "Bearer " + issued.cli_credential},
            trust_env=False,
        ) as http,
    ):
        yield Trial(identity, judge, service, http, client, issued, url)


@pytest.mark.asyncio
async def test_process_judge_applies_to_next_assessments_and_respects_both_switches(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    async with deployed(database, storage_dir, api_capture, preparer) as test:
        first, second = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"}, {"country": "FR"}),
        )
        path = PATH.format(run=first)
        next_path = PATH.format(run=second)
        before = await settings(test.http, first)
        enable = change(before.revision)
        initial = await test.http.post(
            path, json={"key": "initial", "operation": CHECK}
        )
        assert initial.json()["entry"]["assessment"]["judge"] == "not_selected"
        assert not before.enabled
        assert before.include_output
        assert not before.include_input

        on = await test.http.post(path, json=enable)
        repeat = await test.http.post(path, json=enable)
        expected = await settings(test.http, second)
        stale = await test.http.post(
            path, json=change(before.revision, key="stale", inputs=True)
        )
        stale_check = await test.http.post(
            next_path,
            json={
                "key": "old-tab",
                "operation": {**CHECK, "judge_revision": before.revision},
            },
        )
        assert not test.peer.inventories
        judged = await test.http.post(
            next_path, json={"key": "check", "operation": CHECK}
        )
        replay = await test.http.post(
            next_path, json={"key": "check", "operation": CHECK}
        )
        suppress = await test.http.post(
            path, json={"key": "skip", "operation": {**CHECK, "judge": False}}
        )
        refused = await test.http.post(
            path, json={"key": "wrong", "operation": {**CHECK, "expected": "hold"}}
        )
        added = await test.http.post(
            path, json=change(expected.revision, key="add", inputs=True)
        )
        pair = await test.http.post(
            next_path,
            json={
                "key": "pair",
                "operation": {
                    **CHECK,
                    "judge_revision": added.json()["judge_settings"]["revision"],
                },
            },
        )
        only = await test.http.post(
            path,
            json=change(
                added.json()["judge_settings"]["revision"],
                key="in",
                inputs=True,
                output=False,
            ),
        )
        given = await test.http.post(
            next_path, json={"key": "input", "operation": CHECK}
        )
        disabled = await test.http.post(
            next_path,
            json=change(
                only.json()["judge_settings"]["revision"],
                key="off",
                output=False,
                question=None,
            ),
        )
        previous = await test.http.post(path, json=enable)
        skipped = await test.http.post(path, json={"key": "after", "operation": CHECK})

    assert on.status_code == 200, on.text
    assert expected.enabled
    assert expected.criterion == QUESTION
    assert on.json() == repeat.json()
    assert on.json()["judge_settings"] == expected.model_dump(mode="json")
    assert stale.status_code == stale_check.status_code == previous.status_code == 409
    assert judged.json() == replay.json()
    assert suppress.json()["entry"]["assessment"]["judge"] == "not_selected"
    assert refused.json()["entry"]["assessment"]["judge"] == "deterministic_failure"
    for response in (judged, pair, given):
        assert response.status_code == 200, response.text
        assessment = response.json()["entry"]["assessment"]
        assert assessment["judge"] == "supports", response.text
        assert assessment["needs_human_review"] is True
        assert assessment["check"] == "pass"
        assert assessment["judge_microusd"] == 1
        assert assessment["judge_revision"]
        assert QUESTION not in response.text
    assert not disabled.json()["judge_settings"]["enabled"]
    assert skipped.json()["entry"]["assessment"]["judge"] == "not_selected"
    assert test.peer.inventories == 3
    assert len(test.peer.calls) == len(test.peer.turns) == 3
    output = ("step_output", {"output": {"lane": "customs"}})
    inputs = ("step_input", {"inputs": {"parcel": {"country": "FR"}}})
    assert [
        [(fact.source, json.loads(fact.excerpt)) for fact in turn.request.facts]
        for turn in test.peer.turns
    ] == [[output], [output, inputs], [inputs]]
    for turn in test.peer.turns:
        assert turn.request.rubric.criterion.question == QUESTION
        assert turn.request.answer is None
        assert not turn.grant.tools
        assert not turn.grant.mcp_servers
        assert turn.grant.read_only
        assert not turn.skills
    async with database.read_snapshot() as reader:
        documents = tuple(await reader.scalars(select(run_review.c.document)))
        preferences = tuple(await reader.scalars(select(judge_preference.c.document)))
    assert all("country" not in row and QUESTION not in row for row in documents if row)
    assert len(preferences) == 1
    assert QUESTION.encode() not in preferences[0]


PROJECTIONS = """from pydantic import BaseModel
from kora import Graph
from kora.graph import PARAMS, Input, Review, Runtime, node, select, Project, Copy

class Order(BaseModel):
    country: str
    tax_id: str
    weight: int

class Address(BaseModel):
    country: str
    tax_id: str

class Route(BaseModel):
    lane: str

@Graph(namespace="default", runtime=Runtime.LOCAL, params=Order,
    review=Review(task="shipping", step="route", field="lane",
        criterion="Which data determined the lane?",
        outcomes=["domestic", "customs", "hold"], refusals=["hold"], baseline="hold"))
def freight():
    home = node.transform("home", inputs=[Input("row", PARAMS)],
        op=Project([Copy("country", "row.country"), Copy("tax_id", "row.tax_id")]),
        output_schema=Address)
    result = node.step("route",
        inputs=[Input("country", select(home.output, "country")),
            Input("weight", select(PARAMS, "weight"))],
        output_schema=Route, sha256="PIN", effect="read_only")
"""


@pytest.mark.asyncio
async def test_graph_question_and_projections_through_cli_mcp_and_http(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    async with (
        deployed(
            database, storage_dir, api_capture, preparer, sources=("step_input",)
        ) as test,
        tools(test.url, test.issued, "operating", "private-canary") as session,
    ):
        [run] = await record(
            test.client,
            storage_dir,
            "freight",
            PROJECTIONS,
            {"route": ROUTE.replace(b'["parcel"]', b"")},
            ({"country": "FR", "weight": 34, "tax_id": "private-canary"},),
        )
        path = PATH.format(run=run)
        target: JsonObject = {"namespace": "default", "run_id": run}
        original = await settings(test.http, run)
        body = change(original.revision, output=False, inputs=True, question=None)
        args = ["eval", "review", run, "--namespace", "default", "--action", "--json"]
        token = test.issued.cli_credential
        assert token
        env = {"KORA_URL": test.url, "KORA_TOKEN": token}
        assess: JsonObject = {"key": "one", "operation": CHECK}

        invalid = await test.http.post(
            path, json=change(original.revision, question=None)
        )
        other = await test.http.post(
            path, json=change(original.revision, output=False, inputs=True)
        )
        accepted = await kora(args, env, stdin=canonical_bytes(body))
        assert accepted.code == 0, accepted
        echoed = await tool(session, "kora_run_review", {**target, "command": body})
        receipt = await test.http.post(path, json=body)
        result = await tool(session, "kora_run_review", {**target, "command": assess})
        replay = await kora(args, env, stdin=canonical_bytes(assess))
        view = await test.http.get(path)

    assert original.criterion_from_graph
    assert original.criterion == "Which data determined the lane?"
    assert original.allow_input
    assert not original.allow_output
    assert not view.json()["configurable_judge"]
    assert invalid.status_code == other.status_code == 422
    assert accepted.code == replay.code == 0
    assert json.loads(accepted.stdout) == echoed == receipt.json()
    assert result == json.loads(replay.stdout)
    assert "private-canary" not in view.text
    assert view.json()["entries"][0]["assessment"]["judge"] == "supports", view.text
    [turn] = test.peer.turns
    [fact] = turn.request.facts
    assert turn.request.rubric.criterion.question == original.criterion
    assert fact.source == "step_input"
    assert json.loads(fact.excerpt) == {"inputs": {"country": "FR", "weight": 34}}
    assert "customs" not in turn.request.model_dump_json()


class WaitingPeer(RoutingPeer):
    async def post(self, payload: dict[str, object], timeout: float = 3) -> bytes:
        if payload["operation"] == "inventory":
            self.started.set()
            assert self.blocked
            await self.blocked.wait()
        return await super().post(payload, timeout)


@pytest.mark.asyncio
async def test_switch_off_before_dispatch_revokes_consent_without_retrying(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    gate = asyncio.Event()
    peer = WaitingPeer(
        blocked=gate,
        policy=JudgePolicy(targets=POLICY.targets, sources=("step_output",)),
    )
    async with deployed(
        database, storage_dir, api_capture, preparer, peer=peer
    ) as test:
        [run] = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"},),
        )
        path = PATH.format(run=run)
        original = await settings(test.http, run)
        await test.http.post(path, json=change(original.revision))
        enabled = await settings(test.http, run)
        body = {"key": "once", "operation": CHECK}

        async with asyncio.TaskGroup() as tasks:
            request = tasks.create_task(test.http.post(path, json=body))
            try:
                async with asyncio.timeout(5):
                    await peer.started.wait()
                off = await test.http.post(
                    path,
                    json=change(
                        enabled.revision, key="stop", output=False, question=None
                    ),
                )
            finally:
                gate.set()
        replay = await test.http.post(path, json=body)

    assert off.status_code == 200
    assert request.result().json() == replay.json()
    assert replay.json()["entry"]["assessment"]["judge"] == "unavailable"
    assert peer.inventories == 1
    assert not peer.calls
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_judge_consent_is_private_and_changes_with_the_installation(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    async with deployed(database, storage_dir, api_capture, preparer) as test:
        [run] = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"},),
        )
        await token(database, test.namespace_id, "other-operator", transcripts=True)
        await token(database, test.namespace_id, "other-reader", transcripts=False)
        other = authorization("other-operator")
        restricted = authorization("other-reader")
        path = PATH.format(run=run)
        original = await settings(test.http, run)
        enable = change(original.revision, inputs=True)
        saved = await test.http.post(path, json=enable)
        current = await settings(test.http, run)
        assert saved.status_code == 200
        assert current.enabled
        assert test.issued.cli_credential

        separate = await test.http.get(path, headers=other)
        denied = await test.http.get(path, headers=restricted)
        use = await test.http.post(
            path, headers=other, json={"key": "read", "operation": CHECK}
        )
        alter = await test.http.post(
            path, headers=other, json=change(current.revision, key="other-change")
        )
        no_access = await test.http.post(
            path, headers=restricted, json=change(current.revision, key="no-access")
        )
        policy = JudgePolicy(
            targets=POLICY.targets, sources=("step_output",), limits=POLICY.limits
        )
        test.service.judge_installation = JudgeInstallation(
            {test.namespace_id: policy}, test.peer
        )
        owner = authorization(test.issued.cli_credential)
        async with client_for(test.service.application(preparer)) as client:
            changed = await client.get(path, headers=owner)
            stale = await client.post(path, headers=owner, json=enable)
            check = await client.post(
                path, headers=owner, json={"key": "changed", "operation": CHECK}
            )

    assert separate.status_code == denied.status_code == 200
    assert not separate.json()["judge_settings"]["enabled"]
    assert separate.json()["judge_settings"]["revision"] != current.revision
    assert QUESTION not in separate.text
    assert "judge_settings" not in denied.json()
    assert "checker" not in denied.json()
    assert use.json()["entry"]["assessment"]["judge"] == "not_selected"
    assert alter.status_code == 409
    assert no_access.status_code == 403
    assert changed.status_code == 200
    assert not changed.json()["judge_settings"]["enabled"]
    assert not changed.json()["judge_settings"]["allow_input"]
    assert QUESTION not in changed.text
    assert stale.status_code == 409
    assert check.json()["entry"]["assessment"]["judge"] == "not_selected"
    assert test.peer.inventories == 0
    assert not test.peer.turns


@pytest.mark.asyncio
async def test_step_data_over_limit_cannot_fall_back_to_output_alone(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    async with deployed(database, storage_dir, api_capture, preparer) as test:
        [run] = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING.replace("country: str", "country: str\n    address: str"),
            {"route": ROUTE},
            ({"country": "FR", "address": "é" * 1024},),
        )
        path = PATH.format(run=run)
        original = await settings(test.http, run)
        saved = await test.http.post(path, json=change(original.revision, inputs=True))

        rejected = await test.http.post(
            path, json={"key": "too-large", "operation": CHECK}
        )
        narrowed = await test.http.post(
            path,
            json=change(saved.json()["judge_settings"]["revision"], key="narrow"),
        )
        accepted = await test.http.post(
            path, json={"key": "output-only", "operation": CHECK}
        )

    assert saved.status_code == narrowed.status_code == 200
    assert rejected.json()["entry"]["assessment"]["judge"] == "insufficient_evidence"
    assert accepted.json()["entry"]["assessment"]["judge"] == "supports"
    assert test.peer.inventories == 1
    [turn] = test.peer.turns
    [fact] = turn.request.facts
    assert fact.source == "step_output"
    assert "address" not in turn.request.model_dump_json()


@pytest.mark.asyncio
async def test_https_judge_needs_installation_approval_and_explicit_selection(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    received: list[JudgeRequest] = []

    async def resolve(host: str, port: int) -> tuple[str, ...]:
        assert (host, port) == ("judge.example", 8443)
        return ("8.8.8.8",)

    async def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        packet = JudgeRequest.model_validate_json(json.dumps(body["request"]))
        received.append(packet)
        assert packet.digest == body["request_digest"]
        assert body["max_output_tokens"] == 512
        [fact] = packet.facts
        reply = JudgeReply(
            request_digest=packet.digest,
            verdict=Verdict(
                label="does_not_support",
                rationale="Needs another look",
                citations=(Citation(ref=fact.ref, quote="customs"),),
            ),
            input_tokens=10,
            output_tokens=3,
            cost_microusd=4,
        )
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=httpx.ByteStream(reply.model_dump_json().encode()),
        )

    async with deployed(database, storage_dir, api_capture, preparer) as test:
        [run] = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"},),
        )
        assert test.issued.cli_credential
        owner = authorization(test.issued.cli_credential)
        path = PATH.format(run=run)
        test.service.judge_installation = None
        original = configured_judge(CONFIG)
        allowed = configured_judge(CONFIG | {"KORA_REVIEW_JUDGE_STEP_DATA": "output"})
        assert original
        assert allowed
        test.service.review_provider = replace(
            original, resolve=resolve, transport=httpx.MockTransport(respond)
        )

        async with client_for(test.service.application(preparer)) as client:
            first = await client.get(path, headers=owner)
            old = first.json()["judge_settings"]
            denied = await client.post(
                path, headers=owner, json=change(old["revision"])
            )
        test.service.review_provider = replace(
            allowed, resolve=resolve, transport=httpx.MockTransport(respond)
        )
        async with client_for(test.service.application(preparer)) as client:
            view = await client.get(path, headers=owner)
            options = view.json()["judge_settings"]
            wider = await client.post(
                path, headers=owner, json=change(options["revision"], inputs=True)
            )
            saved = await client.post(
                path, headers=owner, json=change(options["revision"])
            )
            assert not received
            result = await client.post(
                path, headers=owner, json={"key": "verify", "operation": CHECK}
            )

    assert old["destination"] is None
    assert denied.status_code == wider.status_code == 422
    assert options["destination"] == CONFIG["KORA_REVIEW_JUDGE_MODEL"]
    assert saved.status_code == result.status_code == 200
    assert result.json()["entry"]["assessment"]["judge"] == "does_not_support"
    assert result.json()["entry"]["assessment"]["judge_microusd"] == 4
    assert "Needs another look" not in result.text
    [packet] = received
    assert "country" not in packet.model_dump_json()
    assert packet.facts[0].source == "step_output"
    assert json.loads(packet.facts[0].excerpt) == {"output": {"lane": "customs"}}


@pytest.mark.parametrize("value", ["true", "everything", ""])
def test_unknown_step_data_option_rejects_startup(value: str) -> None:
    environment = CONFIG | {"KORA_REVIEW_JUDGE_STEP_DATA": value}

    with pytest.raises(ValueError, match="incomplete judge configuration"):
        configured_judge(environment)


@pytest.mark.asyncio
async def test_reviewed_example_expires_while_the_step_judge_checks_inventory(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    release = asyncio.Event()
    peer = WaitingPeer(
        blocked=release,
        policy=JudgePolicy(targets=POLICY.targets, sources=("step_output",)),
    )
    async with deployed(
        database, storage_dir, api_capture, preparer, peer=peer
    ) as test:
        example, run = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"}, {"country": "FR"}),
        )
        clock = AuthorityClock(test.service.clock.now())
        test.service.clock = clock
        async with database.transaction() as writer:
            await writer.execute(
                update(runs)
                .where(runs.c.id == example[4:])
                .values(
                    retention_version=1,
                    retention={"transcripts": "1d", "artifact_payloads": "30d"},
                    finished_at=clock.moment,
                )
            )
        original = await test.http.post(PATH.format(run=example), json=DRAFT)
        case = curate(original, "customs")
        body = {
            "key": "referenced",
            "operation": {
                **CHECK,
                "task_id": case.task_id,
                "example": case.model_dump(mode="json"),
            },
        }
        path = PATH.format(run=run)
        before = await settings(test.http, run)
        await test.http.post(path, json=change(before.revision))
        assert test.issued.cli_credential
        owner = authorization(test.issued.cli_credential)

        async with client_for(test.service.application(preparer)) as client:
            async with asyncio.TaskGroup() as group:
                task = group.create_task(client.post(path, headers=owner, json=body))
                try:
                    await asyncio.wait_for(peer.started.wait(), 5)
                    clock.moment += timedelta(days=1)
                finally:
                    release.set()
            review = await client.get(path, headers=owner)

    assert task.result().status_code == 404
    assert review.status_code == 200
    assert review.json()["can_review"]
    assert not peer.calls
    assert not peer.turns


@pytest.mark.asyncio
async def test_step_judgment_is_withheld_after_a_change_during_delivery(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    release = asyncio.Event()
    peer = RoutingPeer(
        blocked=release,
        policy=JudgePolicy(targets=POLICY.targets, sources=("step_output",)),
    )
    async with deployed(
        database, storage_dir, api_capture, preparer, peer=peer
    ) as test:
        [run] = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"},),
        )
        path = PATH.format(run=run)
        before = await settings(test.http, run)
        await test.http.post(path, json=change(before.revision))
        body = {"key": "verify", "operation": CHECK}

        async with asyncio.TaskGroup() as group:
            task = group.create_task(test.http.post(path, json=body))
            try:
                await asyncio.wait_for(peer.started.wait(), 5)
                pending = await test.http.post(path, json=body)
                async with database.transaction() as writer:
                    await writer.execute(
                        update(run_inputs)
                        .where(run_inputs.c.run_id == run[4:])
                        .values(params=canonical_bytes({"country": "DE"}))
                    )
            finally:
                release.set()
        replay = await test.http.post(path, json=body)

    assert pending.json()["entry"]["assessment"]["judge"] == "unavailable"
    assert task.result().json() == pending.json() == replay.json()
    assert len(peer.calls) == 1
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_explicit_judge_opt_out_is_distinct_after_upgrade(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    async with deployed(database, storage_dir, api_capture, preparer) as test:
        [run] = await record(
            test.client,
            storage_dir,
            "parcel_router",
            ROUTING,
            {"route": ROUTE},
            ({"country": "FR"},),
        )
        path = PATH.format(run=run)
        original = await settings(test.http, run)
        await test.http.post(path, json=change(original.revision))
        opt_out = {"key": "off-now", "operation": {**CHECK, "judge": False}}
        previous = {**opt_out, "key": "old-client"}
        old = await test.http.post(path, json=previous)
        actor = old.json()["entry"]["actor_digest"]
        legacy = ReviewCommand.model_validate(previous)
        digest = sha256(actor.encode() + legacy.model_dump_json().encode()).hexdigest()
        async with database.transaction() as writer:
            await writer.execute(
                update(run_review)
                .where(
                    run_review.c.run_id == run[4:],
                    run_review.c.request_key == "old-client",
                )
                .values(request_digest=digest)
            )

        old_implicit = await test.http.post(
            path, json={"key": "old-client", "operation": CHECK}
        )
        old_explicit = await test.http.post(path, json=previous)
        current = await test.http.post(path, json=opt_out)
        mismatch = await test.http.post(
            path, json={"key": "off-now", "operation": CHECK}
        )
        replay = await test.http.post(path, json=opt_out)

    assert old.json() == old_implicit.json() == old_explicit.json()
    assert current.json() == replay.json()
    assert current.json()["entry"]["assessment"]["judge"] == "not_selected"
    assert mismatch.status_code == 409
    assert not test.peer.calls

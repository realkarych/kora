import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update

from kora.api.application import create_application
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.judge_worker import JudgeInstallation
from kora.api.review_checks import CHECKOUT_INPUT
from kora.api.run_result_route import RunResultRoute
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.bootstrap import initialize
from kora.db.connection import Database
from kora.db.tables import graph, namespace, run, run_inputs, run_review
from kora.engine.agent_node_config import JudgePolicy, WorkerProfile, preflight_agent
from kora.engine.judge import Citation, Label, Verdict
from kora.engine.judge_calibration import LABELS
from kora.engine.judge_runtime import (
    Inventory,
    JudgeRuntime,
    JudgeTurn,
    Submission,
    TurnResult,
)
from kora.ir.config import AgentConfig, SubagentConfig
from kora.ir.json import JsonObject, JsonObjectField, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.judge import JudgeDefinition
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.agent_node import AgentJob, AgentNodeSpec
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_directory
from tests.api.personal_dag_support import preparer, storage_dir
from tests.api.personal_mcp import tool, tools
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import RequestIds, api_capture, client_for
from tests.api.test_custom_run_review import ROUTE, ROUTING, curate, record
from tests.api.test_eval_compare import ABSENT, Saved
from tests.api.test_personal_extensions import LocalService
from tests.api.test_personal_extensions import worker as local_worker
from tests.api.test_run_review import ASSESS, DRAFT, HEADERS, PATH, Judge, recorded
from tests.api.test_run_review import application as legacy_application
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.engine.test_agent_node_config import (
    DISCOVERY,
    POLICY,
    REVIEWER,
    SERVER,
    SKILL,
    SPEC,
    review_spec,
)
from tests.engine.test_judge import RUBRIC
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer", "storage_dir"]


def command(
    action: str = "judge", spec: AgentNodeSpec = SPEC, **fields: object
) -> JsonObject:
    definition = JudgeDefinition(
        agent=spec.agent,
        provider=spec.provider,
        limits=spec.limits,
        skills=spec.skills,
        mcp_servers=spec.mcp_servers,
        rubric=RUBRIC,
    )
    body: JsonObject = {
        "action": action,
        "definition": definition.model_dump(mode="json"),
    }
    if action == "judge":
        body["expected"] = "get_upstream_log"
    return {"key": "review", "operation": body | parse_json_object(fields)}


@dataclass
class Peer:
    worker: WorkerProfile = REVIEWER
    calls: list[AgentJob] = field(default_factory=list[AgentJob])
    harnesses: tuple[str, ...] = ("codex", "pi", "claude")
    label: Label = "supports"
    drift: bool = False
    wrong_target: bool = False
    interrupted: bool = False
    blocked: asyncio.Event | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    turns: list[JudgeTurn] = field(default_factory=list[JudgeTurn])
    inventories: int = 0
    policy: JudgePolicy = POLICY
    skill: bytes = b"Check cause"

    def inventory(self) -> Inventory:
        manifest = JsonObjectField(
            {
                "tools": [
                    {
                        "name": "fetch",
                        "inputSchema": {"type": "string" if self.drift else "object"},
                    }
                ]
            }
        )
        return Inventory(
            registered_harnesses=self.harnesses,
            workers=(self.worker,),
            manifests={"ci_logs": manifest},
        )

    async def turn(self, turn: JudgeTurn) -> TurnResult:
        self.turns.append(turn)
        request = turn.request
        assert request.answer
        assert request.answer.quote == "Upload cancelled"
        assert turn.grant.read_only
        if isinstance(turn.config, SubagentConfig):
            assert turn.grant.tools == ("Read",)
            assert not turn.grant.mcp_servers
            assert not turn.observations
            assert not turn.skills
        else:
            assert turn.config.workspace.repo == "local"
            assert turn.config.system_prompt_append == "Use confirmed facts"
            assert turn.skills == (b"Check cause",)
            assert turn.grant.mcp_servers == (SERVER,)
            assert turn.observations[0][0] == "log_checker"
        citation = Citation(ref=request.facts[0].ref, quote=request.answer.quote)
        return TurnResult(
            target=turn.target,
            input_tokens=10,
            output_tokens=6,
            cost_microusd=3 if isinstance(turn.config, SubagentConfig) else 4,
            verdict=Verdict(
                label=self.label, rationale="Private rationale", citations=(citation,)
            ),
        )

    async def post(self, payload: dict[str, object], timeout: float = 3) -> bytes:
        if payload["operation"] == "inventory":
            self.inventories += 1
            assert set(payload) == {"operation", "namespace_id", "target"}
            return self.inventory().model_dump_json().encode()
        task = Submission.model_validate_json(json.dumps(payload))
        self.calls.append(task.job)
        self.started.set()
        if self.blocked:
            await self.blocked.wait()
        if self.interrupted:
            raise TimeoutError
        assert "private-canary" not in str(payload)
        assert "blind_label" not in str(payload)
        target = self.worker.target
        runtime = JudgeRuntime(
            self.inventory,
            {SKILL.name: self.skill},
            {target: self.turn},
            self.policy.model_copy(update={"targets": (target,)}),
            task.namespace_id,
            "peer",
        )
        reply = await runtime.execute(task)
        if self.wrong_target:
            reply = reply.model_copy(
                update={"target": target.model_copy(update={"model": "fallback"})}
            )
        return reply.model_dump_json().encode()


def application(
    saved: Saved,
    capture: Capture,
    clock: AuthorityClock,
    peer: Peer,
    policy: JudgePolicy = POLICY,
) -> ApiExchange:
    return create_application(
        StaticTokenAuthenticator({}, saved.database),
        capture.diagnostics,
        clock,
        RequestIds(),
        run_result=RunResultRoute(saved.database, saved.read),
        judge_installation=JudgeInstallation({saved.namespace: policy}, peer),
    )


@pytest.mark.asyncio
async def test_installation_does_not_advertise_a_judge_without_a_review_rule(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    peer = Peer()
    async with database.transaction() as writer:
        await writer.execute(update(graph).values(name="route_orders"))

    async with client_for(
        application(saved, api_capture, AuthorityClock(), peer)
    ) as client:
        view = await client.get(path, headers=HEADERS)
        preflight = await client.post(
            path, json=command("judge_preflight"), headers=HEADERS
        )

    assert view.status_code == 200
    assert not view.json()["can_review"]
    assert not view.json()["configurable_judge"]
    assert preflight.json()["judge"]["status"] == "unavailable"
    assert not peer.calls
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["pi", "claude", "codex"])
async def test_configured_judge_replays_after_restart(
    database: Database, api_capture: Capture, harness: str
) -> None:
    saved = await recorded(database)
    clock = AuthorityClock()
    executor = AgentNodeSpec.freeze(
        AgentConfig.model_validate(
            {
                "harness": "codex",
                "model": "gpt-executor",
                "prompt": "Diagnose CI",
                "workspace": {"repo": "checkout", "rev": "a" * 40},
                "sandbox": "workspace_write",
                "permission_mode": "accept_edits",
                "tool_policy": {"allow": ["Write"]},
            }
        ),
        provider="openai",
        limits=SPEC.limits,
    )
    worker = WorkerProfile(
        worker_id="executor",
        target=executor.target,
        limits=executor.limits,
        sandbox="workspace_write",
        permission_mode="accept_edits",
        repositories=("checkout",),
        tools=("Write",),
    )
    spec = review_spec(harness=harness, model=harness + "-review").model_copy(
        update={"provider": "anthropic" if harness == "claude" else "openai"}
    )
    peer = Peer(REVIEWER.model_copy(update={"target": spec.target}))
    policy = POLICY.model_copy(update={"targets": (spec.target,)})
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    body = command(spec=spec)

    production = preflight_agent(executor, DISCOVERY, (worker, peer.worker))
    async with client_for(
        application(saved, api_capture, clock, peer, policy)
    ) as client:
        ready = await client.post(
            path, json=command("judge_preflight", spec), headers=HEADERS
        )
        first = await client.post(path, json=body, headers=HEADERS)
    async with client_for(
        application(saved, api_capture, clock, peer, policy)
    ) as client:
        retry = await client.post(path, json=body, headers=HEADERS)
        view = await client.get(path, headers=HEADERS)

    assert production.origin == "production"
    assert production.spec.agent.sandbox == "workspace_write"
    assert production.spec.target != spec.target
    assert ready.json()["judge"]["status"] == "ready", ready.text
    assert first.status_code == 200, first.text
    assert first.content == retry.content
    assert len(peer.calls) == 1
    assert peer.calls[0].spec == spec
    assert peer.calls[0].origin == "judge"
    assert len(peer.turns) == 2
    assert all(turn.target == spec.target for turn in peer.turns)
    assert sum(turn.grant.tokens for turn in peer.turns) == spec.limits.tokens
    row = first.json()["entry"]["judgment"]
    assert row["status"] == "uncalibrated"
    assert row["uncalibrated"]
    assert row["usage"]["origin"] == "judge"
    assert row["usage"]["cost_microusd"] == 7
    assert view.json()["configurable_judge"]
    assert view.json()["entries"] == [first.json()["entry"]]
    assert "Private rationale" not in view.text
    assert "private-canary" not in view.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_peer", "policy", "reason"),
    [
        (Peer, JudgePolicy(), "provider denied"),
        (lambda: Peer(harnesses=("codex",)), POLICY, "harness"),
        (
            lambda: Peer(
                REVIEWER.model_copy(
                    update={"target": SPEC.target.model_copy(update={"model": "other"})}
                )
            ),
            POLICY,
            "model",
        ),
        (lambda: Peer(REVIEWER.model_copy(update={"skills": ()})), POLICY, "skill"),
        (lambda: Peer(drift=True), POLICY, "manifest"),
        (
            lambda: Peer(REVIEWER.model_copy(update={"max_subagents": 0})),
            POLICY,
            "subagent",
        ),
    ],
)
async def test_refused_before_invocation(
    database: Database,
    api_capture: Capture,
    make_peer: Callable[[], Peer],
    policy: JudgePolicy,
    reason: str,
) -> None:
    saved = await recorded(database)
    peer = make_peer()
    app = application(saved, api_capture, AuthorityClock(), peer, policy)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)

    async with client_for(app) as client:
        preview = await client.post(
            path, json=command("judge_preflight"), headers=HEADERS
        )
        run_result = await client.post(path, json=command(), headers=HEADERS)

    assert (
        preview.json()["judge"]["status"]
        == run_result.json()["judge"]["status"]
        == "refused"
    )
    assert reason in preview.json()["judge"]["reason"]
    assert reason in run_result.json()["judge"]["reason"]
    assert not peer.calls


@pytest.mark.asyncio
async def test_red_check_and_missing_authority_block_delivery(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    await token(database, saved.namespace, "viewer")
    clock = AuthorityClock()
    peer = Peer()
    app = application(saved, api_capture, clock, peer)
    case = saved.request.cases[0]
    path = PATH.format(run=case.baseline_run_id)

    async with client_for(app) as client:
        red = await client.post(
            PATH.format(run=case.candidate_run_id), json=command(), headers=HEADERS
        )
        denied = await client.post(
            path, json=command(), headers=authorization("viewer")
        )
        foreign = await client.post(
            PATH.format(run=ABSENT), json=command(), headers=HEADERS
        )
        async with database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == case.candidate_run_id[4:])
                .values(idempotency_key="experiment blind")
            )
        blind = await client.post(
            PATH.format(run=case.candidate_run_id), json=command(), headers=HEADERS
        )
        clock.moment += timedelta(days=1)
        expired = await client.post(path, json=command(), headers=HEADERS)

    assert red.json()["judge"]["status"] == "deterministic_failure"
    assert red.json()["judge"]["check"] == "fail"
    assert all(
        row.json()["judge"]["status"] == "unavailable"
        for row in (denied, foreign, blind, expired)
    )
    assert not peer.calls


@pytest.mark.asyncio
async def test_blind_calibration_requires_prior_labels(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database, 2)
    peer = Peer()
    app = application(saved, api_capture, AuthorityClock(), peer)
    runs = tuple(saved.records)[:3]
    held_out = PATH.format(run=tuple(saved.records)[3])
    for run_id in saved.records:
        saved.records[run_id].output["quote"] = "Upload cancelled"
    samples = [{"run_id": run_id, "key": "review"} for run_id in runs]
    path = PATH.format(run=runs[0])
    receipts: list[httpx.Response] = []

    async with client_for(app) as client:
        for run_id, label in zip(runs, LABELS, strict=True):
            peer.label = label
            receipts.append(
                await client.post(
                    PATH.format(run=run_id),
                    json=command(blind_label=label),
                    headers=HEADERS,
                )
            )
        late = await client.post(
            path,
            json=command(blind_label="supports") | {"key": "late"},
            headers=HEADERS,
        )
        insufficient = await client.post(
            path, json=command("judge_calibrate", samples=samples[:1]), headers=HEADERS
        )
        calibrated = await client.post(
            path, json=command("judge_calibrate", samples=samples), headers=HEADERS
        )
        peer.label = "does_not_support"
        held = await client.post(held_out, json=command(), headers=HEADERS)
        report = await client.post(
            held_out,
            json=command("judge_calibrate", samples=samples, target_key="review"),
            headers=HEADERS,
        )
        reused = await client.post(
            path,
            json=command("judge_calibrate", samples=samples, target_key="review"),
            headers=HEADERS,
        )

        async with database.transaction() as writer:
            await writer.execute(
                update(run_review)
                .where(
                    run_review.c.run_id == runs[1][4:],
                    run_review.c.request_key.startswith("!"),
                )
                .values(request_digest="a" * 64)
            )
        unbound = await client.post(
            path, json=command("judge_calibrate", samples=samples), headers=HEADERS
        )

    assert all(response.status_code == 200 for response in receipts)
    assert late.json()["judge"]["status"] == "refused"
    assert insufficient.json()["judge"]["uncalibrated"]
    assert calibrated.json()["judge"]["status"] == "calibrated", calibrated.text
    assert calibrated.json()["judge"]["agreement"] == "1"
    assert held.json()["entry"]["judgment"]["uncalibrated"]
    assert report.json()["judge"]["assessment"] == "needs_human_review"
    assert reused.json()["judge"]["status"] == "refused"
    assert unbound.json()["judge"]["status"] == "unavailable"
    assert len(peer.calls) == 4


@pytest.mark.asyncio
async def test_judge_http_cli_mcp_parity(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    peer = Peer()
    app = application(saved, api_capture, AuthorityClock(), peer)
    run_id = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=run_id)
    commands = (
        command("judge_preflight"),
        command(blind_label="supports"),
        command("judge_calibrate", samples=[{"run_id": run_id, "key": "review"}]),
    )
    results: list[tuple[object, object, object]] = []

    async with (
        running_app(app) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        env = {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL}
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            for body in commands:
                posted = await client.post(path, json=body, headers=HEADERS)
                cli = await kora(
                    [
                        "eval",
                        "review",
                        run_id,
                        "--namespace",
                        "default",
                        "--action",
                        "--json",
                    ],
                    env,
                    stdin=canonical_bytes(body),
                )
                mcp = await session.request(
                    "tools/call",
                    {
                        "name": "kora_run_review",
                        "arguments": {
                            "namespace": "default",
                            "run_id": run_id,
                            "command": body,
                        },
                    },
                )
                results.append(
                    (
                        posted.json(),
                        json.loads(cli.stdout),
                        child(mcp, "result", "structuredContent"),
                    )
                )
        finally:
            code, stderr = await session.close()

    assert code == 0, stderr
    assert all(rest == cli == mcp for rest, cli, mcp in results)
    assert len(peer.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_peer", "status"),
    [
        (lambda: Peer(interrupted=True), "unavailable"),
        (lambda: Peer(wrong_target=True), "error"),
        (lambda: Peer(skill=b"drift"), "error"),
    ],
)
async def test_uncertain_delivery_is_reserved(
    database: Database,
    api_capture: Capture,
    make_peer: Callable[[], Peer],
    status: str,
) -> None:
    saved = await recorded(database)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    peer = make_peer()
    app = application(saved, api_capture, AuthorityClock(), peer)

    async with client_for(app) as client:
        first = await client.post(path, json=command(), headers=HEADERS)
        retry = await client.post(path, json=command(), headers=HEADERS)

    assert first.json()["entry"]["judgment"]["status"] == status, first.text
    assert first.content == retry.content
    assert len(peer.calls) == 1
    if peer.skill == b"drift":
        assert not peer.turns


@pytest.mark.asyncio
async def test_concurrent_retry_and_changed_input_do_not_rebill(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    run_id = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=run_id)
    release = asyncio.Event()
    peer = Peer(blocked=release)
    app = application(saved, api_capture, AuthorityClock(), peer)

    async with client_for(app) as client:
        task = asyncio.create_task(client.post(path, json=command(), headers=HEADERS))
        await asyncio.wait_for(peer.started.wait(), 3)
        retry = await client.post(path, json=command(), headers=HEADERS)
        saved.records[run_id].output["quote"] = "fabricated"
        release.set()
        blocked = await task
        saved.records[run_id].output["quote"] = "Upload cancelled"
        after = await client.post(path, json=command(), headers=HEADERS)

    assert blocked.json()["judge"]["status"] == "unavailable"
    assert retry.json()["entry"]["judgment"]["status"] == "unavailable"
    assert after.content == retry.content
    assert len(peer.calls) == 1
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_new_profile_and_rubric_have_separate_reservations(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    peer = Peer()
    app = application(saved, api_capture, AuthorityClock(), peer)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    changes = command()
    child(changes, "operation", "definition", "rubric")["version"] = "v2"
    commands = (
        command(),
        command(spec=review_spec(prompt="Explain the failure")),
        changes,
    )

    async with client_for(app) as client:
        results = [
            await client.post(path, json=body, headers=HEADERS) for body in commands
        ]
        again = [
            await client.post(path, json=body, headers=HEADERS) for body in commands
        ]

    assert [row.content for row in results] == [row.content for row in again]
    assert len(peer.calls) == 3
    assert len({row.json()["entry"]["judgment"]["delivery_id"] for row in results}) == 3


@pytest.mark.asyncio
async def test_judge_cancellation_keeps_reservation_and_releases_slot(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    run_id = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=run_id)
    release = asyncio.Event()
    peer = Peer(blocked=release)
    app = application(saved, api_capture, AuthorityClock(), peer)

    async with client_for(app) as client:
        pending = asyncio.create_task(
            client.post(path, json=command(), headers=HEADERS)
        )
        await asyncio.wait_for(peer.started.wait(), 3)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        release.set()
        retry = await client.post(path, json=command(), headers=HEADERS)
        other = await client.post(
            path, json=command() | {"key": "new"}, headers=HEADERS
        )

    assert retry.json()["entry"]["judgment"]["status"] == "unavailable"
    assert other.json()["entry"]["judgment"]["status"] == "uncalibrated"
    assert len(peer.calls) == 2
    assert database.units_in_flight() == 0


class RoutingPeer(Peer):
    async def turn(self, turn: JudgeTurn) -> TurnResult:
        self.turns.append(turn)
        assert turn.request.answer is None
        return TurnResult(
            target=turn.target,
            input_tokens=10,
            output_tokens=6,
            cost_microusd=1,
            verdict=Verdict(
                label=self.label,
                rationale="Reviewed the selected facts",
                citations=tuple(
                    Citation(ref=fact.ref, quote=fact.excerpt)
                    for fact in turn.request.facts
                ),
            ),
        )


def shipping(action: str = "judge", **fields: object) -> JsonObject:
    body = command(
        action,
        AgentNodeSpec.freeze(
            AgentConfig.model_validate(
                {
                    "harness": SPEC.target.harness,
                    "model": SPEC.target.model,
                    "workspace": {"repo": "local"},
                    "prompt": "Review the shipping decision.",
                }
            ),
            provider=SPEC.provider,
            limits=SPEC.limits,
        ),
    )
    child(body, "operation").update(parse_json_object(fields))
    rubric = child(body, "operation", "definition", "rubric")
    rubric.update(
        {
            "owner": "logistics",
            "version": "shipping.v1",
            "criterion": {
                "id": "routing",
                "required_sources": ["check", "event"],
                "question": "Was the recorded routing check successful?",
                "impact": "human_review",
            },
        }
    )
    return body


@pytest.mark.asyncio
async def test_custom_rule_limits_configurable_judge_evidence(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    async with database.read_snapshot() as reader:
        namespace_id = await reader.scalar(
            select(namespace.c.id).where(namespace.c.name == "default")
        )
    assert isinstance(namespace_id, str)
    prepare_directory(storage_dir)
    policy = POLICY.model_copy(update={"sources": ("check", "event", "log")})
    peer = RoutingPeer(policy=policy)
    service = LocalService(
        database,
        storage_dir / "unused",
        clock,
        api_capture.diagnostics,
        judge_installation=JudgeInstallation({namespace_id: policy}, peer),
    )
    async with (
        running_app(service.application(preparer)) as url,
        local_worker(service),
        tools(url, issued, "operating", "private-canary") as session,
        KoraClient(url, issued.cli_credential) as client,
        httpx.AsyncClient(
            base_url=url,
            headers={"authorization": "Bearer " + issued.cli_credential},
            trust_env=False,
        ) as http,
    ):
        invalid, identity = await record(
            client,
            storage_dir,
            "parcel_router",
            ROUTING.replace("lane: str", "lane: str\n    note: str"),
            {
                "route": ROUTE.replace(
                    b'{"lane": "customs" if country == "FR" else "hold"}',
                    b'{"note": "private-canary", '
                    b'"lane": "other" if country == "FR" else "customs"}',
                )
            },
            ({"country": "FR"}, {"country": "BE"}),
        )
        path = PATH.format(run=identity)
        case = curate(await http.post(path, json=DRAFT), "customs")
        assert case.review
        body = shipping(expected="customs", blind_label="supports")
        args = [
            "eval",
            "review",
            identity,
            "--namespace",
            "default",
            "--action",
            "--json",
        ]

        unknown = await http.post(
            PATH.format(run=invalid), json=shipping("judge_preflight")
        )
        preview = await http.post(path, json=command("judge_preflight"))
        result = await http.post(path, json=command(expected="customs"))
        ready = await http.post(path, json=shipping("judge_preflight"))
        failed = await http.post(path, json=shipping(expected="hold"))
        cli = await kora(
            args,
            {"KORA_URL": url, "KORA_TOKEN": issued.cli_credential},
            stdin=canonical_bytes(body),
        )
        mcp = await tool(
            session,
            "kora_run_review",
            {"namespace": "default", "run_id": identity, "command": body},
        )
        replay = await http.post(path, json=body)

    assert unknown.json()["judge"]["status"] == "insufficient_evidence", unknown.text
    assert "other" not in unknown.text
    assert "private-canary" not in unknown.text
    assert result.json()["judge"]["check"] == "pass", result.text
    assert result.json()["judge"]["status"] == "insufficient_evidence"
    assert preview.json()["judge"]["status"] == "insufficient_evidence", preview.text
    assert ready.json()["judge"]["status"] == "ready", ready.text
    assert failed.json()["judge"]["status"] == "deterministic_failure"
    assert cli.code == 0, cli
    assert replay.json() == json.loads(cli.stdout) == mcp
    assert replay.json()["entry"]["judgment"]["status"] == "uncalibrated"
    assert peer.inventories == 2
    assert len(peer.calls) == 1
    assert peer.turns
    for turn in peer.turns:
        assert [(fact.source, fact.excerpt) for fact in turn.request.facts] == [
            ("event", "attempt.succeeded"),
            ("check", case.review.digest + " passed"),
        ]
        assert "customs" not in turn.request.model_dump_json()


@pytest.mark.asyncio
async def test_non_allowlisted_literal_never_reaches_either_judge(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    saved.records[identity].output["quote"] = "private-canary"
    path = PATH.format(run=identity)
    peer = Peer()
    provider = Judge()
    clock = AuthorityClock()

    async with client_for(application(saved, api_capture, clock, peer)) as client:
        result = await client.post(path, json=command(), headers=HEADERS)
    async with client_for(
        legacy_application(saved, api_capture, clock, provider)
    ) as client:
        assessment = await client.post(path, json=ASSESS, headers=HEADERS)

    assert result.json()["judge"]["check"] == "pass"
    assert result.json()["judge"]["status"] == "insufficient_evidence"
    legacy = assessment.json()["entry"]["assessment"]
    assert legacy["check"] == "pass"
    assert legacy["judge"] == "insufficient_evidence"
    assert not provider.calls
    assert not peer.calls
    assert "private-canary" not in assessment.text + result.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "quote", "sources", "ready"),
    [
        ("other", "Upload cancelled", ("log",), False),
        ("get_upstream_log", "fabricated", ("check",), False),
        ("get_upstream_log", "fabricated", ("event",), False),
        ("get_upstream_log", "private-canary", ("log", "event"), False),
        ("get_upstream_log", "private-canary", ("check", "event"), True),
        ("inspect_test", "Upload cancelled", ("check", "log", "event"), True),
        ("inspect_test", "Upload cancelled", ("rework",), False),
    ],
)
async def test_ci_preflight_requires_a_possible_pass_and_all_requested_sources(
    database: Database,
    api_capture: Capture,
    action: str,
    quote: str,
    sources: tuple[str, ...],
    ready: bool,
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    saved.records[identity].output.update({"next_action": action, "quote": quote})
    peer = Peer()
    policy = POLICY.model_copy(update={"sources": sources})
    app = application(saved, api_capture, AuthorityClock(), peer, policy)
    body = command("judge_preflight")
    criterion = child(body, "operation", "definition", "rubric", "criterion")
    criterion["required_sources"] = list(sources)
    criterion["impact"] = "advisory"

    async with client_for(app) as client:
        response = await client.post(
            PATH.format(run=identity), json=body, headers=HEADERS
        )

    assert response.json()["judge"]["status"] == (
        "ready" if ready else "insufficient_evidence"
    ), response.text
    assert "private-canary" not in response.text
    assert peer.inventories == int(ready)
    assert not peer.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "seconds", "ready"),
    [
        ("sleep", 4, False),
        ("wait_for_update", 3, False),
        ("wait_for_update", 4, True),
        ("other", 4, False),
    ],
)
async def test_checkout_preflight_requires_a_checked_edit(
    database: Database, api_capture: Capture, action: str, seconds: int, ready: bool
) -> None:
    saved = await recorded(database)
    async with database.transaction() as writer:
        await writer.execute(update(graph).values(name="flaky_test"))
        await writer.execute(
            update(run_inputs).values(params=canonical_bytes(CHECKOUT_INPUT))
        )
    identity = saved.request.cases[0].baseline_run_id
    output = saved.records[identity].output
    output.clear()
    output.update(
        {"file": "tests/test_checkout.py", "action": action, "seconds": seconds}
    )
    peer = Peer()
    policy = POLICY.model_copy(update={"sources": ("diff",)})
    app = application(saved, api_capture, AuthorityClock(), peer, policy)
    body = command("judge_preflight")
    criterion = child(body, "operation", "definition", "rubric", "criterion")
    criterion["required_sources"] = ["diff"]

    async with client_for(app) as client:
        response = await client.post(
            PATH.format(run=identity), json=body, headers=HEADERS
        )

    assert response.json()["judge"]["status"] == (
        "ready" if ready else "insufficient_evidence"
    ), response.text
    assert "tests/test_checkout.py" not in response.text
    assert peer.inventories == int(ready)
    assert not peer.calls

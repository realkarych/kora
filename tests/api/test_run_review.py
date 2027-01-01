import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import case as sql_case
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.application import create_application
from kora.api.console_routes import REDEMPTION, ConsoleRoutes
from kora.api.exchange import ApiExchange
from kora.api.review_checks import CHECKOUT_INPUT
from kora.api.review_judge import JudgeReply, Provider, configured_judge
from kora.api.run_event_route import RunEventRoute
from kora.api.run_result_route import ResultTooLarge, RunResultRoute
from kora.conformance.capture import Capture
from kora.db.connection import (
    Database,
    DatabaseSnapshotFailure,
    DatabaseSnapshotRejected,
)
from kora.db.run_reviews import reserve
from kora.db.tables import (
    api_token,
    attempt,
    event,
    graph,
    graph_default,
    node_instance,
    run,
    run_inputs,
    run_review,
)
from kora.engine.approval_cost_totals import ApprovalCostOverflow
from kora.engine.judge import Citation, JudgeProfile, JudgeRequest, Verdict
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.console import LOGIN_LINK_PATH
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RunResult
from kora.models.run_review import (
    Matrix,
    Pair,
    Recording,
    ReviewCommand,
    ReviewReceipt,
    RunReview,
)
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import AuthenticationContext, Principal
from kora.protocols.errors import KoraProtocolError
from kora.protocols.eval_cases import ReviewedCase
from tests.api.run_read_support import (
    SOURCE_ROOT,
    VIEWER_CREDENTIAL,
    authorization,
    token,
)
from tests.api.support import RequestIds, api_capture, client_for
from tests.api.test_console_sessions import HTTP_ORIGIN, SAME_ORIGIN, personal_routes
from tests.api.test_eval_compare import Saved, saved_runs
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.seed import START, Seeder
from tests.engine.graph_output_cases import child
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.support.parity import uncovered_operations

__all__ = ["api_capture", "personal_routes"]

HEADERS = authorization()
PATH = "/api/v1/namespaces/default/runs/{run}/review"
ASSESS: JsonObject = {
    "key": "first",
    "operation": {
        "action": "assess",
        "task_id": "T1",
        "expected": "get_upstream_log",
        "judge": True,
    },
}
DRAFT: JsonObject = {
    "key": "draft",
    "operation": {
        "action": "draft",
        "task_id": "T1",
        "case_id": "pack",
        "revision": "a" * 40,
        "source": "success",
    },
}


@dataclass
class Judge:
    profile: JudgeProfile = JudgeProfile(
        model="test", harness="recorded", settings_digest="1" * 64
    )
    calls: list[JudgeRequest] = field(default_factory=list[JudgeRequest])
    invalid: bool = False
    started: asyncio.Event = field(default_factory=asyncio.Event)
    blocked: asyncio.Event | None = None

    async def evaluate(self, request: JudgeRequest) -> JudgeReply:
        self.calls.append(request)
        self.started.set()
        if self.blocked:
            await self.blocked.wait()
        return JudgeReply(
            request_digest=request.digest,
            verdict=Verdict(
                label="does_not_support",
                rationale="Consequence only",
                citations=(
                    Citation(
                        ref=request.facts[0].ref,
                        quote="fabricated" if self.invalid else "Upload cancelled",
                    ),
                ),
            ),
            input_tokens=10,
            output_tokens=8,
            cost_microusd=None,
        )


async def recorded(
    database: Database,
    count: int = 1,
    *,
    attempts_per_step: tuple[int, ...] = (1,),
    events: int | None = None,
) -> Saved:
    saved = await saved_runs(
        database,
        count,
        params=canonical_bytes(
            {
                "job": "package",
                "log": (
                    "Upload cancelled. Upstream build failed before packaging. "
                    "private-canary"
                ),
            }
        ),
    )
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await writer.execute(update(graph).values(name="ci_decision"))
        await writer.execute(
            update(run).values(
                retention_version=1,
                retention={"transcripts": "1d", "artifact_payloads": "30d"},
                finished_at=START,
            )
        )
        for index, (identity, result) in enumerate(saved.records.items()):
            journal: list[tuple[str, str | None, str | None]] = [
                ("run.created", None, None),
                ("run.started", None, None),
            ]
            paths = [f"step_{i}" for i in range(len(attempts_per_step) - 1)]
            paths.append("triage")
            nodes = await seed.nodes(identity[4:], paths, "succeeded", True)
            attempts: list[str] = []
            for node, total in zip(nodes, attempts_per_step, strict=True):
                for number in range(1, total + 1):
                    status = "succeeded" if number == total else "failed"
                    attempt_id = await seed.attempt(node, status, number)
                    attempts.append(attempt_id)
                    journal.extend(
                        [
                            ("node.queued", node, attempt_id),
                            ("attempt.claimed", node, attempt_id),
                            (f"attempt.{status}", node, attempt_id),
                        ]
                    )
                journal.append(("node.succeeded", node, None))
            if events is not None:
                assert events > len(journal)
                journal.extend([("note", None, None)] * (events - len(journal) - 1))
            journal.append(("run.succeeded", None, None))
            await writer.execute(
                insert(event),
                [
                    {
                        "id": seed.new_id(),
                        "namespace_id": saved.namespace,
                        "run_id": identity[4:],
                        "node_instance_id": node_id,
                        "attempt_id": attempt_id,
                        "kind": kind,
                        "at": START,
                        "actor": {"kind": "system", "component": "scheduler"},
                        "payload": {},
                        **seed.stamps(),
                    }
                    for kind, node_id, attempt_id in journal
                ],
            )
            saved.records[identity] = result.model_copy(
                update={
                    "attempt_id": "att_" + attempts[-1],
                    "output": OpaqueObject(
                        {
                            "next_action": "get_upstream_log",
                            "quote": "Upload cancelled" if not index else "fabricated",
                        }
                    ),
                }
            )
    return saved


@pytest.mark.asyncio
async def test_review_reports_inconsistent_history_without_rewriting_events(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    disputed = ("node.queued", "attempt.claimed")
    async with database.transaction() as writer:
        await writer.execute(
            update(event)
            .where(event.c.run_id == identity[4:], event.c.kind.in_(disputed))
            .values(
                kind=sql_case(
                    (event.c.kind == disputed[0], disputed[1]), else_=disputed[0]
                )
            )
        )

    async with client_for(saved.app(api_capture)) as client:
        view = await client.get(PATH.format(run=identity), headers=HEADERS)

    assert view.status_code == 422, view.text
    [finding] = view.json()["error"]["details"]["errors"]
    assert finding["path"] == ["run_id"]
    assert "saved events are out of order" in finding["message"]
    assert identity not in view.text
    assert "private-canary" not in view.text
    async with database.read_snapshot() as reader:
        recorded_kinds = await reader.scalars(
            select(event.c.kind)
            .where(event.c.run_id == identity[4:], event.c.kind.in_(disputed))
            .order_by(event.c.id)
        )
    assert tuple(recorded_kinds) == tuple(reversed(disputed))


def application(
    saved: Saved,
    capture: Capture,
    clock: AuthorityClock,
    provider: Provider | None = None,
) -> ApiExchange:
    return create_application(
        StaticTokenAuthenticator({}, saved.database),
        capture.diagnostics,
        clock,
        RequestIds(),
        run_result=RunResultRoute(saved.database, saved.read),
        review_provider=provider,
    )


@pytest.mark.asyncio
async def test_dual_assessment_replay_access_and_expiry(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    clock = AuthorityClock()
    judge = Judge()
    app = application(saved, api_capture, clock, judge)
    case = saved.request.cases[0]
    path = PATH.format(run=case.baseline_run_id)
    await token(database, saved.namespace, "viewer")

    async with client_for(app) as client:
        denied = await client.post(path, json=ASSESS, headers=authorization("viewer"))
        created = await client.post(path, json=ASSESS, headers=HEADERS)
        replay = await client.post(path, json=ASSESS, headers=HEADERS)
        changed = await client.post(
            path, json=DRAFT | {"key": "first"}, headers=HEADERS
        )
        failed = await client.post(
            PATH.format(run=case.candidate_run_id), json=ASSESS, headers=HEADERS
        )
        visible = await client.get(path, headers=HEADERS)
        limited = await client.get(path, headers=authorization("viewer"))
        clock.moment += timedelta(days=1)
        expired = await client.get(path, headers=HEADERS)
        blocked = await client.post(path, json=ASSESS, headers=HEADERS)

    assert denied.status_code == 403
    assert created.status_code == 200, created.text
    assert created.content == replay.content
    assert changed.status_code == 409
    assert len(judge.calls) == 1
    assert "private-canary" not in judge.calls[0].model_dump_json()
    assert "private-canary" not in visible.text
    assert failed.json()["entry"]["assessment"]["judge"] == "deterministic_failure"
    view = RunReview.model_validate_json(visible.content)
    assert view.entries[0].assessment
    assert view.entries[0].assessment.check == "pass"
    assert view.entries[0].assessment.judge == "does_not_support"
    assert view.entries[0].assessment.needs_human_review
    assert view.causes[0].reason == "weak_quote"
    assert view.steps[0].attempts == 1
    assert limited.json()["entries"] == limited.json()["causes"] == []
    assert expired.json()["entries"] == expired.json()["causes"] == []
    assert blocked.status_code == 404


@pytest.mark.asyncio
async def test_review_openapi_cli_and_mcp(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    app = application(saved, api_capture, AuthorityClock())
    framework = app.application
    assert isinstance(framework, FastAPI)
    document = parse_json_object(framework.openapi())
    paths = child(document, "paths")
    route = child(paths, "/api/v1/namespaces/{ns}/runs/{run}/review")
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    args: JsonObject = {"namespace": "default", "run_id": identity}

    mutation: JsonObject = {**args, "command": ASSESS}
    async with (
        running_app(app) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        env = {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL}
        command = ["eval", "review", identity, "--namespace", "default", "--json"]
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        try:
            listed = await session.request("tools/list", {})
            posted = await client.post(path, json=ASSESS, headers=HEADERS)
            read = await client.get(path, headers=HEADERS)
            cli = await kora([*command, "--action"], env, stdin=canonical_bytes(ASSESS))
            listing = await kora(command, env)
            mcp = await session.request(
                "tools/call",
                {"name": "kora_run_review", "arguments": mutation},
            )
            history = await session.request(
                "tools/call", {"name": "kora_run_review", "arguments": args}
            )
            async with database.transaction() as writer:
                await writer.execute(
                    update(api_token)
                    .where(api_token.c.id == saved.owner)
                    .values(
                        namespaces=[
                            {"namespace_id": saved.namespace, "transcripts": False}
                        ]
                    )
                )
            denied = await client.post(path, json=ASSESS, headers=HEADERS)
            refused = await kora(
                [*command, "--action"], env, stdin=canonical_bytes(ASSESS)
            )
            error = await session.request(
                "tools/call", {"name": "kora_run_review", "arguments": mutation}
            )
        finally:
            code, stderr = await session.close()

    assert uncovered_operations(paths, SOURCE_ROOT) == []
    assert (
        child(route, "get")["security"]
        == child(route, "post")["security"]
        == [{"BearerAuth": []}]
    )
    assert child(
        document, "components", "schemas", "ReviewCommand", "properties", "operation"
    )["discriminator"]
    tools = child(listed, "result")["tools"]
    assert isinstance(tools, list)
    review = next(
        tool
        for tool in tools
        if isinstance(tool, dict) and tool["name"] == "kora_run_review"
    )
    for schemas in (
        child(document, "components", "schemas"),
        child(review, "inputSchema", "$defs"),
    ):
        recorded_limit = child(schemas, "MatrixLimits", "properties", "max_attempts")
        matrix = child(schemas, "MatrixRequest")
        assert child(matrix, "if", "properties", "mode")["const"] == "live"
        live_limit = child(
            matrix, "then", "properties", "limits", "properties", "max_attempts"
        )
        assert recorded_limit["default"] == recorded_limit["maximum"] == 64
        assert live_limit["default"] == live_limit["maximum"] == 4
    assert posted.status_code == read.status_code == 200, posted.text + read.text
    assert code == cli.code == listing.code == 0, stderr
    assert (
        posted.json()
        == json.loads(cli.stdout)
        == child(mcp, "result", "structuredContent")
    )
    assert (
        read.json()
        == json.loads(listing.stdout)
        == child(history, "result", "structuredContent")
    )
    assert posted.json()["entry"]["assessment"]["judge"] == "unavailable"
    assert denied.status_code == 403
    assert refused.code == 1
    assert child(error, "result")["isError"] is True
    assert (
        denied.json()["error"]["code"]
        == json.loads(refused.stdout)["error"]["code"]
        == child(error, "result", "structuredContent", "error")["code"]
        == "API005"
    )


@pytest.mark.asyncio
async def test_isolated_recorded_matrix_requires_pins_and_keeps_regressions(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    async with database.transaction() as writer:
        await writer.execute(update(node_instance).values(kind="agent"))
        await writer.execute(update(attempt).values(started_at=START, lease_epoch=1))
    app = application(saved, api_capture, AuthorityClock())
    case = saved.request.cases[0]
    path = PATH.format(run=case.baseline_run_id)
    async with client_for(app) as client:
        draft = await client.post(path, json=DRAFT, headers=HEADERS)
        row = ReviewReceipt.model_validate_json(draft.content).draft
        assert row is not None
        assert not row.reproducible
        example = ReviewedCase.model_validate(
            row.model_dump()
            | {
                "partition": "training",
                "expected": "get_upstream_log",
                "label_revision": 1,
                "sanitization": "reviewed_clean",
                "reviewer_id": "curator",
                "reproducible": True,
            }
        )
        pair = Pair(example=example, candidate_run_id=case.candidate_run_id)
        preview = ReviewCommand(
            key="plan", operation=Matrix(action="preview", cases=(pair,))
        )

        response = await client.post(
            path, json=preview.model_dump(mode="json"), headers=HEADERS
        )
        plan = ReviewReceipt.model_validate_json(response.content).entry
        assert plan
        assert plan.comparison
        command = ReviewCommand(
            key="compare",
            operation=Matrix(
                action="benchmark",
                cases=(pair,),
                plan_digest=plan.comparison.plan_digest,
                accept_unknown_or_over=True,
            ),
        )
        refused_budget = await client.post(
            path,
            json=ReviewCommand(
                key="budget",
                operation=Matrix(
                    action="benchmark",
                    cases=(pair,),
                    plan_digest=plan.comparison.plan_digest,
                ),
            ).model_dump(mode="json"),
            headers=HEADERS,
        )
        compared = await client.post(
            path, json=command.model_dump(mode="json"), headers=HEADERS
        )
        async with database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == case.candidate_run_id[4:])
                .values(trigger={"kind": "evaluation"})
            )
        refused = await client.post(
            path, json=preview.model_dump(mode="json"), headers=HEADERS
        )
        async with database.read_snapshot() as reader:
            runs = (await reader.scalars(select(run.c.id))).all()
            rows = (await reader.scalars(select(run_review.c.document))).all()

    assert compared.status_code == 200, compared.text
    comparison = compared.json()["entry"]["comparison"]
    assert comparison["state"] == "finished"
    assert comparison["usd_estimate"] is None
    assert comparison["budget"] == "unknown"
    assert refused_budget.status_code == 409
    assert comparison["cases"][0]["change"] == "regressed"
    assert comparison["cases"][0]["code"] == "pass"
    assert comparison["live_calls"] == 0
    assert comparison["release"] == "manual"
    assert refused.status_code == 422
    assert len(runs) == 2
    assert len(rows) == 1
    assert "reviewed_clean" not in str(rows)


@pytest.mark.asyncio
async def test_revoked_in_flight_judgment_is_withheld_and_replay_cannot_charge(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    release = asyncio.Event()
    judge = Judge(blocked=release)
    app = application(saved, api_capture, AuthorityClock(), judge)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)

    async with client_for(app) as client:
        task = asyncio.create_task(client.post(path, json=ASSESS, headers=HEADERS))
        await asyncio.wait_for(judge.started.wait(), 3)
        replay = await client.post(path, json=ASSESS, headers=HEADERS)
        concurrent = await client.post(
            path, json=ASSESS | {"key": "another"}, headers=HEADERS
        )
        async with database.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == saved.owner)
                .values(
                    namespaces=[{"namespace_id": saved.namespace, "transcripts": False}]
                )
            )
        release.set()
        result = await task
        read = await client.get(path, headers=HEADERS)

    assert result.status_code == 403
    assert concurrent.json()["entry"]["assessment"]["judge"] == "unavailable"
    assert replay.json()["entry"]["assessment"]["judge"] == "unavailable"
    assert len(judge.calls) == 1
    assert read.json()["entries"] == []


@pytest.mark.asyncio
async def test_invalid_judge_citation_cannot_supply_a_cause(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    app = application(saved, api_capture, AuthorityClock(), Judge(invalid=True))
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)

    async with client_for(app) as client:
        response = await client.post(path, json=ASSESS, headers=HEADERS)
        history = await client.get(path, headers=HEADERS)

    assert response.status_code == 200
    assert response.json()["entry"]["assessment"]["judge"] == "error"
    assert history.json()["causes"] == []
    assert "fabricated" not in history.text


@pytest.mark.asyncio
async def test_cause_decision_and_follow_up_require_fresh_pinned_tasks(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    app = application(saved, api_capture, AuthorityClock(), Judge())
    case = saved.request.cases[0]
    path = PATH.format(run=case.baseline_run_id)
    async with client_for(app) as client:
        await client.post(path, json=ASSESS, headers=HEADERS)
        before = await client.get(path, headers=HEADERS)
        cause = before.json()["causes"][0]["cause_id"]
        decision = {
            "key": "confirm",
            "operation": {
                "action": "confirm",
                "cause_id": cause,
                "reason": "weak_evidence",
            },
        }

        confirmed = await client.post(path, json=decision, headers=HEADERS)
        async with database.transaction() as writer:
            graph_id = await writer.scalar(select(graph.c.id))
            await writer.execute(
                insert(graph_default).values(
                    graph_id=graph_id, number=2, created_at=START, updated_at=START
                )
            )
            await reserve(
                writer,
                case.candidate_run_id[4:],
                "pending",
                "a" * 64,
                START,
                START + timedelta(days=1),
                None,
            )
        pinned = await client.get(path, headers=HEADERS)
        await client.post(
            PATH.format(run=case.candidate_run_id),
            json={
                "key": "fresh",
                "operation": {
                    "action": "assess",
                    "task_id": "T2",
                    "expected": "get_upstream_log",
                },
            },
            headers=HEADERS,
        )
        after = await client.get(path, headers=HEADERS)

    assert confirmed.status_code == 200, confirmed.text
    assert before.json()["causes"][0]["status"] == "hypothesis"
    assert before.json()["causes"][0]["follow_up"] is None
    assert pinned.json()["causes"][0]["status"] == "confirmed"
    assert pinned.json()["causes"][0]["follow_up"]["status"] == "no_observations"
    assert after.json()["causes"][0]["follow_up"]["status"] == "recurred"


@pytest.mark.asyncio
async def test_stop_wins_over_a_late_recording_and_survives_reopen(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    case = saved.request.cases[0]
    path = PATH.format(run=case.baseline_run_id)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def read(namespace: str, identity: str) -> RunResult | None:
        entered.set()
        await release.wait()
        return await saved.read(namespace, identity)

    async with client_for(saved.app(api_capture, reader=read)) as client:
        draft = await client.post(path, json=DRAFT, headers=HEADERS)
        example = draft.json()["draft"] | {
            "partition": "training",
            "expected": "get_upstream_log",
            "label_revision": 1,
            "sanitization": "reviewed_clean",
            "reviewer_id": "curator",
            "reproducible": True,
        }
        cases = [{"example": example, "candidate_run_id": case.candidate_run_id}]
        preview = await client.post(
            path,
            json={"key": "plan", "operation": {"action": "preview", "cases": cases}},
            headers=HEADERS,
        )
        digest = preview.json()["entry"]["comparison"]["plan_digest"]
        body = {
            "key": "compare",
            "operation": {
                "action": "benchmark",
                "cases": cases,
                "plan_digest": digest,
                "accept_unknown_or_over": True,
            },
        }

        task = asyncio.create_task(client.post(path, json=body, headers=HEADERS))
        await asyncio.wait_for(entered.wait(), 3)
        stopped = await client.post(
            path,
            json={
                "key": "stop",
                "operation": {"action": "stop", "benchmark_key": "compare"},
            },
            headers=HEADERS,
        )
        release.set()
        late = await task
    async with client_for(saved.app(api_capture)) as reopened:
        replay = await reopened.post(path, json=body, headers=HEADERS)

    assert stopped.status_code == 200, stopped.text
    assert late.status_code == 409
    assert replay.json()["entry"]["comparison"]["state"] == "cancelled"
    assert replay.json()["entry"]["comparison"]["recommendation"] is None


def test_judge_requires_an_explicit_server_profile() -> None:
    config = {
        "KORA_REVIEW_JUDGE_URL": "https://judge.example/review",
        "KORA_REVIEW_JUDGE_MODEL": "test",
        "KORA_REVIEW_JUDGE_TOKEN": "private-canary",
    }

    configured = configured_judge(config)

    assert configured is not None
    assert configured.profile.model == "test"
    assert "private-canary" not in repr(configured)
    assert configured_judge({}) is None
    for url in (
        "",
        "http://example.org",
        "https://example.org/?key=value",
        "https://login@example.org/",
    ):
        with pytest.raises(ValueError, match="incomplete judge configuration"):
            configured_judge(config | {"KORA_REVIEW_JUDGE_URL": url})


@pytest.mark.asyncio
async def test_checkout_rejects_sleep_and_never_sends_the_snippet(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    async with database.transaction() as writer:
        await writer.execute(update(graph).values(name="flaky_test"))
        await writer.execute(
            update(run_inputs).values(params=canonical_bytes(CHECKOUT_INPUT))
        )
    for index, (identity, result) in enumerate(saved.records.items()):
        saved.records[identity] = result.model_copy(
            update={
                "output": OpaqueObject(
                    {
                        "file": "tests/test_checkout.py",
                        "action": "wait_for_update" if index else "sleep",
                        "seconds": 4,
                    }
                )
            }
        )
    judge = Judge()
    app = application(saved, api_capture, AuthorityClock(), judge)
    case = saved.request.cases[0]
    path = PATH.format(run=case.baseline_run_id)
    command = {
        "key": "checkout",
        "operation": {
            "action": "assess",
            "task_id": "T1",
            "expected": "change",
            "judge": True,
        },
    }

    async with client_for(app) as client:
        sleep = await client.post(path, json=command, headers=HEADERS)
        wait = await client.post(
            PATH.format(run=case.candidate_run_id), json=command, headers=HEADERS
        )
        before = await client.get(path, headers=HEADERS)
        cause = before.json()["causes"][0]
        rejection = await client.post(
            path,
            json={
                "key": "decline",
                "operation": {
                    "action": "reject",
                    "cause_id": cause["cause_id"],
                    "reason": "insufficient_sample",
                },
            },
            headers=HEADERS,
        )
        after = await client.get(path, headers=HEADERS)

    assert sleep.json()["entry"]["assessment"]["check"] == "fail"
    assert sleep.json()["entry"]["assessment"]["judge"] == "unavailable"
    assert wait.json()["entry"]["assessment"]["check"] == "pass"
    assert cause["proposed_change"] == "require_wait_for_update"
    assert rejection.status_code == 200
    assert after.json()["causes"][0]["status"] == "rejected"
    assert "snippet" not in after.text
    assert not judge.calls


@pytest.mark.asyncio
async def test_handoff_requires_a_confirmed_target_and_replays_all_controls(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database, 4)
    app = application(saved, api_capture, AuthorityClock())
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with database.transaction() as writer:
        for index, case in enumerate(saved.request.cases):
            control = index >= 2
            if control:
                await writer.execute(
                    update(run_inputs)
                    .where(
                        run_inputs.c.run_id.in_(
                            (case.baseline_run_id[4:], case.candidate_run_id[4:])
                        )
                    )
                    .values(
                        params=canonical_bytes(
                            {"job": "build", "log": "Upstream build failed"}
                        )
                    )
                )
            for name in (case.baseline_run_id, case.candidate_run_id):
                quote = (
                    "Upstream build failed"
                    if control or name == case.candidate_run_id
                    else "invented"
                )
                saved.records[name] = saved.records[name].model_copy(
                    update={
                        "output": OpaqueObject(
                            {"next_action": "get_upstream_log", "quote": quote}
                        )
                    }
                )
    async with client_for(app) as client:
        await client.post(path, json=ASSESS, headers=HEADERS)
        summary = await client.get(path, headers=HEADERS)
        cause = summary.json()["causes"][0]["cause_id"]
        pairs: list[Pair] = []
        for index in (0, 2):
            case = saved.request.cases[index]
            extra = saved.request.cases[index + 1]
            draft = await client.post(
                PATH.format(run=case.baseline_run_id), json=DRAFT, headers=HEADERS
            )
            example = ReviewedCase.model_validate(
                draft.json()["draft"]
                | {
                    "case_id": case.id,
                    "task_id": "T1" if index == 0 else "T2",
                    "partition": "training",
                    "expected": "get_upstream_log",
                    "label_revision": 1,
                    "sanitization": "reviewed_clean",
                    "reviewer_id": "curator",
                    "reproducible": True,
                }
            )
            pairs.append(
                Pair(
                    example=example,
                    candidate_run_id=case.candidate_run_id,
                    human_minutes=(1, 2, 1),
                    additional=(
                        Recording(
                            baseline_run_id=extra.baseline_run_id,
                            candidate_run_id=extra.candidate_run_id,
                            human_minutes=(1, 2, 1),
                        ),
                    ),
                )
            )
        cases = [pair.model_dump(mode="json") for pair in pairs]
        preview = await client.post(
            path,
            json={"key": "plan", "operation": {"action": "preview", "cases": cases}},
            headers=HEADERS,
        )
        digest = preview.json()["entry"]["comparison"]["plan_digest"]
        handoff = {
            "key": "propose",
            "operation": {
                "action": "handoff",
                "cause_id": cause,
                "benchmark_key": "checked",
                "cases": cases,
            },
        }

        compared = await client.post(
            path,
            json={
                "key": "checked",
                "operation": {
                    "action": "benchmark",
                    "cases": cases,
                    "plan_digest": digest,
                    "accept_unknown_or_over": True,
                },
            },
            headers=HEADERS,
        )
        blocked = await client.post(path, json=handoff, headers=HEADERS)
        decision = await client.post(
            path,
            json={
                "key": "confirm",
                "operation": {
                    "action": "confirm",
                    "cause_id": cause,
                    "reason": "quote_not_in_log",
                },
            },
            headers=HEADERS,
        )
        proposed = await client.post(path, json=handoff, headers=HEADERS)
        async with database.read_snapshot() as reader:
            runs = (await reader.scalars(select(run.c.id))).all()
            pins = (await reader.scalars(select(graph_default.c.number))).all()

    assert compared.status_code == 200, compared.text
    report = compared.json()["entry"]["comparison"]
    assert report["trials"] == 12
    assert report["scores"][2]["stable_passes"] == 2
    assert report["scores"][2]["human_minutes"] == "4"
    assert blocked.status_code == 422
    assert decision.status_code == 200
    assert proposed.status_code == 200, proposed.text + str(report)
    assert proposed.json()["entry"]["reason"] == "revise_quote_prompt"
    assert proposed.json()["entry"]["benchmark_key"] == "checked"
    assert len(runs) == 8
    assert not pins


@pytest.mark.asyncio
async def test_console_review_uses_current_session_and_mutation_csrf(
    database: Database, api_capture: Capture, personal_routes: ConsoleRoutes
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    path = "/console" + PATH.format(run=identity)
    clock = AuthorityClock()
    application = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(database, saved.read),
        console=personal_routes,
    )
    framework = application.application
    assert isinstance(framework, FastAPI)
    async with (
        framework.router.lifespan_context(framework),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url=HTTP_ORIGIN,
            trust_env=False,
        ) as client,
    ):
        issue = await client.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": identity},
            headers=HEADERS,
        )
        await client.get(issue.json()["url"], headers=REDEMPTION)
        headers = SAME_ORIGIN | {"origin": HTTP_ORIGIN}
        csrf = client.cookies["kora_csrf"]

        blocked = await client.post(path, json=ASSESS, headers=headers)
        accepted = await client.post(
            path, json=ASSESS, headers=headers | {"x-csrf-token": csrf}
        )
        report = await client.get(path, headers=SAME_ORIGIN)

    assert blocked.status_code == 403
    assert accepted.status_code == 200, accepted.text
    assert report.status_code == 200, report.text
    assert report.headers["cache-control"] == "no-store"
    assert report.json()["entries"] == [accepted.json()["entry"]]
    assert saved.reads == [identity]


@pytest.mark.asyncio
async def test_expired_key_reuse_when_the_global_purge_batch_is_full(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    app = application(saved, api_capture, AuthorityClock())
    old = START - timedelta(days=1)
    keys = [f"old-{index:02d}" for index in range(40)] + ["reuse"]
    async with database.transaction() as writer:
        await writer.execute(
            insert(run_review),
            [
                {
                    "run_id": identity[4:],
                    "request_key": key,
                    "created_at": old,
                    "request_digest": "3" * 64,
                    "expires_at": START,
                    "document": None,
                }
                for key in keys
            ],
        )
        await writer.execute(
            insert(run_review).values(
                run_id=identity[4:],
                request_key="live",
                created_at=old,
                request_digest="4" * 64,
                expires_at=START + timedelta(seconds=1),
            )
        )

    async with client_for(app) as client:
        created = await client.post(
            path, json=ASSESS | {"key": "reuse"}, headers=HEADERS
        )
        replay = await client.post(
            path, json=ASSESS | {"key": "reuse"}, headers=HEADERS
        )
    async with database.read_snapshot() as reader:
        remaining = set(await reader.scalars(select(run_review.c.request_key)))

    assert created.status_code == 200, created.text
    assert replay.content == created.content
    assert saved.reads == [identity]
    assert remaining >= {"live", "reuse"}
    assert len(remaining) == 10


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "code"), [(403, "API005"), (503, "API011")])
async def test_console_review_recheck_preserves_authority_error(
    database: Database,
    api_capture: Capture,
    personal_routes: ConsoleRoutes,
    status: int,
    code: str,
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    path = "/console" + PATH.format(run=identity)
    clock = AuthorityClock()

    async def authority(digest: str, context: AuthenticationContext) -> Principal:
        user = await personal_routes.authenticate_digest(digest, context)
        if not saved.reads:
            return user
        if status == 503:
            raise KoraProtocolError(
                "authentication_unavailable", "Unavailable", True, {}
            )
        return user.model_copy(
            update={"kind": "service", "runtime": "local", "namespaces": ()}
        )

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(database, saved.read),
        console=replace(personal_routes, authenticate_digest=authority),
    )
    framework = app.application
    assert isinstance(framework, FastAPI)
    async with (
        framework.router.lifespan_context(framework),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=HTTP_ORIGIN,
            trust_env=False,
        ) as client,
    ):
        issue = await client.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": identity},
            headers=HEADERS,
        )
        await client.get(issue.json()["url"], headers=REDEMPTION)
        headers = SAME_ORIGIN | {
            "origin": HTTP_ORIGIN,
            "x-csrf-token": client.cookies["kora_csrf"],
        }

        result = await client.post(path, json=ASSESS, headers=headers)
        async with database.read_snapshot() as reader:
            stored = await reader.scalar(select(run_review.c.request_key))

    assert saved.reads == [identity]
    assert result.status_code == status, result.text
    assert result.json()["error"]["code"] == code
    assert result.headers["cache-control"] == "no-store"
    assert stored is None


@pytest.mark.asyncio
async def test_review_rejection_distinguishes_structure_size_and_graph(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    async with database.transaction() as writer:
        await writer.execute(update(graph).values(name="other"))
    app = application(saved, api_capture, AuthorityClock())
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    command = ["eval", "review", identity, "--action", "--json"]
    cases = [
        (b"{}", "key", "key and operation"),
        (
            b'{"key":"one","operation":{"action":"private-value"}}',
            "operation.action",
            "assess",
        ),
        (
            b'{"key":"one","operation":{"action":"assess"}}',
            "operation.task_id",
            "task_id",
        ),
        (b'{"key":5,"operation":{}}', "key", "1-64"),
        (b'{"key":"one","operation":5}', "operation", "object"),
        (
            b'{"key":"one","operation":{"action":"assess","task_id":"ci_decision",'
            b'"expected":"inspect_test","private-value":true}}',
            "operation",
            "unsupported fields",
        ),
        (b"{", "command", "valid JSON"),
        (b" " * 65537, "command", "64 KiB"),
    ]

    async with client_for(app) as client:
        remote = [
            await client.post(
                path,
                content=data,
                headers={**HEADERS, "content-type": "application/json"},
            )
            for data, _, _ in cases
        ]
        incompatible = await client.post(path, json=ASSESS, headers=HEADERS)
    local = [await kora(command, {}, stdin=data) for data, _, _ in cases]

    for (_, location, hint), result, response in zip(cases, local, remote, strict=True):
        assert result.code == 2
        assert result.stderr == b""
        assert response.status_code == 422
        error = json.loads(result.stdout)["error"]
        finding = response.json()["error"]["details"]["errors"][0]
        assert error["location"] == error["details"]["field_path"] == location
        assert finding["path"] == location.split(".")
        assert finding["message"] == error["message"]
        assert hint in error["message"]
        assert b"private-value" not in result.stdout + response.content
    assert incompatible.status_code == 422
    issue = incompatible.json()["error"]["details"]["errors"][0]
    assert issue["path"] == ["graph"]
    assert "can_review" in issue["message"]


class _ReviewBudgetDatabase(Database):
    mode: str | None = None

    @asynccontextmanager
    async def read_snapshot(
        self, *, deadline: float | None = None
    ) -> AsyncGenerator[AsyncConnection]:
        if self.mode == "snapshot_deadline":
            raise DatabaseSnapshotRejected(DatabaseSnapshotFailure.DEADLINE)
        if self.mode == "cost_overflow":
            raise ApprovalCostOverflow()
        async with super().read_snapshot(deadline=deadline) as reader:
            yield reader


@pytest.mark.asyncio
async def test_review_read_budget_message_distinguishes_get_and_post_without_page_limit(
    database: Database, api_capture: Capture, personal_routes: ConsoleRoutes
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    api_path = PATH.format(run=identity)
    console_path = "/console" + api_path
    clock = AuthorityClock()
    review_db = _ReviewBudgetDatabase(database.settings)
    fail_post_budget = False

    async def read_result(namespace: str, run_id: str) -> RunResult | None:
        if fail_post_budget:
            raise ResultTooLarge("oversized")
        return await saved.read(namespace, run_id)

    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(review_db, read_result),
        console=personal_routes,
    )
    framework = app.application
    assert isinstance(framework, FastAPI)
    try:
        async with (
            framework.router.lifespan_context(framework),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=HTTP_ORIGIN,
                trust_env=False,
            ) as client,
        ):
            issue = await client.post(
                LOGIN_LINK_PATH,
                json={"namespace": "default", "run_id": identity},
                headers=HEADERS,
            )
            await client.get(issue.json()["url"], headers=REDEMPTION)
            console_headers = SAME_ORIGIN | {
                "origin": HTTP_ORIGIN,
                "x-csrf-token": client.cookies["kora_csrf"],
            }

            review_db.mode = "snapshot_deadline"
            snapshot_api_get = await client.get(api_path, headers=HEADERS)
            snapshot_api_post = await client.post(
                api_path, json=ASSESS, headers=HEADERS
            )
            snapshot_console_get = await client.get(console_path, headers=SAME_ORIGIN)
            snapshot_console_post = await client.post(
                console_path, json=ASSESS, headers=console_headers
            )

            review_db.mode = "cost_overflow"
            api_get = await client.get(api_path, headers=HEADERS)
            console_get = await client.get(console_path, headers=SAME_ORIGIN)

            review_db.mode = None
            fail_post_budget = True
            api_post = await client.post(api_path, json=ASSESS, headers=HEADERS)
            console_post = await client.post(
                console_path, json=ASSESS, headers=console_headers
            )
    finally:
        await review_db.close()

    for response in (
        snapshot_api_get,
        snapshot_api_post,
        snapshot_console_get,
        snapshot_console_post,
    ):
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["code"] == "API011"
        assert error["retryable"] is True
    for response in (api_get, console_get):
        assert response.status_code == 409
        error = response.json()["error"]
        assert error["code"] == "API002"
        assert error["retryable"] is False
        assert error["details"] == {"reason": "read_budget_exceeded"}
        assert "page limit" not in error["message"].lower()
        assert "time or size limit" in error["message"]
    for response in (api_post, console_post):
        assert response.status_code == 409
        error = response.json()["error"]
        assert error["code"] == "API002"
        assert error["retryable"] is False
        assert error["details"] == {"reason": "read_budget_exceeded"}
        assert "page limit" not in error["message"].lower()
        assert "saved assessment" in error["message"]
        assert "same request key" in error["message"]
        assert "previews and drafts" in error["message"]
    assert not saved.reads

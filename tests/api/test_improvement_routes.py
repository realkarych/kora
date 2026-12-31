import json
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from typing import Literal

import httpx
import pytest
from sqlalchemy import insert, select, update

from kora.api.review_contract import review_source
from kora.api.review_matrix import prepare as prepare_benchmark
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import (
    api_token,
    attempt,
    graph,
    graph_default,
    graph_version,
    node_instance,
    run,
    run_inputs,
    run_review,
)
from kora.engine.eval_benchmark import TrialLimits
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.graphs import OpaqueObject
from kora.models.improvement import Pair, Propose, Recording
from kora.models.run_review import ReviewCommand, ReviewEntry, ReviewReceipt, RunReview
from kora.protocols.eval_cases import ReviewedCase
from tests.api.run_read_support import authorization, token
from tests.api.support import api_capture, client_for
from tests.api.test_eval_compare import Saved
from tests.api.test_run_review import (
    ASSESS,
    DRAFT,
    HEADERS,
    PATH,
    application,
    recorded,
)
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.seed import START, Seeder
from tests.engine.graph_output_cases import child
from tests.engine.test_improvement_proposals import graphs, prepare
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture"]
REVIEWER = "independent-reviewer"
REVIEW_HEADERS = authorization(REVIEWER)


def remark(saved: Saved, index: int, task: str) -> JsonObject:
    identity = saved.request.cases[index].baseline_run_id
    return {
        "key": "remark",
        "operation": {
            "action": "remark",
            "attempt_id": saved.records[identity].attempt_id,
            "reason": " Weak--Quote ",
            "task_id": task,
            "intervention_id": "manual-correction",
        },
    }


async def add_reviewer(saved: Saved) -> None:
    database = saved.database
    reviewer = await token(database, saved.namespace, REVIEWER, transcripts=True)
    async with database.transaction() as writer:
        await writer.execute(
            update(api_token).where(api_token.c.id == reviewer).values(owner="reviewer")
        )
        await writer.execute(update(api_token).values(approve=True))


async def comparison(database: Database) -> Saved:
    saved = await recorded(database, 6)
    await add_reviewer(saved)
    async with database.transaction() as writer:
        for number, document in enumerate(graphs(), start=1):
            version = prepare(document)
            await writer.execute(
                update(graph_version)
                .where(graph_version.c.number == number)
                .values(
                    ir=version.values.ir,
                    ir_digest=version.digests.ir_digest,
                    value_encoding_version=1,
                    execution_contract=version.values.execution_contract,
                    execution_contract_digest=version.digests.execution_contract_digest,
                    deployment_digest=version.digests.deployment_digest,
                )
            )
        for index, pair in enumerate(saved.request.cases):
            if index in (2, 3):
                await writer.execute(
                    update(run_inputs)
                    .where(
                        run_inputs.c.run_id.in_(
                            (pair.baseline_run_id[4:], pair.candidate_run_id[4:])
                        )
                    )
                    .values(
                        params=canonical_bytes(
                            {"job": "control", "log": "Upstream build failed"}
                        )
                    )
                )
            for name in (pair.baseline_run_id, pair.candidate_run_id):
                failed = index in (0, 1, 4) and name == pair.baseline_run_id
                saved.records[name] = saved.records[name].model_copy(
                    update={
                        "output": OpaqueObject(
                            {
                                "next_action": "get_upstream_log",
                                "quote": "invented"
                                if failed
                                else "Upstream build failed",
                            }
                        )
                    }
                )
    return saved


async def cases(
    client: httpx.AsyncClient, saved: Saved, expected: str = "get_upstream_log"
) -> list[JsonValue]:
    result: list[JsonValue] = []
    for index, task in ((0, "T1"), (2, "control")):
        pair, extra = saved.request.cases[index : index + 2]
        path = PATH.format(run=pair.baseline_run_id)
        response = await client.post(path, json=DRAFT, headers=HEADERS)
        draft = ReviewReceipt.model_validate_json(response.content).draft
        assert draft
        reviewed = ReviewedCase.model_validate(
            draft.model_dump()
            | {
                "case_id": pair.id,
                "task_id": task,
                "source": "failure" if index == 0 else "success",
                "partition": "training",
                "expected": expected,
                "label_revision": 1,
                "sanitization": "reviewed_clean",
                "reviewer_id": "curator",
                "reproducible": True,
            }
        )
        result.append(
            Pair(
                example=reviewed,
                candidate_run_id=pair.candidate_run_id,
                human_minutes=(0, 2, 1),
                additional=(
                    Recording(
                        baseline_run_id=extra.baseline_run_id,
                        candidate_run_id=extra.candidate_run_id,
                        human_minutes=(0, 2, 1),
                    ),
                ),
            ).model_dump(mode="json")
        )
    return result


async def commands(
    client: httpx.AsyncClient, saved: Saved, *, single: bool = False
) -> tuple[JsonObject, JsonObject, JsonObject, RunReview]:
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    await client.post(path, json=ASSESS, headers=HEADERS)
    if not single:
        await client.post(
            PATH.format(run=pairs[4].baseline_run_id),
            json={
                "key": "another",
                "operation": {
                    "action": "assess",
                    "task_id": "T2",
                    "expected": "get_upstream_log",
                },
            },
            headers=HEADERS,
        )
        await client.post(
            PATH.format(run=pairs[5].baseline_run_id),
            json=remark(saved, 5, "T3"),
            headers=HEADERS,
        )
    return await proposal_commands(client, saved)


async def proposal_commands(
    client: httpx.AsyncClient, saved: Saved, expected: str = "get_upstream_log"
) -> tuple[JsonObject, JsonObject, JsonObject, RunReview]:
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    response = await client.get(path, headers=HEADERS)
    assert response.status_code == 200, response.text
    view = RunReview.model_validate_json(response.content)
    cause = view.causes[0].cause_id
    await client.post(
        path,
        json={
            "key": "confirm",
            "operation": {"action": "confirm", "cause_id": cause, "reason": "verified"},
        },
        headers=HEADERS,
    )
    suite = await cases(client, saved, expected)
    preview = await client.post(
        path,
        json={"key": "preview", "operation": {"action": "preview", "cases": suite}},
        headers=HEADERS,
    )
    receipt = ReviewReceipt.model_validate_json(preview.content)
    assert receipt.entry
    assert receipt.entry.comparison
    digest = receipt.entry.comparison.plan_digest
    proposal: JsonObject = {
        "key": "proposal",
        "operation": {
            "action": "propose",
            "cause_id": cause,
            "cases": suite,
            "kind": "prompt_revision",
            "plan_digest": digest,
        },
    }
    benchmark: JsonObject = {
        "key": "verify",
        "operation": {
            "action": "benchmark",
            "cases": suite,
            "plan_digest": digest,
            "accept_unknown_or_over": True,
        },
    }
    draft: JsonObject = {
        "key": "draft-graph",
        "operation": {
            "action": "graph_draft",
            "cause_id": cause,
            "cases": suite,
            "proposal_key": "proposal",
            "benchmark_key": "verify",
        },
    }
    return proposal, benchmark, draft, view


async def four_attempt_digest(saved: Saved, request: Propose) -> str:
    identity = request.cases[0].example.run_id
    async with saved.database.read_snapshot() as reader:
        source = await review_source(reader, saved.namespace, identity[4:])
        prepared = await prepare_benchmark(
            reader, saved.namespace, source, request.cases, request.soft_usd, START
        )
    limits = TrialLimits(
        max_trials=36,
        max_attempts=4,
        max_events=400,
        timeout_seconds=5,
        max_parallel=1,
    )
    plan = prepared.plan.model_copy(update={"limits": limits})
    pairs = "|".join(pair.model_dump_json() for pair in request.cases)
    digest = sha256(
        f"{plan.fingerprint}{pairs}|{request.soft_usd}".encode()
    ).hexdigest()
    assert digest != request.plan_digest
    return digest


async def four_attempt_approval(
    client: httpx.AsyncClient,
    saved: Saved,
    *,
    pending: Literal["benchmark", "graph_draft", "handoff"] = "graph_draft",
    change: str = "none",
) -> tuple[JsonObject, JsonObject | None, JsonObject]:
    proposal, benchmark, draft, _ = await commands(client, saved)
    request = Propose.model_validate(proposal["operation"])
    identity = request.cases[0].example.run_id
    path = PATH.format(run=identity)
    entries: list[tuple[JsonObject, JsonObject, str]] = []
    previous = None
    if pending == "handoff":
        operation = child(draft, "operation")
        operation["action"] = "handoff"
        del operation["proposal_key"]
    else:
        proposed = await client.post(path, json=proposal, headers=HEADERS)
        assert proposed.status_code == 200, proposed.text
        entry = child(proposed.json(), "entry")
        previous = child(entry, "proposal")
        if change == "identity":
            previous["candidate"] = saved.request.baseline_version_id
        entries.append((proposal, entry, "proposal"))
    if pending != "benchmark":
        verified = await client.post(path, json=benchmark, headers=HEADERS)
        assert verified.status_code == 200, verified.text
        report = child(verified.json(), "entry")
        assert child(report, "comparison")["state"] == "finished"
        if change == "report":
            child(report, "comparison")["reason"] = "regression"
        entries.append((benchmark, report, "comparison"))
    digest = await four_attempt_digest(saved, request)
    if pending == "benchmark":
        child(benchmark, "operation")["plan_digest"] = digest
    async with saved.database.transaction() as writer:
        for command, entry, field in entries:
            child(command, "operation")["plan_digest"] = digest
            child(entry, field)["plan_digest"] = digest
            document = ReviewEntry.model_validate(entry)
            body = ReviewCommand.model_validate(command).model_dump_json()
            request_digest = sha256((document.actor_digest + body).encode()).hexdigest()
            if change == "digest" and field == "proposal":
                request_digest = "a" * 64
            await writer.execute(
                update(run_review)
                .where(
                    run_review.c.run_id == identity[4:],
                    run_review.c.request_key == document.key,
                )
                .values(
                    document=document.model_dump_json(), request_digest=request_digest
                )
            )
    return draft, previous, benchmark


async def add_control_attempts(saved: Saved, count: int) -> None:
    control = saved.request.cases[3].candidate_run_id
    async with saved.database.transaction() as writer:
        seed = Seeder(writer)
        node = await seed.node(control[4:], "extra", "succeeded", True)
        for number in range(1, count + 1):
            status = "succeeded" if number == count else "failed"
            await seed.attempt(node, status, number)


@pytest.mark.asyncio
async def test_four_attempt_proposal_can_run_its_pending_benchmark(
    database: Database, api_capture: Capture
) -> None:
    saved = await comparison(database)
    await add_control_attempts(saved, 3)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        draft, proposal, benchmark = await four_attempt_approval(
            client, saved, pending="benchmark"
        )
    async with client_for(saved.app(api_capture)) as client:
        digest = deepcopy(benchmark)
        child(digest, "operation")["plan_digest"] = "f" * 64
        budget = deepcopy(benchmark)
        child(budget, "operation")["soft_usd"] = "1"

        denied = await client.post(path, json=benchmark, headers=REVIEW_HEADERS)
        wrong_plan = await client.post(path, json=digest, headers=HEADERS)
        wrong_budget = await client.post(path, json=budget, headers=HEADERS)
        verified = await client.post(path, json=benchmark, headers=HEADERS)
        replay = await client.post(path, json=benchmark, headers=HEADERS)
        own = await client.post(path, json=draft, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    for response in (denied, wrong_plan, wrong_budget):
        assert response.status_code == 409, response.text
    assert verified.status_code == 200, verified.text
    assert verified.content == replay.content
    assert proposal is not None
    report = verified.json()["entry"]["comparison"]
    assert report["state"] == "finished"
    assert report["plan_digest"] == proposal["plan_digest"]
    assert own.status_code == 422
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["entry"]["graph_draft"]["proposal"] == proposal
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_pending_four_attempt_benchmark_requires_cost_acceptance(
    database: Database, api_capture: Capture
) -> None:
    saved = await comparison(database)
    async with database.transaction() as writer:
        await writer.execute(update(node_instance).values(kind="agent"))
        await writer.execute(update(attempt).values(started_at=START, lease_epoch=1))
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        draft, _, benchmark = await four_attempt_approval(
            client, saved, pending="benchmark"
        )
        unaccepted = deepcopy(benchmark)
        child(unaccepted, "operation")["accept_unknown_or_over"] = False

        refused = await client.post(path, json=unaccepted, headers=HEADERS)
        accepted = await client.post(path, json=benchmark, headers=HEADERS)
        blocked = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    assert refused.status_code == blocked.status_code == 409
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["entry"]["comparison"]["budget"] == "unknown"
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["absent", "digest", "identity", "attempts", "rejected"]
)
async def test_four_attempt_benchmark_requires_matching_proposal(
    database: Database, api_capture: Capture, change: str
) -> None:
    saved = await comparison(database)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        if change == "absent":
            command, benchmark, _, _ = await commands(client, saved)
            request = Propose.model_validate(command["operation"])
            child(benchmark, "operation")["plan_digest"] = await four_attempt_digest(
                saved, request
            )
        else:
            _, proposal, benchmark = await four_attempt_approval(
                client, saved, pending="benchmark", change=change
            )
            assert proposal is not None
            if change == "attempts":
                await add_control_attempts(saved, 4)
            elif change == "rejected":
                rejected = await client.post(
                    path,
                    json={
                        "key": "reject",
                        "operation": {
                            "action": "reject",
                            "cause_id": proposal["cause_id"],
                            "reason": "unsafe",
                        },
                    },
                    headers=REVIEW_HEADERS,
                )
                assert rejected.status_code == 200, rejected.text
        reads = saved.reads.copy()

        response = await client.post(path, json=benchmark, headers=HEADERS)
        history = await client.get(path, headers=HEADERS)

    assert response.status_code == 409, response.text
    assert all(row["action"] != "benchmark" for row in history.json()["entries"])
    assert saved.reads == reads
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["graph_draft", "handoff"])
@pytest.mark.parametrize("change", ["none", "budget", "report", "attempts"])
async def test_replay_finished_four_attempt_benchmark(
    database: Database,
    api_capture: Capture,
    action: Literal["graph_draft", "handoff"],
    change: str,
) -> None:
    saved = await comparison(database)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        draft, proposal, benchmark = await four_attempt_approval(
            client, saved, pending=action, change=change
        )
        if change == "budget":
            child(draft, "operation")["soft_usd"] = "1"
        elif change == "attempts":
            await add_control_attempts(saved, 4)

        response = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    if change == "none":
        assert response.status_code == 200, response.text
        entry = response.json()["entry"]
        assert entry["action"] == action
        assert entry["benchmark_key"] == benchmark["key"]
        if action == "handoff":
            assert entry["graph_draft"] is None
        else:
            assert proposal is not None
            assert entry["graph_draft"]["proposal"] == proposal
    else:
        assert response.status_code == 409, response.text
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_independent_local_graph_draft_and_parity(
    database: Database, api_capture: Capture
) -> None:
    saved = await comparison(database)
    identity = saved.request.cases[0].baseline_run_id
    path = PATH.format(run=identity)
    app = saved.app(api_capture)
    async with (
        running_app(app) as origin,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        proposal, benchmark, draft, view = await commands(client, saved)
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": REVIEWER}, "operating"
        )
        try:
            proposed = await client.post(path, json=proposal, headers=HEADERS)
            premature = await client.post(path, json=draft, headers=REVIEW_HEADERS)
            verified = await client.post(path, json=benchmark, headers=HEADERS)
            own = await client.post(path, json=draft, headers=HEADERS)
            response = await client.post(path, json=draft, headers=REVIEW_HEADERS)
            duplicate = await client.post(
                path, json=draft | {"key": "duplicate"}, headers=REVIEW_HEADERS
            )
            cli = await kora(
                [
                    "eval",
                    "review",
                    identity,
                    "--namespace",
                    "default",
                    "--action",
                    "--json",
                ],
                {"KORA_URL": origin, "KORA_TOKEN": REVIEWER},
                stdin=canonical_bytes(draft),
            )
            mcp = await session.request(
                "tools/call",
                {
                    "name": "kora_run_review",
                    "arguments": {
                        "namespace": "default",
                        "run_id": identity,
                        "command": draft,
                    },
                },
            )
        finally:
            code, stderr = await session.close()
    async with database.read_snapshot() as reader:
        runs = (await reader.scalars(select(run.c.id))).all()
        pins = (await reader.scalars(select(graph_default.c.number))).all()

    assert view.causes[0].tasks == 3
    assert view.causes[0].interventions == 1
    assert view.causes[0].reworked_runs == (saved.request.cases[5].baseline_run_id,)
    assert proposed.status_code == 200, proposed.text
    assert premature.status_code == 409
    assert verified.status_code == 200, verified.text
    assert own.status_code == duplicate.status_code == 422
    assert response.status_code == 200, response.text
    assert code == cli.code == 0, stderr
    assert (
        response.json()
        == json.loads(cli.stdout)
        == child(mcp, "result", "structuredContent")
    )
    entry = ReviewReceipt.model_validate_json(response.content).entry
    assert entry
    assert entry.graph_draft
    assert entry.graph_draft.kind == "graph_improvement"
    assert entry.graph_draft.branch.startswith("kora/improvement/")
    assert entry.graph_draft.proposal.edit.kind == "prompt_revision"
    assert entry.graph_draft.proposal.controls == ("ticket-2",)
    assert entry.graph_draft.proposal.repeats == 2
    assert len(runs) == len(saved.records)
    assert not pins
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_single_severe_escalation_can_be_rejected(
    database: Database, api_capture: Capture
) -> None:
    saved = await comparison(database)
    clock = AuthorityClock()
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with client_for(application(saved, api_capture, clock)) as client:
        proposal, benchmark, draft, view = await commands(client, saved, single=True)

        insufficient = await client.post(path, json=proposal, headers=HEADERS)
        child(proposal, "operation")["severe_reason"] = "critical_incident"
        proposed = await client.post(path, json=proposal, headers=HEADERS)
        await client.post(path, json=benchmark, headers=HEADERS)
        clock.moment += timedelta(seconds=1)
        rejected = await client.post(
            path,
            json={
                "key": "decline",
                "operation": {
                    "action": "reject",
                    "cause_id": view.causes[0].cause_id,
                    "reason": "unsafe",
                },
            },
            headers=REVIEW_HEADERS,
        )
        blocked = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        after = await client.get(path, headers=HEADERS)

    assert insufficient.status_code == 422
    assert proposed.status_code == rejected.status_code == 200
    assert blocked.status_code == 422
    assert after.json()["causes"][0]["status"] == "rejected"
    assert all(not row["graph_draft"] for row in after.json()["entries"])


@pytest.mark.asyncio
@pytest.mark.parametrize("regress", [True, False])
async def test_changed_controls_or_failed_repeat_cannot_reach_draft(
    database: Database,
    api_capture: Capture,
    regress: bool,
) -> None:
    saved = await comparison(database)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        proposal, benchmark, draft, _ = await commands(client, saved)
        await client.post(path, json=proposal, headers=HEADERS)
        if regress:
            saved.records[saved.request.cases[3].candidate_run_id].output["quote"] = (
                "fabricated"
            )
        else:
            draft = deepcopy(draft)
            suite = child(draft, "operation")["cases"]
            assert isinstance(suite, list)
            control = suite[1]
            assert isinstance(control, dict)
            child(control, "example")["label_revision"] = 2

        verified = await client.post(path, json=benchmark, headers=HEADERS)
        refused = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    assert verified.status_code == 200
    assert refused.status_code == 409
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_unsupported_finding_and_no_improvement_self_trigger(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with database.transaction() as writer:
        await writer.execute(update(graph).values(name="unclassified"))
    async with client_for(saved.app(api_capture)) as client:
        request = remark(saved, 0, "T1")

        posted = await client.post(path, json=request, headers=HEADERS)
        report = await client.get(path, headers=HEADERS)
        async with database.transaction() as writer:
            await writer.execute(update(graph).values(name="improve_ci_decision"))
        self_trigger = await client.post(path, json=request, headers=HEADERS)
        hidden = await client.get(path, headers=HEADERS)

    assert posted.status_code == 200, posted.text
    finding = report.json()["causes"][0]
    assert finding["reason"] == "weak_quote"
    assert finding["finding"] == {
        "owner": "graph_owner",
        "refusal_reason": "unsupported_task_class",
    }
    assert not finding["allowed_changes"]
    assert self_trigger.status_code == 404
    assert not hidden.json()["causes"]


@pytest.mark.asyncio
async def test_production_recurrence_recommends_rollback_without_repinning(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    request = remark(saved, 0, "T1")
    async with client_for(saved.app(api_capture)) as client:
        await client.post(path, json=request, headers=HEADERS)
        async with database.transaction() as writer:
            graph_id = await writer.scalar(select(graph.c.id))
            await writer.execute(
                insert(graph_default).values(
                    graph_id=graph_id, number=2, created_at=START, updated_at=START
                )
            )
        child(request, "operation").update(
            {
                "task_id": "fresh",
                "attempt_id": saved.records[pair.candidate_run_id].attempt_id,
            }
        )

        before = await client.get(path, headers=HEADERS)
        await client.post(
            PATH.format(run=pair.candidate_run_id), json=request, headers=HEADERS
        )
        after = await client.get(path, headers=HEADERS)
    async with database.read_snapshot() as reader:
        pinned = await reader.scalar(select(graph_default.c.number))

    assert before.json()["causes"][0]["follow_up"]["status"] == "no_observations"
    effect = after.json()["causes"][0]["follow_up"]
    assert effect["status"] == "recurred"
    assert effect["rollback_recommended"]
    assert effect["previous_version"] == saved.request.baseline_version_id
    assert effect["pinned_version"] == saved.request.candidate_version_id
    assert pinned == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["graph_draft", "handoff", "benchmark"])
async def test_pinned_observations_exclude_records_used_in_the_comparison(
    database: Database, api_capture: Capture, action: str
) -> None:
    saved = await comparison(database)
    clock = AuthorityClock()
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    async with client_for(application(saved, api_capture, clock)) as client:
        proposal, benchmark, draft, _ = await commands(client, saved)
        if action == "graph_draft":
            proposed = await client.post(path, json=proposal, headers=HEADERS)
            assert proposed.status_code == 200
        elif action == "handoff":
            operation = child(draft, "operation")
            operation["action"] = action
            del operation["proposal_key"]
        created = await client.post(path, json=benchmark, headers=HEADERS)
        if action != "benchmark":
            assert created.status_code == 200
            clock.moment += timedelta(seconds=1)
            created = await client.post(path, json=draft, headers=REVIEW_HEADERS)
            assert created.status_code == 200, created.text
            assessment = deepcopy(ASSESS)
            child(assessment, "operation")["judge"] = False
            for index in range(15):
                refreshed = await client.post(
                    path, json=assessment | {"key": f"check-{index}"}, headers=HEADERS
                )
                assert refreshed.status_code == 200, refreshed.text
        async with database.transaction() as writer:
            graph_id = await writer.scalar(select(graph.c.id))
            await writer.execute(
                insert(graph_default).values(
                    graph_id=graph_id, number=2, created_at=START, updated_at=START
                )
            )
        reused = remark(saved, 0, "relabelled")
        child(reused, "operation")["attempt_id"] = saved.records[
            pair.candidate_run_id
        ].attempt_id

        await client.post(
            PATH.format(run=pair.candidate_run_id), json=reused, headers=HEADERS
        )
        before = await client.get(path, headers=HEADERS)
        await client.post(
            PATH.format(run=saved.request.cases[5].candidate_run_id),
            json={
                "key": "new",
                "operation": {
                    "action": "assess",
                    "task_id": "fresh",
                    "expected": "get_upstream_log",
                },
            },
            headers=HEADERS,
        )
        after = await client.get(path, headers=HEADERS)

    assert created.status_code == 200, created.text
    if action != "benchmark":
        entries = RunReview.model_validate_json(before.content).entries
        assert len(entries) == 16
        assert {entry.action for entry in entries} == {action, "assess"}
    assert before.json()["causes"][0]["follow_up"]["status"] == "no_observations"
    effect = after.json()["causes"][0]["follow_up"]
    assert effect["status"] == "incomplete"
    assert effect["unknown"] == 1
    assert not effect["rollback_recommended"]


@pytest.mark.asyncio
async def test_remark_requires_matching_attempt_and_stable_task(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database, 2)
    path = PATH.format(run=saved.request.cases[0].baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        await client.post(path, json=ASSESS, headers=HEADERS)

        mismatch = await client.post(path, json=remark(saved, 1, "T1"), headers=HEADERS)
        renamed = await client.post(path, json=remark(saved, 0, "new"), headers=HEADERS)
        accepted = await client.post(path, json=remark(saved, 0, "T1"), headers=HEADERS)
        receipt = await client.get(path, headers=HEADERS)

    assert mismatch.status_code == renamed.status_code == 422
    assert accepted.status_code == 200
    cause = receipt.json()["causes"][0]
    assert cause["tasks"] == cause["attempts"] == cause["interventions"] == 1


@pytest.mark.asyncio
async def test_graph_draft_branch_cannot_be_a_production_source(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    identity = saved.request.cases[0].baseline_run_id
    async with database.transaction() as writer:
        await writer.execute(
            update(run)
            .where(run.c.id == identity[4:])
            .values(idempotency_key="kora/improvement/" + "a" * 64)
        )
    async with client_for(saved.app(api_capture)) as client:
        path = PATH.format(run=identity)

        result = await client.post(path, json=ASSESS, headers=HEADERS)
        report = await client.get(path, headers=HEADERS)

    assert result.status_code == 404
    assert report.json()["origin"] == "unknown"
    assert not saved.reads


@pytest.mark.asyncio
async def test_matching_check_on_a_new_task_can_show_not_seen(
    database: Database, api_capture: Capture
) -> None:
    saved = await recorded(database)
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    request = remark(saved, 0, "T1")
    child(request, "operation")["reason"] = "wrong_action"
    saved.records[pair.candidate_run_id].output["quote"] = "Upstream build failed"
    async with client_for(saved.app(api_capture)) as client:
        await client.post(path, json=request, headers=HEADERS)
        async with database.transaction() as writer:
            graph_id = await writer.scalar(select(graph.c.id))
            await writer.execute(
                insert(graph_default).values(
                    graph_id=graph_id, number=2, created_at=START, updated_at=START
                )
            )

        assessed = await client.post(
            PATH.format(run=pair.candidate_run_id),
            json={
                "key": "checked",
                "operation": {
                    "action": "assess",
                    "task_id": "fresh",
                    "expected": "get_upstream_log",
                },
            },
            headers=HEADERS,
        )
        report = await client.get(path, headers=HEADERS)

    assert assessed.status_code == 200
    effect = report.json()["causes"][0]["follow_up"]
    assert effect["status"] == "not_seen"
    assert effect["checked"] == 1
    assert not effect["rollback_recommended"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["graph_draft", "handoff"])
@pytest.mark.parametrize("change", ["quote", "attempt", "control", "candidate_repeat"])
async def test_replay_checks_original_assessment_and_control_identity(
    database: Database, api_capture: Capture, action: str, change: str
) -> None:
    saved = await comparison(database)
    pairs = saved.request.cases
    target = pairs[0].baseline_run_id
    path = PATH.format(run=target)
    async with client_for(saved.app(api_capture)) as client:
        proposal, benchmark, draft, _ = await commands(client, saved)
        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        if action == "handoff":
            operation = child(draft, "operation")
            operation["action"] = action
            del operation["proposal_key"]
        if change == "quote":
            saved.records[target].output["quote"] = "still invented"
        elif change == "attempt":
            saved.records[target] = saved.records[target].model_copy(
                update={
                    "attempt_id": saved.records[pairs[1].baseline_run_id].attempt_id
                }
            )
        else:
            control = change == "control"
            run = pairs[3].baseline_run_id if control else pairs[1].candidate_run_id
            assessed = await client.post(
                PATH.format(run=run),
                json={
                    "key": change,
                    "operation": {
                        "action": "assess",
                        "task_id": "T2" if control else "T1",
                        "expected": "get_upstream_log" if control else "inspect_runner",
                    },
                },
                headers=HEADERS,
            )
            assert assessed.status_code == 200

        refused = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        history = await client.get(path, headers=HEADERS)

    assert proposed.status_code == compared.status_code == 200
    assert refused.status_code == 422
    assert all(row["action"] != action for row in history.json()["entries"])
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_unassessed_remark_still_requires_a_reproducible_failure(
    database: Database, api_capture: Capture
) -> None:
    saved = await comparison(database)
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    async with database.transaction() as writer:
        await writer.execute(
            update(run_inputs)
            .where(run_inputs.c.run_id == pairs[4].baseline_run_id[4:])
            .values(params=canonical_bytes({"job": "no-log"}))
        )
    async with client_for(saved.app(api_capture)) as client:
        for index, task in ((0, "T1"), (4, "T2")):
            posted = await client.post(
                PATH.format(run=pairs[index].baseline_run_id),
                json=remark(saved, index, task),
                headers=HEADERS,
            )
            assert posted.status_code == 200
        proposal, benchmark, draft, _ = await proposal_commands(client, saved)

        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    assert proposed.status_code == compared.status_code == reviewed.status_code == 200
    assert reviewed.json()["entry"]["graph_draft"]["proposal"]["repeats"] == 2
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_ci_handoff_cannot_relabel_wrong_action(
    database: Database, api_capture: Capture
) -> None:
    saved = await comparison(database)
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    for pair in pairs[:2]:
        saved.records[pair.baseline_run_id].output["next_action"] = "inspect_test"
    async with client_for(saved.app(api_capture)) as client:
        assessed = await client.post(
            path,
            json={
                "key": "wrong",
                "operation": {
                    "action": "assess",
                    "task_id": "T1",
                    "expected": "inspect_runner",
                },
            },
            headers=HEADERS,
        )
        _, benchmark, handoff, _ = await proposal_commands(client, saved)
        operation = child(handoff, "operation")
        operation["action"] = "handoff"
        del operation["proposal_key"]

        compared = await client.post(path, json=benchmark, headers=HEADERS)
        refused = await client.post(path, json=handoff, headers=HEADERS)

    assert assessed.json()["entry"]["assessment"]["reason"] == "wrong_action"
    assert compared.json()["entry"]["comparison"]["cases"][0]["change"] == "fixed"
    assert refused.status_code == 422

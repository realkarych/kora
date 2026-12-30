from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from sqlalchemy import insert, select, update

from kora.api.graph_deployment import PreparedDeployment, prepare_graph_deployment
from kora.api.graph_deployment_writer import PublishedGraphVersion
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import (
    attempt,
    graph,
    graph_default,
    graph_version,
    node_instance,
    run,
    run_inputs,
    run_review,
)
from kora.engine.graph_command_manifests import GraphDeploymentSelectors
from kora.graph import CompiledGraph, compile_graph
from kora.ir.agent_secrets import UNENFORCED
from kora.ir.deployment_checks import DeploymentSelection
from kora.ir.json import parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.graphs import OpaqueObject
from kora.models.run_review import ReviewReceipt
from tests.api.deployment_cases import DEFAULT_POLICY, owned_evaluator, publish
from tests.api.support import api_capture, client_for
from tests.api.test_custom_run_review import curate
from tests.api.test_eval_compare import Saved
from tests.api.test_improvement_routes import (
    REVIEW_HEADERS,
    add_reviewer,
    proposal_commands,
    remark,
)
from tests.api.test_run_review import DRAFT, HEADERS, PATH, application, recorded
from tests.db.seed import START, Seeder
from tests.engine.approval_cost_support import cost_usage, coverage
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding

__all__ = ["api_capture"]

INSTRUCTION = "Route water damage to property even when the building is occupied."
CLAIMS = """from pydantic import BaseModel
from kora.graph import PARAMS, Harness, Input, Review, Runtime, graph, node

class Claim(BaseModel):
    damage: str

class Routing(BaseModel):
    desk: str

@graph(namespace="default", runtime=Runtime.LOCAL, params=Claim,
    review=Review(task="TASK", step="assign", field="desk",
        outcomes=["property", "vehicle", "hold"], refusals=["hold"], baseline="hold"))
def claims_router():
    desk = node.agent("assign", harness=Harness.CODEX, inputs=[Input("data", PARAMS)],
        prompt='''Assign a claims desk.EXTRA''', output_schema=Routing)
"""


async def deploy(saved: Saved, path: Path, source: str) -> PublishedGraphVersion:
    path.write_text(source)
    compiled = compile_graph(path)
    assert isinstance(compiled, CompiledGraph), compiled
    async with owned_evaluator() as evaluator:
        deployment = await prepare_graph_deployment(
            parse_json_object(compiled.document),
            GraphDeploymentSelectors("default", "claims_router", "claims_router"),
            DeploymentSelection("codex", UNENFORCED, personal=True),
            DEFAULT_POLICY,
            evaluator,
            binding=publication_binding(),
            parameter_binding=parameter_binding(),
        )
    assert isinstance(deployment, PreparedDeployment), deployment
    return await publish(saved.database, deployment, saved.namespace, saved.owner)


async def claims(
    database: Database,
    path: Path,
    task: str,
    *,
    change_rule: bool = False,
    outside_sample: bool = False,
) -> Saved:
    saved = await recorded(database, 6)
    await add_reviewer(saved)
    source = CLAIMS.replace("TASK", task)
    before = await deploy(saved, path, source.replace("EXTRA", ""))
    if change_rule:
        source = source.replace('baseline="hold"', 'baseline="vehicle"')
    after = await deploy(saved, path, source.replace("EXTRA", "\n" + INSTRUCTION))
    async with database.transaction() as writer:
        identity = await writer.scalar(
            select(graph.c.id).where(graph.c.name == "claims_router")
        )
        if outside_sample:
            assert identity
            await Seeder(writer).runs(
                saved.namespace, identity, before.graph_version_id, 3
            )
        await writer.execute(
            update(node_instance).values(node_path="assign", kind="agent")
        )
        await writer.execute(
            update(attempt).values(
                started_at=START,
                execution_state="stopped",
                usage_coverage=coverage().model_dump(mode="json"),
            )
        )
        for index, pair in enumerate(saved.request.cases):
            damage = ("water", "water", "fire", "fire", "flood", "roof")[index]
            for name, version in (
                (pair.baseline_run_id, before),
                (pair.candidate_run_id, after),
            ):
                await writer.execute(
                    update(run)
                    .where(run.c.id == name[4:])
                    .values(
                        graph_id=identity, graph_version_id=version.graph_version_id
                    )
                )
                await writer.execute(
                    update(run_inputs)
                    .where(run_inputs.c.run_id == name[4:])
                    .values(params=canonical_bytes({"damage": damage}))
                )
                await cost_usage(writer, saved.records[name].attempt_id[4:])
                wrong = index in (0, 1, 4) and version == before
                saved.records[name] = saved.records[name].model_copy(
                    update={
                        "node_path": "assign",
                        "graph_version_id": "gv_" + version.graph_version_id,
                        "output": OpaqueObject(
                            {"desk": "hold" if wrong else "property"}
                        ),
                    }
                )
    return saved


async def pin_candidate(database: Database) -> None:
    async with database.transaction() as writer:
        identity = await writer.scalar(
            select(graph.c.id).where(graph.c.name == "claims_router")
        )
        await writer.execute(
            insert(graph_default).values(
                graph_id=identity, number=2, created_at=START, updated_at=START
            )
        )


async def assess(
    client: httpx.AsyncClient,
    run_id: str,
    task: str,
    expected: str = "property",
    *,
    key: str = "assess",
) -> None:
    response = await client.post(
        PATH.format(run=run_id),
        json={
            "key": key,
            "operation": {"action": "assess", "task_id": task, "expected": expected},
        },
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["insurance_claim", "ci_decision"])
async def test_checked_prompt_change_for_a_published_rule(
    database: Database, api_capture: Capture, tmp_path: Path, task: str
) -> None:
    saved = await claims(database, tmp_path / "graph.py", task)
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    async with client_for(saved.app(api_capture)) as client:
        await assess(client, pairs[0].baseline_run_id, "T1")
        await assess(client, pairs[4].baseline_run_id, "T2")
        proposal, benchmark, draft, view = await proposal_commands(
            client, saved, "property"
        )
        stale = {
            "key": "stale",
            "operation": child(proposal, "operation") | {"plan_digest": "0" * 64},
        }
        handoff = {
            "key": "short",
            "operation": {
                name: value
                for name, value in child(draft, "operation").items()
                if name != "proposal_key"
            }
            | {"action": "handoff"},
        }

        refused = await client.post(path, json=stale, headers=HEADERS)
        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        shortcut = await client.post(path, json=handoff, headers=REVIEW_HEADERS)
        own = await client.post(path, json=draft, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        await pin_candidate(database)
        await assess(client, pairs[0].candidate_run_id, "renamed")
        reused = await client.get(path, headers=HEADERS)
        await assess(client, pairs[1].baseline_run_id, "T1")
        await assess(client, pairs[4].candidate_run_id, "control")
        changed = await client.get(path, headers=HEADERS)
        await assess(client, pairs[5].candidate_run_id, "fresh")
        fresh = await client.get(path, headers=HEADERS)

    (cause,) = view.causes
    assert cause.reason == "wrong_action"
    assert cause.task_class == task
    assert cause.step == "assign"
    assert [e.rule for e in cause.allowed_changes] == ["append_review_instruction"]
    assert refused.status_code == shortcut.status_code == own.status_code == 422
    assert proposed.status_code == 200, proposed.text
    assert compared.status_code == 200, compared.text
    assert reviewed.status_code == 200, reviewed.text
    entry = ReviewReceipt.model_validate_json(reviewed.content).entry
    assert entry
    assert entry.graph_draft
    change = entry.graph_draft.proposal
    assert change.edit.value == sha256(INSTRUCTION.encode()).hexdigest()
    assert change.baseline_ir_sha256 != change.candidate_ir_sha256
    assert change.checker_sha256 == compared.json()["entry"]["comparison"]["checker"]
    assert change.repeats == 2
    assert reused.json()["causes"][0]["follow_up"]["status"] == "no_observations"
    (revised,) = changed.json()["causes"]
    assert revised["cause_id"] != cause.cause_id
    assert revised["status"] == "hypothesis"
    assert revised["follow_up"]["status"] == "no_observations"
    assert revised["follow_up"]["checked"] == 0
    assert fresh.json()["causes"][0]["follow_up"]["status"] == "not_seen"
    assert fresh.json()["causes"][0]["follow_up"]["checked"] == 1
    assert INSTRUCTION not in fresh.text + str(api_capture.finish())
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_graph_draft_rechecks_controls_and_candidate_identity(
    database: Database, api_capture: Capture, tmp_path: Path
) -> None:
    saved = await claims(database, tmp_path / "graph.py", "insurance_claim")
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    control = saved.records[pairs[3].candidate_run_id]
    async with client_for(saved.app(api_capture)) as client:
        await assess(client, pairs[0].baseline_run_id, "T1")
        await assess(client, pairs[4].baseline_run_id, "T2")
        proposal, benchmark, draft, _ = await proposal_commands(
            client, saved, "property"
        )
        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)

        control.output["desk"] = "vehicle"
        regression = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        control.output["desk"] = "property"
        async with database.transaction() as writer:
            await writer.execute(
                update(graph_version)
                .where(graph_version.c.id == control.graph_version_id[3:])
                .values(ir_digest="0" * 64)
            )
        stale = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        history = await client.get(path, headers=HEADERS)

    assert proposed.status_code == compared.status_code == 200
    assert regression.status_code == 409
    assert stale.status_code == 422
    assert all(not entry["graph_draft"] for entry in history.json()["entries"])
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_remarks_cannot_bridge_different_rules_with_the_same_task(
    database: Database, api_capture: Capture, tmp_path: Path
) -> None:
    saved = await claims(
        database, tmp_path / "graph.py", "ci_decision", change_rule=True
    )
    pair = saved.request.cases[0]
    path = PATH.format(run=pair.baseline_run_id)
    first = remark(saved, 0, "T1")
    second = remark(saved, 0, "fresh")
    child(second, "operation")["attempt_id"] = saved.records[
        pair.candidate_run_id
    ].attempt_id
    async with client_for(saved.app(api_capture)) as client:
        await client.post(path, json=first, headers=HEADERS)
        await pin_candidate(database)

        recorded_again = await client.post(
            PATH.format(run=pair.candidate_run_id), json=second, headers=HEADERS
        )
        history = await client.get(path, headers=HEADERS)

    assert recorded_again.status_code == 200
    (cause,) = history.json()["causes"]
    assert cause["reason"] == "weak_quote"
    assert cause["finding"]["refusal_reason"] == "no_bounded_change"
    assert cause["allowed_changes"] == []
    assert cause["follow_up"]["status"] == "no_observations"
    assert not cause["follow_up"]["rollback_recommended"]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting", [False, True])
async def test_proposal_cannot_relabel_a_confirmed_failure(
    database: Database, api_capture: Capture, tmp_path: Path, conflicting: bool
) -> None:
    saved = await claims(database, tmp_path / "graph.py", "insurance_claim")
    pairs = saved.request.cases
    target = pairs[0].baseline_run_id
    path = PATH.format(run=target)
    async with client_for(saved.app(api_capture)) as client:
        await assess(client, target, "T1", "vehicle")
        if conflicting:
            await assess(client, target, "T1", "property", key="second")
        await assess(client, pairs[4].baseline_run_id, "T2")
        proposal, benchmark, draft, view = await proposal_commands(
            client, saved, "property"
        )

        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        history = await client.get(path, headers=HEADERS)

    assert view.causes[0].reason == "wrong_action"
    assert compared.status_code == 200
    assert compared.json()["entry"]["comparison"]["cases"][0]["change"] == "fixed"
    assert (proposed.status_code, reviewed.status_code) == (422, 422)
    assert all(
        not row["proposal"] and not row["graph_draft"]
        for row in history.json()["entries"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reuse", ["task", "fixture", "candidate_repeat", "independent"]
)
async def test_controls_exclude_all_confirmed_tasks_and_inputs(
    database: Database, api_capture: Capture, tmp_path: Path, reuse: str
) -> None:
    saved = await claims(database, tmp_path / "graph.py", "insurance_claim")
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    if reuse == "fixture":
        async with database.transaction() as writer:
            await writer.execute(
                update(run_inputs)
                .where(run_inputs.c.run_id == pairs[4].baseline_run_id[4:])
                .values(params=canonical_bytes({"damage": "fire"}))
            )
    async with client_for(saved.app(api_capture)) as client:
        await assess(client, pairs[0].baseline_run_id, "T1")
        await assess(client, pairs[4].baseline_run_id, "T2")
        if reuse == "task":
            await assess(client, pairs[2].baseline_run_id, "T2")
        if reuse == "candidate_repeat":
            await assess(client, pairs[3].candidate_run_id, "T2")
        if reuse == "independent":
            await assess(client, pairs[2].baseline_run_id, "control")
            await assess(client, pairs[3].candidate_run_id, "control")
        proposal, benchmark, draft, _ = await proposal_commands(
            client, saved, "property"
        )

        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    assert compared.status_code == 200
    expected = 200 if reuse == "independent" else 422
    assert (proposed.status_code, reviewed.status_code) == (expected, expected)


@pytest.mark.asyncio
async def test_latest_corrected_assessment_before_confirmation(
    database: Database, api_capture: Capture, tmp_path: Path
) -> None:
    saved = await claims(
        database, tmp_path / "graph.py", "insurance_claim", outside_sample=True
    )
    clock = AuthorityClock()
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    async with client_for(application(saved, api_capture, clock)) as client:
        await assess(client, pairs[0].baseline_run_id, "T1", "vehicle", key="original")
        await assess(client, pairs[1].baseline_run_id, "T1", "vehicle", key="original")
        clock.moment += timedelta(seconds=1)
        await assess(client, pairs[0].baseline_run_id, "T1")
        await assess(client, pairs[1].baseline_run_id, "T1")
        await assess(client, pairs[4].baseline_run_id, "T2")
        await assess(client, pairs[1].candidate_run_id, "T1")
        await assess(client, pairs[1].candidate_run_id, "T1", key="same")
        proposal, benchmark, draft, view = await proposal_commands(
            client, saved, "property"
        )
        saved.reads.clear()

        proposed = await client.post(path, json=proposal, headers=HEADERS)
        proposal_reads = tuple(saved.reads)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        saved.reads.clear()
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    assert pairs[1].baseline_run_id not in view.sample
    assert proposal_reads == (
        pairs[0].baseline_run_id,
        pairs[1].baseline_run_id,
        pairs[1].candidate_run_id,
    )
    assert len(saved.reads) == len(set(saved.reads)) == 8
    assert compared.status_code == 200
    assert (proposed.status_code, reviewed.status_code) == (200, 200)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["baseline", "candidate"])
@pytest.mark.parametrize("change", ["label", "task", "tied"])
async def test_target_repeat_cannot_use_a_different_assessment(
    database: Database, api_capture: Capture, tmp_path: Path, side: str, change: str
) -> None:
    saved = await claims(
        database,
        tmp_path / "graph.py",
        "insurance_claim",
        outside_sample=change == "tied",
    )
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    repeated = (
        pairs[1].baseline_run_id if side == "baseline" else pairs[1].candidate_run_id
    )
    async with client_for(saved.app(api_capture)) as client:
        await assess(client, pairs[0].baseline_run_id, "T1")
        await assess(client, pairs[4].baseline_run_id, "T2")
        await assess(
            client,
            repeated,
            "other" if change == "task" else "T1",
            "property" if change == "task" else "vehicle",
        )
        if change == "tied":
            await assess(client, repeated, "T1", key="second")
        proposal, benchmark, draft, _ = await proposal_commands(
            client, saved, "property"
        )

        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)

    assert compared.status_code == 200
    assert (proposed.status_code, reviewed.status_code) == (422, 422)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["result", "assessment"])
async def test_replay_rechecks_an_assessed_repeat_outside_the_sample(
    database: Database, api_capture: Capture, tmp_path: Path, change: str
) -> None:
    saved = await claims(
        database, tmp_path / "graph.py", "insurance_claim", outside_sample=True
    )
    clock = AuthorityClock()
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    repeat = pairs[1].baseline_run_id
    async with client_for(application(saved, api_capture, clock)) as client:
        await assess(client, pairs[0].baseline_run_id, "T1")
        await assess(client, repeat, "T1")
        await assess(client, pairs[4].baseline_run_id, "T2")
        proposal, benchmark, draft, view = await proposal_commands(
            client, saved, "property"
        )
        proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        clock.moment += timedelta(seconds=1)
        if change == "result":
            saved.records[repeat].output["desk"] = "vehicle"
        else:
            await assess(client, repeat, "T1", "vehicle", key="updated")

        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        history = await client.get(path, headers=HEADERS)

    assert repeat not in view.sample
    assert proposed.status_code == compared.status_code == 200
    assert reviewed.status_code == 422
    assert all(not row["graph_draft"] for row in history.json()["entries"])
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [14, 15, 16])
async def test_proposal_requires_room_for_both_receipts_before_reserving(
    database: Database, api_capture: Capture, tmp_path: Path, retained: int
) -> None:
    saved = await claims(database, tmp_path / "graph.py", "insurance_claim")
    clock = AuthorityClock()
    pairs = saved.request.cases
    anchor = pairs[0].baseline_run_id
    path = PATH.format(run=anchor)
    async with client_for(application(saved, api_capture, clock)) as client:
        for index in range(retained - 1):
            await assess(client, anchor, "T1", key=f"mark-{index}")
        await assess(client, pairs[4].baseline_run_id, "T2")
        clock.moment += timedelta(seconds=1)
        proposal, benchmark, draft, _ = await proposal_commands(
            client, saved, "property"
        )
        before = await client.get(path, headers=HEADERS)

        proposed = await client.post(path, json=proposal, headers=HEADERS)
        clock.moment += timedelta(seconds=1)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)
    async with database.read_snapshot() as reader:
        keys = tuple(
            await reader.scalars(
                select(run_review.c.request_key).where(
                    run_review.c.run_id == anchor[4:]
                )
            )
        )

    assert len(before.json()["entries"]) == retained
    assert compared.status_code == 200, compared.text
    if retained == 14:
        assert proposed.status_code == reviewed.status_code == 200, reviewed.text
        assert any(key.startswith("!propose.") for key in keys)
    else:
        assert (proposed.status_code, reviewed.status_code) == (422, 422)
        [finding] = proposed.json()["error"]["details"]["errors"]
        assert finding["path"] == ["operation", "cases", 0]
        assert "14 retained entries" in finding["message"]
        assert "proposal" not in keys
        assert all(not key.startswith("!") for key in keys)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "when", ["before_proposal", "before_draft", "at_limit", "unreadable"]
)
async def test_remarks_cannot_hide_an_assessed_target_repeat(
    database: Database, api_capture: Capture, tmp_path: Path, when: str
) -> None:
    saved = await claims(database, tmp_path / "graph.py", "insurance_claim")
    clock = AuthorityClock()
    pairs = saved.request.cases
    path = PATH.format(run=pairs[0].baseline_run_id)
    repeat = pairs[1].candidate_run_id
    repeat_path = PATH.format(run=repeat)
    note = remark(saved, 1, "T1")
    child(note, "operation")["attempt_id"] = saved.records[repeat].attempt_id
    async with client_for(application(saved, api_capture, clock)) as client:
        await assess(client, pairs[0].baseline_run_id, "T1")
        await assess(client, pairs[4].baseline_run_id, "T2")
        proposal, benchmark, draft, _ = await proposal_commands(
            client, saved, "property"
        )
        proposed = None
        if when == "before_draft":
            proposed = await client.post(path, json=proposal, headers=HEADERS)
        await assess(
            client, repeat, "T1", "property" if when == "at_limit" else "vehicle"
        )
        clock.moment += timedelta(seconds=1)
        for index in range(15 if when == "at_limit" else 16):
            added = await client.post(
                repeat_path, json=note | {"key": f"note-{index}"}, headers=HEADERS
            )
            assert added.status_code == 200, added.text
        if when == "unreadable":
            async with database.transaction() as writer:
                await writer.execute(
                    update(run_review)
                    .where(
                        run_review.c.run_id == repeat[4:],
                        run_review.c.request_key == "note-1",
                    )
                    .values(document="é" * 32769)
                )

        if proposed is None:
            proposed = await client.post(path, json=proposal, headers=HEADERS)
        compared = await client.post(path, json=benchmark, headers=HEADERS)
        reviewed = await client.post(path, json=draft, headers=REVIEW_HEADERS)
        history = await client.get(repeat_path, headers=HEADERS)

    assert len(history.json()["entries"]) == (15 if when == "unreadable" else 16)
    assert compared.status_code == 200, compared.text
    assert proposed.status_code == (
        422 if when in ("before_proposal", "unreadable") else 200
    )
    assert reviewed.status_code == (200 if when == "at_limit" else 422)
    if when != "at_limit":
        refusal = reviewed if when == "before_draft" else proposed
        [finding] = refusal.json()["error"]["details"]["errors"]
        assert finding["path"] == ["operation", "cases", 0]
        assert "16 retained entries" in finding["message"]
        assert repeat not in refusal.text
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", ["property", "vehicle"])
async def test_follow_up_excludes_matrix_sources_on_the_pinned_version(
    database: Database, api_capture: Capture, tmp_path: Path, expected: str
) -> None:
    saved = await claims(database, tmp_path / "graph.py", "insurance_claim")
    pairs = saved.request.cases
    original = pairs[0].baseline_run_id
    path = PATH.format(run=original)
    anchor = pairs[0].candidate_run_id
    recording = pairs[1].candidate_run_id
    current = PATH.format(run=anchor)
    async with client_for(saved.app(api_capture)) as client:
        await assess(client, original, "T1")
        await pin_candidate(database)
        example = curate(
            await client.post(current, json=DRAFT, headers=HEADERS), "property"
        )
        operation = {
            "action": "matrix_preview",
            "mode": "recorded",
            "plain": True,
            "cases": [example.model_dump(mode="json")],
            "variants": [
                {
                    "variant_id": "current",
                    "version_id": example.version_id,
                    "recordings": [recording],
                }
            ],
        }
        preview = await client.post(
            current, json={"key": "plan", "operation": operation}, headers=HEADERS
        )
        assert preview.status_code == 200, preview.text
        matrix = await client.post(
            current,
            json={
                "key": "compare",
                "operation": {
                    **operation,
                    "action": "matrix_run",
                    "accept_unknown_or_over": True,
                    "plan_digest": preview.json()["entry"]["matrix"]["plan_digest"],
                },
            },
            headers=HEADERS,
        )
        assert matrix.status_code == 200, matrix.text
        assert recording in matrix.json()["entry"]["sources"]

        await assess(client, recording, "relabelled", expected)
        reused = await client.get(path, headers=HEADERS)
        await assess(client, pairs[5].candidate_run_id, "fresh")
        independent = await client.get(path, headers=HEADERS)

    assert reused.json()["causes"][0]["follow_up"]["status"] == "no_observations"
    effect = independent.json()["causes"][0]["follow_up"]
    assert effect["status"] == "not_seen"
    assert effect["checked"] == 1
    assert database.units_in_flight() == 0

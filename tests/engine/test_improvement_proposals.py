from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from kora.db.reads import GraphVersionRow
from kora.engine.eval_benchmark import compare
from kora.engine.eval_causes import CauseReview, recurring_causes
from kora.engine.graph_output_inventory import build_graph_output_inventory
from kora.engine.graph_output_values import saved_array
from kora.engine.graph_types import build_graph_type_contracts
from kora.engine.graph_version_identity import (
    CheckedGraphVersionIdentity,
    GraphVersionIdentityLimits,
    GraphVersionPin,
    PreparedGraphVersionIdentity,
    graph_version_read_hash_bytes,
    prepare_graph_version_identity,
    read_graph_version_identity,
)
from kora.engine.improvement_proposals import (
    QUOTE,
    QUOTE_LENGTH,
    SKILL,
    WAIT,
    check_graph_edit,
)
from kora.graph import CompiledGraph, compile_graph
from kora.ir.graph_json import TextBudget, render_object
from kora.ir.json import JsonObject, parse_json_object
from kora.protocols.improvement import GraphEdit
from tests.db.seed import START
from tests.engine.eval_support import example, plan_for, trials_for
from tests.engine.graph_output_cases import child
from tests.engine.test_eval_causes import group_for, observation
from tests.support.output_bindings import publication_binding

LIMITS = GraphVersionIdentityLimits(262144, graph_version_read_hash_bytes(262144))


def graphs(edit: GraphEdit = QUOTE) -> tuple[JsonObject, JsonObject]:
    root = Path(__file__).resolve().parents[2] / "examples"
    example_path = "flaky-test" if edit == WAIT else "ci-decision"
    graph = compile_graph(root / example_path / "graph.py")
    assert isinstance(graph, CompiledGraph)
    original = parse_json_object(graph.document)
    step = "propose" if edit == WAIT else "triage"
    config = child(original, "graph", "nodes", step, "config")
    if edit == SKILL:
        config["skills"] = [SKILL.value, "skills/current/SKILL.md"]
    revised = deepcopy(original)
    child(revised, "meta")["source_digest"] = "sha256:" + "a" * 64
    after = child(revised, "graph", "nodes", step, "config")
    if edit == WAIT:
        action = child(after, "output_schema", "properties", "action")
        del action["enum"]
        action["const"] = "wait_for_update"
    elif edit == QUOTE_LENGTH:
        child(after, "output_schema", "properties", "quote")["minLength"] = 2
    elif edit == SKILL:
        after["skills"] = ["skills/current/SKILL.md"]
    else:
        after["prompt"] = str(config["prompt"]) + "\n" + edit.value
    return original, revised


def prepare(raw: JsonObject) -> PreparedGraphVersionIdentity:
    text = render_object(raw, TextBudget(262144))
    types = saved_array(build_graph_type_contracts(text, max_encoded_bytes=262144))
    outputs = build_graph_output_inventory(
        text, types, binding=publication_binding(), max_encoded_bytes=1024 * 1024
    )
    assert isinstance(outputs, str)
    return prepare_graph_version_identity(
        raw, {"type_contracts": types, "outputs": saved_array(outputs)}, limits=LIMITS
    )


def checked(raw: JsonObject, version: str) -> CheckedGraphVersionIdentity:
    prepared = prepare(raw)
    digests = prepared.digests
    row = GraphVersionRow(
        version,
        "graph",
        1,
        prepared.values.ir,
        digests.ir_digest,
        "a" * 64,
        prepared.values.execution_contract,
        1,
        digests.execution_contract_digest,
        digests.deployment_digest,
        {},
        {},
        "owner",
        START,
        "active",
    )
    pin = GraphVersionPin("graph", version, digests.execution_contract_digest)
    return read_graph_version_identity(row, pin, limits=LIMITS)


@pytest.mark.parametrize("edit", [QUOTE, WAIT, SKILL, QUOTE_LENGTH])
def test_exact_bounded_graph_change(edit: GraphEdit) -> None:
    before, after = graphs(edit)
    task, step = (
        ("flaky_test", "propose") if edit == WAIT else ("ci_decision", "triage")
    )
    baseline, candidate = checked(before, "v1"), checked(after, "v2")

    check_graph_edit(baseline, candidate, task, step, edit)

    assert baseline.ir_digest != candidate.ir_digest
    assert baseline.values.ir == before


@pytest.mark.parametrize(
    "change",
    [
        {"skills": ["other/SKILL.md"]},
        {"mcp": True},
        {"permission_mode": "bypass"},
        {"workspace": {"repo": "unapproved"}},
        {"prompt": "Use new tools"},
    ],
)
def test_candidate_cannot_expand_its_edit(change: JsonObject) -> None:
    before, after = graphs()
    child(after, "graph", "nodes", "triage", "config").update(change)
    baseline, candidate = checked(before, "v1"), checked(after, "v2")

    with pytest.raises(ValueError, match="beyond") as error:
        check_graph_edit(baseline, candidate, "ci_decision", "triage", QUOTE)

    assert "approved graph edit" in str(error.value)


def test_retries_and_improvement_pr_are_not_independent_tasks() -> None:
    attempts = tuple(observation(1, 1, n) for n in (1, 2, 3))
    graph_pr = observation(2, 2, 4).model_copy(update={"origin": "graph_pr"})

    automatic = recurring_causes((*attempts, graph_pr))
    manual = recurring_causes((*attempts, graph_pr), min_tasks=1)

    assert not automatic
    assert (manual[0].tasks, manual[0].attempts) == (1, 3)


def test_each_target_repeat_must_reproduce_and_controls_cannot_be_relabelled() -> None:
    review = CauseReview(group_for(), "confirmed", "owner")
    target, control = example(), example(3)
    plan = plan_for(target, control, repeats=2)
    proof = review.for_graph_change(target, (control,), plan.checker_sha256)
    rows = tuple(
        row.model_copy(update={"hard_check": "fail"})
        if row.inputs.variant == plan.current
        and row.inputs.case_id == target.case_id
        and row.inputs.repeat == 1
        else row
        for row in trials_for(plan)
    )
    duplicate = control.model_copy(update={"conditions": target.conditions})

    report = compare(plan, rows)
    with pytest.raises(ValidationError) as refused:
        review.for_graph_change(target, (duplicate,), plan.checker_sha256)

    assert not proof.ready_for_review(report, "B")
    assert "independent" in str(refused.value)


def test_configurable_threshold_and_manual_escalation_are_distinct() -> None:
    group = group_for()
    (single,) = recurring_causes((observation(1, 1, 1),), min_tasks=1)

    repeated = group.qualifies(2, None)
    higher = group.qualifies(3, None)
    severe = single.qualifies(3, "critical_failure")

    assert repeated
    assert not higher
    assert severe
    assert not single.qualifies(2, None)
    assert not group.qualifies(3, "critical_failure")

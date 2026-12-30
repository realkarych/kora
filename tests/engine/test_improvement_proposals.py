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
    INSTRUCTION,
    QUOTE,
    QUOTE_LENGTH,
    SKILL,
    WAIT,
    check_graph_edit,
)
from kora.graph import CompiledGraph, compile_graph
from kora.ir.graph_json import TextBudget, render_object
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.review import ReviewRule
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


def checked(
    raw: JsonObject, version: str, *, graph_id: str = "graph"
) -> CheckedGraphVersionIdentity:
    prepared = prepare(raw)
    digests = prepared.digests
    row = GraphVersionRow(
        version,
        graph_id,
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
    pin = GraphVersionPin(graph_id, version, digests.execution_contract_digest)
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


@pytest.mark.parametrize("edit", [QUOTE, WAIT])
def test_built_in_changes_survive_a_graph_rename(edit: GraphEdit) -> None:
    before, after = graphs(edit)
    task, step = (
        ("flaky_test", "propose") if edit == WAIT else ("ci_decision", "triage")
    )
    for raw in (before, after):
        child(raw, "graph")["id"] = "incident_response"
    baseline, candidate = checked(before, "v1"), checked(after, "v2")

    verified = check_graph_edit(baseline, candidate, task, step, edit)

    assert verified == edit


@pytest.fixture(scope="module")
def declared_rule() -> tuple[JsonObject, JsonObject, ReviewRule]:
    before, after = graphs()
    rule = ReviewRule(
        kind="field_equals.v1",
        task="ci_decision",
        step="triage",
        field="next_action",
        outcomes=("inspect_test", "inspect_runner", "get_upstream_log"),
        refusals=(),
        baseline="inspect_test",
    )
    for raw in (before, after):
        child(raw, "graph")["review"] = rule.model_dump(mode="json")
    return before, after, rule


@pytest.mark.parametrize(
    "change",
    [
        {"prompt": "Replacement"},
        {"permission_mode": "bypass"},
        {"workspace": {"repo": "changed"}},
        {"mcp": True},
        {"skills": ["skills/other/SKILL.md"]},
        {"sandbox": "full_access"},
        {"system_prompt_append": "Override"},
        {"model": "other"},
    ],
)
def test_declared_rule_rejects_changes_beyond_one_append(
    declared_rule: tuple[JsonObject, JsonObject, ReviewRule], change: JsonObject
) -> None:
    before, after, rule = deepcopy(declared_rule)
    child(after, "graph", "nodes", "triage", "config").update(change)
    baseline, candidate = checked(before, "v1"), checked(after, "v2")

    with pytest.raises(ValueError, match="prompt append|beyond") as error:
        check_graph_edit(baseline, candidate, rule, "triage", INSTRUCTION)

    assert str(error.value) in (
        "expected a prompt append",
        "candidate differs beyond the approved graph edit",
    )


@pytest.mark.parametrize(
    "line",
    ["", "  ", "one\ntwo", "{{data}}", "{resource_root}", "я" * 257, "inspect_test"],
)
def test_instruction_is_one_new_bounded_literal(
    declared_rule: tuple[JsonObject, JsonObject, ReviewRule], line: str
) -> None:
    before, after, rule = deepcopy(declared_rule)
    prompt = child(before, "graph", "nodes", "triage", "config")["prompt"]
    child(after, "graph", "nodes", "triage", "config")["prompt"] = f"{prompt}\n{line}"
    baseline, candidate = checked(before, "v1"), checked(after, "v2")

    with pytest.raises(ValueError, match="literal") as error:
        check_graph_edit(baseline, candidate, rule, "triage", INSTRUCTION)

    assert "instruction" in str(error.value)


def test_named_custom_rule_cannot_take_a_legacy_edit_or_change_the_checker(
    declared_rule: tuple[JsonObject, JsonObject, ReviewRule],
) -> None:
    before, after, rule = deepcopy(declared_rule)
    baseline, candidate = checked(before, "v1"), checked(after, "v2")
    child(after, "graph", "review")["baseline"] = "inspect_runner"
    changed = checked(after, "v2")

    with pytest.raises(ValueError, match="unapproved") as legacy:
        check_graph_edit(baseline, candidate, rule.task, rule.step, QUOTE)
    with pytest.raises(ValueError, match="unexpected") as mismatch:
        check_graph_edit(baseline, changed, rule, rule.step, INSTRUCTION)

    assert "graph comparison" in str(legacy.value)
    assert "review rule" in str(mismatch.value)


@pytest.mark.parametrize(("graph_id", "version"), [("other", "v2"), ("graph", "v1")])
def test_proposal_requires_two_versions_of_the_same_graph(
    declared_rule: tuple[JsonObject, JsonObject, ReviewRule],
    graph_id: str,
    version: str,
) -> None:
    before, after, rule = deepcopy(declared_rule)
    baseline, candidate = (
        checked(before, "v1"),
        checked(after, version, graph_id=graph_id),
    )

    with pytest.raises(ValueError, match="unapproved") as error:
        check_graph_edit(baseline, candidate, rule, rule.step, INSTRUCTION)

    assert "graph comparison" in str(error.value)

from copy import deepcopy
from hashlib import sha256

from pydantic import MISSING

from kora.engine.graph_output_inventory import read_graph_output_inventory
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_version_identity import CheckedGraphVersionIdentity
from kora.ir.document import GraphDocument
from kora.ir.first_slice_configuration import review_field
from kora.ir.json import JsonObject
from kora.ir.review import ReviewRule
from kora.ir.text import PLACEHOLDERS, fits_utf8
from kora.ir.topology import AgentNode, Graph
from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.improvement import ChangeKind, GraphEdit

QUOTE = GraphEdit(
    kind="prompt_revision",
    rule="revise_quote_prompt",
    field="prompt",
    operation="append",
    value="Copy a nonblank literal passage from the log supporting the chosen action.",
)
ASSERTION = GraphEdit(
    kind="prompt_revision",
    rule="prefer_explicit_assertion",
    field="prompt",
    operation="append",
    value="Prefer an explicit assertion failure over a generic FAILED marker.",
)
SKILL = GraphEdit(
    kind="skill_revision",
    rule="retire_legacy_triage_skill",
    field="skills",
    operation="remove",
    value="skills/legacy-triage/SKILL.md",
)
WAIT = GraphEdit(
    kind="schema_narrowing",
    rule="require_wait_for_update",
    field="output_schema.properties.action",
    operation="require",
    value="wait_for_update",
)
QUOTE_LENGTH = GraphEdit(
    kind="evaluator_rule_update",
    rule="require_quote_context",
    field="output_schema.properties.quote.minLength",
    operation="require",
    value="2",
)
INSTRUCTION = GraphEdit(
    kind="prompt_revision",
    rule="append_review_instruction",
    field="prompt",
    operation="append",
    value="candidate_instruction_sha256",
)
RULES = {
    ("ci_decision", "weak_quote"): (QUOTE, QUOTE_LENGTH),
    ("ci_decision", "wrong_action"): (ASSERTION, SKILL),
    ("flaky_test", "fixed_delay"): (WAIT,),
}


def editable_agent(graph: Graph, step: str) -> bool:
    node = graph.nodes.get(step)
    return (
        len(graph.nodes) == 1
        and isinstance(node, AgentNode)
        and (
            graph.review is MISSING
            or graph.review.step == step
            and review_field(node, graph.review.field)
        )
    )


def allowed_edits(
    rule: str | ReviewRule, step: str, reason: str
) -> tuple[GraphEdit, ...]:
    if isinstance(rule, ReviewRule):
        return (INSTRUCTION,) if rule.step == step and reason == "wrong_action" else ()
    return RULES.get((rule, reason), ())


def choose_edit(
    rule: str | ReviewRule, step: str, reason: str, kind: ChangeKind | None
) -> GraphEdit:
    if isinstance(rule, ReviewRule) and kind is None:
        raise ValueError("custom improvements require an explicit proposal")
    for edit in allowed_edits(rule, step, reason):
        if kind is None or edit.kind == kind:
            return edit
    raise ValueError("no checked graph change for this cause")


def improvement_id(task_class: str, version: str, step: str, reason: str) -> str:
    return sha256("\n".join((task_class, version, step, reason)).encode()).hexdigest()


def _apply(config: JsonObject, edit: GraphEdit) -> None:
    if edit in (QUOTE, ASSERTION):
        prompt = config.get("prompt")
        if not isinstance(prompt, str) or edit.value in prompt:
            raise ValueError("expected the original prompt")
        config["prompt"] = prompt + "\n" + edit.value
    elif edit == SKILL:
        skills = config.get("skills")
        if not isinstance(skills, list) or skills.count(edit.value) != 1:
            raise ValueError("expected the obsolete skill")
        skills.remove(edit.value)
    elif edit == WAIT:
        action = object_at(config, ["output_schema", "properties", "action"])
        if action.get("enum") != ["sleep", "wait_for_update"] or "const" in action:
            raise ValueError("expected the original action choices")
        del action["enum"]
        action["const"] = edit.value
    elif edit == QUOTE_LENGTH:
        quote = object_at(config, ["output_schema", "properties", "quote"])
        if quote.get("type") != "string" or quote.get("minLength") != 1:
            raise ValueError("expected the original quote rule")
        quote["minLength"] = 2
    else:
        raise ValueError("unapproved graph change")


def _instruction(config: JsonObject, candidate: JsonObject) -> GraphEdit:
    prompt = config.get("prompt")
    revised = candidate.get("prompt")
    if (
        not isinstance(prompt, str)
        or not isinstance(revised, str)
        or not revised.startswith(prompt + "\n")
    ):
        raise ValueError("expected a prompt append")
    line = revised[len(prompt) + 1 :]
    if (
        not line
        or line != line.strip()
        or not line.isprintable()
        or not fits_utf8(line, 512)
        or line in prompt
        or any(marker in line for marker in PLACEHOLDERS)
    ):
        raise ValueError("expected a new literal instruction")
    config["prompt"] = revised
    return GraphEdit.model_validate(
        INSTRUCTION.model_dump() | {"value": sha256(line.encode()).hexdigest()}
    )


def check_graph_edit(
    baseline: CheckedGraphVersionIdentity,
    candidate: CheckedGraphVersionIdentity,
    rule: str | ReviewRule,
    step: str,
    edit: GraphEdit,
) -> GraphEdit:
    if (
        baseline.pin.graph_id != candidate.pin.graph_id
        or baseline.pin.version_id == candidate.pin.version_id
    ):
        raise ValueError("unapproved graph comparison")
    original = deepcopy(baseline.values.ir)
    revised = candidate.values.ir
    for document in (original, revised):
        graph = GraphDocument.model_validate(document).graph
        if not editable_agent(graph, step):
            raise ValueError("expected a single matching agent")
        if isinstance(rule, ReviewRule):
            if graph.review != rule or edit != INSTRUCTION:
                raise ValueError("unexpected review rule or edit")
        elif graph.review is not MISSING or not any(
            name == rule and edit in edits for (name, _), edits in RULES.items()
        ):
            raise ValueError("unapproved graph comparison")
    path = ["graph", "nodes", step, "config"]
    config = object_at(original, path)
    if edit == INSTRUCTION:
        edit = _instruction(config, object_at(revised, path))
    else:
        _apply(config, edit)
    source = object_at(revised, ["meta"]).get("source_digest")
    meta = object_at(original, ["meta"])
    if not source or not meta.get("source_digest") or source == meta["source_digest"]:
        raise ValueError("expected distinct source revisions")
    meta["source_digest"] = source
    if canonical_bytes(original) != canonical_bytes(revised):
        raise ValueError("candidate differs beyond the approved graph edit")
    contracts: list[bytes] = []
    for version in (baseline, candidate):
        contract = dict(version.values.execution_contract)
        if edit in (WAIT, QUOTE_LENGTH):
            outputs = read_graph_output_inventory(
                version.canonical_ir,
                contract.get("type_contracts"),
                contract.pop("outputs", None),
                max_encoded_bytes=1024 * 1024,
            )
            if not isinstance(outputs, str):
                raise ValueError("unverified graph output contract")
        contracts.append(canonical_bytes(contract))
    if contracts[0] != contracts[1]:
        raise ValueError("unexpected execution contract change")
    return edit

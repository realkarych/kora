from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
from typing import cast

from kora.db.dependency_reads import BodyIteration
from kora.db.first_claim_basis import FirstClaimBasis
from kora.db.run_input_reads import RunInputBinding, RunInputField
from kora.engine.attempt_publication import BranchGate, PublishedInput
from kora.engine.deadline_records import duration_us
from kora.engine.graph_execution_contract import CheckedExecutionContract
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_retry_policies import INTERPRETATION, PERSONAL_RETRIES
from kora.engine.graph_types import read_document, read_document_object
from kora.engine.locks import COMPONENT
from kora.engine.readiness import (
    ExportSource,
    ReadinessInput,
    branch_groups,
    branch_sources,
    branch_targets,
    mapped_controls,
)
from kora.engine.run_input_reads import ReadRunInput
from kora.engine.run_input_values import encode_run_input_value
from kora.engine.start_records import MAX_PARAMS_BYTES
from kora.engine.team_execution import AGENT_FIELDS, TeamExecution
from kora.ir.config import BranchConfig
from kora.ir.cost import PriceRevision
from kora.ir.graph_json import (
    TextBudget,
    integer_value,
    render_object,
    scalar_text,
)
from kora.ir.json import JsonObject, JsonValue
from kora.ir.personal_dag import mapped_nodes, personal_extension
from kora.ir.personal_extensions import PersonalExtension
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import raise_safe
from kora.protocols.worker_claim_policy import prepare_node_policy
from kora.protocols.worker_claim_wire import (
    MAX_IMMUTABLE_BYTES,
    ClaimPartition,
    ClaimWireRejected,
    PreparedClaimPart,
    prepare_claim_part,
)

PREPARED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.claim_material.prepared",
        COMPONENT,
        Level.DEBUG,
        "claim material prepared",
        {"prepared": FieldKind.BOOLEAN},
    )
)


@dataclass(frozen=True, slots=True, repr=False)
class ClaimRuntimeSelection:
    runtime: str
    vcs: str
    default_stall_after: timedelta


@dataclass(frozen=True, slots=True, repr=False)
class ClaimMaterialIdentity:
    binding: RunInputBinding
    node_name: str
    contract_digest: str
    params_digest: str
    inputs_digest: str
    price_digest: str


@dataclass(frozen=True, slots=True, repr=False)
class PreparedClaimMaterial:
    identity: ClaimMaterialIdentity
    immutable: PreparedClaimPart
    node_policy: bytes
    attempt_timeout: str | None
    run_timeout: str | None
    configured_stall_us: int | None
    published_inputs: tuple[PublishedInput, ...]
    gates: tuple[BranchGate, ...] = ()
    body_timeout: str | None = None
    extension: PersonalExtension | None = None


@dataclass(frozen=True, slots=True, repr=False)
class SelectedClaimNode:
    context: JsonObject
    config: JsonObject
    limits: JsonObject
    runtime: JsonObject
    input_names: tuple[str, ...]
    outputs: list[JsonObject]
    resources: list[JsonValue]
    secret_aliases: JsonObject
    published_inputs: tuple[PublishedInput, ...]
    gates: tuple[BranchGate, ...] = ()
    body_timeout: str | None = None


RuntimeSelector = (
    ClaimRuntimeSelection | Callable[[SelectedClaimNode], ClaimRuntimeSelection]
)


def _published_inputs(
    declared: JsonObject,
    bindings: JsonObject,
    graph: JsonObject,
    outputs: list[JsonObject],
    prefix: list[str],
) -> tuple[PublishedInput, ...]:
    nodes = object_at(graph, ["nodes"])
    result: list[PublishedInput] = []
    for name, value in declared.items():
        entry = cast(JsonObject, value)
        if entry.get("from") == "$params":
            continue
        binding = bindings.get(name)
        if not isinstance(binding, dict) or not isinstance(
            source := binding.get("source"), dict
        ):
            raise ClaimWireRejected()
        if source.get("kind") == "absent" and entry.get("optional") is True:
            continue
        version = source.get("artifact_version_id")
        producer, output, kind = (
            entry.get("from"),
            entry.get("output"),
            entry.get("type"),
        )
        if (
            source.get("kind") != "artifact"
            or not isinstance(version, str)
            or not isinstance(producer, str)
            or not isinstance(output, str)
            or not isinstance(kind, str)
        ):
            raise ClaimWireRejected()
        path = [*prefix, "nodes", producer, "outputs", output]
        contract = next((item for item in outputs if item["path"] == path), None)
        if contract is None or not isinstance(
            digest := contract["contract_digest"], str
        ):
            raise ClaimWireRejected()
        declaration = object_at(nodes, [producer])
        producer_kind = cast(str, declaration["kind"])
        export = None
        if producer_kind == "subgraph":
            body = cast(str, object_at(declaration, ["config"])["body"])
            definition = object_at(graph, ["subgraphs", body])
            ref = object_at(definition, ["outputs", output])
            child = cast(str, ref["from"])
            export = ExportSource(
                child,
                cast(str, object_at(definition, ["nodes", child])["kind"]),
                cast(str, ref["output"]),
            )
        result.append(
            PublishedInput(
                producer,
                producer_kind,
                output,
                kind,
                version,
                digest,
                len(prefix) > 1 and declaration.get("attempt_invariant") is True,
                export,
            )
        )
    return tuple(result)


def claim_scope(
    graph: JsonObject, body: BodyIteration | None
) -> tuple[JsonObject, list[str]]:
    if body is None:
        return graph, ["graph"]
    wrapper = cast(JsonObject, graph["nodes"]).get(body.wrapper)
    if (
        not isinstance(wrapper, dict)
        or wrapper.get("kind") != "subgraph"
        or not body.valid()
    ):
        raise ClaimWireRejected()
    name = cast(str, cast(JsonObject, wrapper["config"])["body"])
    stored = cast(JsonObject, graph.get("subgraphs", {})).get(name)
    if not isinstance(stored, dict) or "retry" in wrapper or "limits" in wrapper:
        raise ClaimWireRejected()
    retry = cast(JsonObject, stored.get("retry", {}))
    if body.number > cast(int, retry.get("max_attempts", 1)):
        raise ClaimWireRejected()
    return stored, ["graph", "subgraphs", name]


def select_claim_node(
    checked: CheckedExecutionContract,
    node_name: str,
    bindings: JsonObject,
    body: BodyIteration | None = None,
) -> SelectedClaimNode:
    raw = read_document_object(
        checked.canonical_ir, TextBudget(len(checked.canonical_ir))
    )
    saved = read_document_object(
        checked.canonical_contract, TextBudget(len(checked.canonical_contract))
    )
    graph = cast(JsonObject, raw["graph"])
    graph, prefix = claim_scope(graph, body)
    if body is not None:
        if not body.owns(node_name):
            raise ClaimWireRejected()
        node_name = node_name.rpartition(".")[2]
    nodes = cast(JsonObject, graph["nodes"])
    selected = nodes.get(node_name)
    if not isinstance(selected, dict) or selected["kind"] not in ("agent", "command"):
        raise ClaimWireRejected()
    if body and body.number > 1 and selected.get("attempt_invariant") is True:
        raise ClaimWireRejected()
    config = cast(JsonObject, selected["config"])
    runtime = cast(JsonObject, raw["runtime"])
    path = [*prefix, "nodes", node_name]
    all_outputs = cast(list[JsonObject], saved["outputs"])
    outputs = [
        entry
        for entry in all_outputs
        if cast(list[str], entry["path"])[: len(path)] == path
        and len(cast(list[str], entry["path"])) == len(path) + 2
    ]
    declared_outputs = cast(JsonObject, selected["outputs"])
    by_name = {cast(list[str], entry["path"])[-1]: entry for entry in outputs}
    if by_name.keys() != declared_outputs.keys():
        raise ClaimWireRejected()
    commands = cast(JsonObject, saved["command_resources"])
    resources: list[JsonValue] = []
    if selected["kind"] == "command":
        manifests = [
            entry
            for entry in cast(list[JsonObject], commands["commands"])
            if entry["path"] == path
        ]
        if len(manifests) != 1:
            raise ClaimWireRejected()
        resources = cast(list[JsonValue], manifests[0]["resources"])
    retry = cast(JsonObject, saved["retry_policies"])
    owner = (
        retry
        if body is None
        else cast(JsonObject, cast(JsonObject, retry["subgraphs"])[prefix[-1]])
    )
    policies = cast(JsonObject, owner["nodes"])
    selected_retry = cast(JsonObject, policies[node_name])
    context: JsonObject = {
        "version": 1,
        "kind": selected["kind"],
        "graph_version_id": checked.scope.version_id,
        "execution_contract_digest": checked.pin.execution_contract_digest,
        "execution_semantics": saved["semantics"],
        "runtime": config.get("runtime", runtime["runtime"]),
        "vcs": config.get("vcs", runtime["vcs"]),
        "protected_paths": [
            *cast(list[JsonValue], runtime.get("protected_paths", [])),
            *cast(list[JsonValue], selected.get("protected_paths", [])),
        ],
        "retry_policy": {
            "interpretation": PERSONAL_RETRIES
            if retry["interpretation"] == PERSONAL_RETRIES
            else INTERPRETATION,
            **selected_retry,
        },
    }
    declared_inputs = cast(JsonObject, selected.get("inputs", {}))
    gates: list[BranchGate] = []
    targets = [node_name]
    definition = None
    if body is None and "__" in node_name:
        wrapper, _, _ = node_name.rpartition("__")
        if wrapper in nodes:
            definition = read_document(
                checked.canonical_ir, TextBudget(len(checked.canonical_ir))
            ).graph
            controls = mapped_controls(definition, mapped_nodes(definition))
            targets.extend(controls.get(node_name, ()))
    dependencies = (
        (target, owner)
        for target in targets
        for owner in cast(
            list[str], cast(JsonObject, nodes[target]).get("depends_on", [])
        )
    )
    for gate_target, dependency in dependencies:
        owner = nodes.get(dependency)
        if not isinstance(owner, dict):
            raise ClaimWireRejected()
        if owner.get("kind") == "branch":
            owner_config = BranchConfig.model_validate(owner.get("config"))
            if gate_target not in branch_targets(
                owner_config, ordinary=body is not None
            ):
                continue
            inputs = owner.get("inputs")
            if (
                any(gate.target == gate_target for gate in gates)
                or not isinstance(inputs, dict)
                or not inputs
                or (body and len(inputs) != 1)
            ):
                raise ClaimWireRejected()
            key = next(iter(inputs))
            branch_input = None
            if body:
                entry = cast(JsonObject, inputs[key])
                source = cast(str, entry["from"])
                producer = cast(JsonObject, nodes[source])
                branch_input = (
                    source,
                    cast(str, producer["kind"]),
                    cast(str, entry["output"]),
                    producer.get("attempt_invariant") is True,
                )
            sources: tuple[ReadinessInput, ...] = ()
            simple = (
                gate_target == node_name
                and len(inputs) == len(declared_inputs) == 1
                and len(branch_groups(owner_config)) == 2
                and all(len(group) == 1 for group in branch_groups(owner_config))
                and next(iter(declared_inputs.values())) == inputs[key]
            )
            if body is None and not simple:
                if definition is None:
                    definition = read_document(
                        checked.canonical_ir, TextBudget(len(checked.canonical_ir))
                    ).graph
                sources = branch_sources(definition, dependency)
            gates.append(
                BranchGate(
                    dependency,
                    gate_target,
                    key,
                    branch_input,
                    sources,
                    branch_groups(owner_config) if sources else (),
                )
            )
    return SelectedClaimNode(
        context,
        config,
        cast(JsonObject, selected.get("limits", {})),
        runtime,
        tuple(declared_inputs),
        [by_name[name] for name in declared_outputs],
        resources,
        cast(JsonObject, cast(JsonObject, raw.get("secrets", {})).get("aliases", {})),
        _published_inputs(declared_inputs, bindings, graph, all_outputs, prefix),
        tuple(gates),
        cast(str | None, cast(JsonObject, graph.get("limits", {})).get("timeout"))
        if body
        else None,
    )


def _claim_limits(
    node: SelectedClaimNode,
    selection: ClaimRuntimeSelection,
    basis: FirstClaimBasis | None,
) -> tuple[JsonObject, int | None]:
    if (
        node.context["runtime"] != selection.runtime
        or node.context["vcs"] != selection.vcs
        or (basis is None and selection.default_stall_after <= timedelta(0))
    ):
        raise ClaimWireRejected()
    duration = node.limits.get("stall_after", node.runtime.get("stall_after"))
    if basis is None:
        configured = (
            duration_us(selection.default_stall_after) if duration is None else None
        )
    else:
        configured = basis.configured_stall_us
        if (duration is None) != (configured is not None) or (
            basis.renderer_behavior_sha256 is not None
            and (basis.harness_selection_id is not None)
            != (node.context["kind"] == "agent")
        ):
            raise ClaimWireRejected()
    if configured is not None:
        microseconds = configured
    else:
        duration = cast(str, duration)
        unit = "ms" if duration.endswith("ms") else duration[-1]
        scale = {
            "ms": 1_000,
            "s": 1_000_000,
            "m": 60_000_000,
            "h": 3_600_000_000,
            "d": 86_400_000_000,
        }[unit]
        microseconds = integer_value(duration[: -len(unit)]) * scale
    return {
        **{name: value for name, value in node.limits.items() if name != "stall_after"},
        "stall_after_us": scalar_text(microseconds, TextBudget(MAX_IMMUTABLE_BYTES)),
    }, configured


def _prepare(
    checked: CheckedExecutionContract,
    params: ReadRunInput,
    node_name: str,
    input_bindings: JsonObject,
    price: PriceRevision,
    selection: RuntimeSelector,
    basis: FirstClaimBasis | None,
    team: TeamExecution | None,
    body: BodyIteration | None,
) -> PreparedClaimMaterial:
    scope = checked.scope
    binding = params.binding
    if (
        params.field is not RunInputField.PARAMS
        or (binding.namespace_id, binding.graph_id, binding.version_id)
        != (scope.namespace_id, scope.graph_id, scope.version_id)
        or price.namespace_id not in (None, scope.namespace_id)
    ):
        raise ClaimWireRejected()
    if body is not None and team is not None and not team.local_team:
        raise ClaimWireRejected()
    node = select_claim_node(checked, node_name, input_bindings, body)
    selected_runtime = selection(node) if callable(selection) else selection
    if team is not None and team.local_team:
        if (
            team.confirmed() is not True
            or node.context["kind"] not in ("agent", "command")
            or (
                node.context["kind"] == "agent"
                and node.config.get("harness") != team.harness
            )
            or node.context["runtime"] != team.runtime
            or selected_runtime.runtime != team.runtime
            or node.secret_aliases
            or node.resources
            or "tool_policy" in node.config
        ):
            raise ClaimWireRejected()
    elif team is not None:
        if (
            team.confirmed() is not True
            or node.context["kind"] != "agent"
            or node.config.get("harness") != team.harness
            or node.context["runtime"] != team.runtime
            or selected_runtime.runtime != team.runtime
            or node.config.keys() - AGENT_FIELDS
            or node.secret_aliases
            or node.resources
        ):
            raise ClaimWireRejected()
        policy_value = node.config.get("tool_policy", {})
        if not isinstance(policy_value, dict):
            raise ClaimWireRejected()
        denied = policy_value.get("deny", [])
        if not isinstance(denied, list):
            raise ClaimWireRejected()
        if "*" not in denied:
            node.config["tool_policy"] = {**policy_value, "deny": [*denied, "*"]}
    if input_bindings.keys() != set(node.input_names):
        raise ClaimWireRejected()
    params_bytes = encode_run_input_value(params.value, max_bytes=MAX_PARAMS_BYTES)
    inputs_text = render_object(
        input_bindings, TextBudget(MAX_IMMUTABLE_BYTES, ascii_only=False)
    )
    price_value = price.model_dump(mode="json")
    price_text = render_object(
        price_value, TextBudget(PriceRevision.byte_limit, ascii_only=False)
    )
    limits, configured_stall_us = _claim_limits(node, selected_runtime, basis)
    immutable = prepare_claim_part(
        ClaimPartition.IMMUTABLE,
        {
            "params": params.value,
            "resolved_config": node.config,
            "execution_context": node.context,
            "input_bindings": input_bindings,
            "output_contract": node.outputs,
            "limits": limits,
            "secret_aliases": node.secret_aliases,
            "resources": node.resources,
            "price_table_id": price.id,
            "price_table": price_value,
        },
    )
    policy = prepare_node_policy(node.config.get("tool_policy", {}))
    return PreparedClaimMaterial(
        ClaimMaterialIdentity(
            RunInputBinding(
                binding.namespace_id,
                binding.graph_id,
                binding.version_id,
                binding.run_id,
            ),
            node_name,
            checked.pin.execution_contract_digest,
            sha256(params_bytes).hexdigest(),
            sha256(inputs_text.encode("utf-8")).hexdigest(),
            sha256(price_text.encode("utf-8")).hexdigest(),
        ),
        immutable,
        policy,
        cast(str | None, node.limits.get("timeout")),
        cast(
            str | None, cast(JsonObject, node.runtime.get("limits", {})).get("timeout")
        ),
        configured_stall_us,
        node.published_inputs,
        node.gates,
        node.body_timeout,
        personal_extension(node.config),
    )


def prepare_claim_material(
    checked: CheckedExecutionContract,
    params: ReadRunInput,
    node_name: str,
    input_bindings: JsonObject,
    price: PriceRevision,
    selection: RuntimeSelector,
    basis: FirstClaimBasis | None = None,
    *,
    team: TeamExecution | None = None,
    body: BodyIteration | None = None,
) -> PreparedClaimMaterial:
    try:
        result = _prepare(
            checked,
            params,
            node_name,
            input_bindings,
            price,
            selection,
            basis,
            team,
            body,
        )
    except ValueError:
        del checked, params, node_name, input_bindings, price, selection
        raise_safe(ClaimWireRejected())
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(PREPARED, prepared=True)
    return result

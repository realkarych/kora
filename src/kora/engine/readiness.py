from dataclasses import dataclass, replace
from graphlib import TopologicalSorter

from pydantic import MISSING

from kora.db.graph_value_json import GraphValueRejected, TextBudget
from kora.engine.graph_execution_contract import CheckedExecutionContract
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_types import read_document
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT
from kora.ir.config import BranchConfig
from kora.ir.first_slice_configuration import validate_first_slice_configuration
from kora.ir.json import JsonObject
from kora.ir.topology import BranchNode, Graph
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import raise_safe

PREPARED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.readiness.prepared",
        COMPONENT,
        Level.DEBUG,
        "graph readiness view prepared",
        {"prepared": FieldKind.BOOLEAN},
    )
)


class ReadinessRejected(ValueError):
    def __init__(self) -> None:
        super().__init__("graph readiness view is unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class ReadinessInput:
    name: str
    producer: str
    output: str | None
    type_name: str
    path: str | None
    optional: bool


@dataclass(frozen=True, slots=True, repr=False)
class ReadinessNode:
    path: str
    kind: str
    trigger_rule: str
    predecessors: tuple[str, ...]
    required_predecessors: tuple[str, ...]
    inputs: tuple[ReadinessInput, ...]
    targets: tuple[str, ...] = ()

    def declared_inputs(self) -> JsonObject:
        return {
            entry.name: {
                "from": entry.producer,
                "output": entry.output,
                "type": entry.type_name,
                "path": entry.path,
                "optional": entry.optional,
            }
            for entry in self.inputs
        }


@dataclass(frozen=True, slots=True, repr=False)
class PreparedReadiness:
    binding: tuple[str, str, str, str]
    nodes: tuple[ReadinessNode, ...]

    def matches(self, scope: GraphResourceScope, pin: GraphVersionPin) -> bool:
        return (scope.graph_id, scope.version_id) == (
            pin.graph_id,
            pin.version_id,
        ) and (
            self.binding
            == (
                scope.namespace_id,
                scope.graph_id,
                scope.version_id,
                pin.execution_contract_digest,
            )
        )


def version_readiness(
    scope: GraphResourceScope, pin: GraphVersionPin, canonical_ir: str, maximum: int
) -> PreparedReadiness:
    document = read_document(canonical_ir, TextBudget(maximum))
    if not validate_first_slice_configuration(
        document
    ).authored_configuration_supported:
        raise ReadinessRejected()
    return graph_readiness(scope, pin, document.graph)


def branch_targets(config: BranchConfig) -> tuple[str, str]:
    if (
        len(config.cases) != 1
        or len(config.cases[0].to) != 1
        or config.else_ is MISSING
        or len(config.else_) != 1
        or config.cases[0].to == config.else_
    ):
        raise ReadinessRejected()
    return config.cases[0].to[0], config.else_[0]


def graph_readiness(
    scope: GraphResourceScope, pin: GraphVersionPin, graph: Graph
) -> PreparedReadiness:
    nodes = graph.nodes
    prepared: dict[str, ReadinessNode] = {}
    for name, node in nodes.items():
        inputs: list[ReadinessInput] = []
        predecessors = set(() if node.depends_on is MISSING else node.depends_on)
        if not predecessors.issubset(nodes):
            raise ReadinessRejected()
        required_predecessors: set[str] = set()
        for input_name, source in () if node.inputs is MISSING else node.inputs.items():
            if source.from_ is MISSING or (
                source.from_ != "$params"
                and (source.from_ not in nodes or source.output is MISSING)
            ):
                raise ReadinessRejected()
            inputs.append(
                ReadinessInput(
                    input_name,
                    source.from_,
                    None if source.output is MISSING else source.output,
                    source.type,
                    None if source.path is MISSING else source.path,
                    source.optional is True,
                )
            )
            if source.from_ != "$params":
                predecessors.add(source.from_)
                if source.optional is not True:
                    required_predecessors.add(source.from_)
        prepared[name] = ReadinessNode(
            name,
            node.kind,
            "all_success" if node.trigger_rule is MISSING else node.trigger_rule,
            tuple(sorted(predecessors)),
            tuple(sorted(required_predecessors)),
            tuple(inputs),
            branch_targets(node.config) if isinstance(node, BranchNode) else (),
        )
    owners: set[str] = set()
    for owner in prepared.values():
        for target in owner.targets:
            if (
                target in owners
                or target not in nodes
                or (controls := nodes[target].depends_on) is MISSING
                or owner.path not in controls
            ):
                raise ReadinessRejected()
            owners.add(target)
    ordered = tuple(
        TopologicalSorter(
            {name: prepared[name].predecessors for name in sorted(prepared)}
        ).static_order()
    )
    position = {name: index for index, name in enumerate(ordered)}
    return PreparedReadiness(
        (
            scope.namespace_id,
            scope.graph_id,
            scope.version_id,
            pin.execution_contract_digest,
        ),
        tuple(
            replace(
                prepared[name],
                predecessors=tuple(
                    sorted(prepared[name].predecessors, key=position.__getitem__)
                ),
                required_predecessors=tuple(
                    sorted(
                        prepared[name].required_predecessors, key=position.__getitem__
                    )
                ),
            )
            for name in ordered
        ),
    )


def prepare_readiness(
    checked: CheckedExecutionContract, *, max_ir_bytes: int
) -> PreparedReadiness:
    try:
        prepared = version_readiness(
            checked.scope, checked.pin, checked.canonical_ir, max_ir_bytes
        )
    except (GraphValueRejected, ReadinessRejected):
        del checked, max_ir_bytes
        raise_safe(ReadinessRejected())
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(PREPARED, prepared=True)
    return prepared

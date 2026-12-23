from dataclasses import dataclass, replace
from graphlib import TopologicalSorter

from pydantic import MISSING

from kora.db.dependency_reads import BodyIteration
from kora.db.graph_value_json import GraphValueRejected, TextBudget
from kora.engine.graph_execution_contract import CheckedExecutionContract
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_types import read_document
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT
from kora.ir.config import BranchConfig
from kora.ir.first_slice_configuration import validate_first_slice_configuration
from kora.ir.graph_links import validate_graph_links
from kora.ir.json import JsonObject
from kora.ir.personal_dag import supported_dag
from kora.ir.topology import BranchNode, Graph, Subgraph, SubgraphNode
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
class ExportSource:
    node: str
    kind: str
    port: str


@dataclass(frozen=True, slots=True, repr=False)
class ReadinessInput:
    name: str
    producer: str
    output: str | None
    type_name: str
    path: str | None
    optional: bool
    invariant: bool = False
    producer_kind: str | None = None
    export: ExportSource | None = None


@dataclass(frozen=True, slots=True, repr=False)
class ReadinessNode:
    path: str
    kind: str
    trigger_rule: str
    predecessors: tuple[str, ...]
    required_predecessors: tuple[str, ...]
    inputs: tuple[ReadinessInput, ...]
    targets: tuple[str, ...] = ()
    body: BodyIteration | None = None
    invariant: bool = False
    choices: tuple[tuple[str, ...], ...] = ()
    personal_dag: bool = False

    @property
    def instance_path(self) -> str:
        return self.path if self.body is None else self.body.path(self.path)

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


def branch_groups(config: BranchConfig) -> tuple[tuple[str, ...], ...]:
    if config.else_ is MISSING or not config.else_:
        raise ReadinessRejected()
    return (*(case.to for case in config.cases), config.else_)


def branch_targets(config: BranchConfig, *, ordinary: bool = False) -> tuple[str, ...]:
    if not ordinary:
        return tuple(name for group in branch_groups(config) for name in group)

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
    scope: GraphResourceScope,
    pin: GraphVersionPin,
    graph: Graph | Subgraph,
    body: BodyIteration | None = None,
    *,
    replay_skipped: frozenset[str] = frozenset(),
) -> PreparedReadiness:
    nodes = graph.nodes
    personal_dag = isinstance(graph, Graph) and supported_dag(
        graph, replay_skipped=replay_skipped
    )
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
            export = None
            producer = nodes.get(source.from_)
            if isinstance(producer, SubgraphNode) and personal_dag:
                if (
                    not isinstance(graph, Graph)
                    or graph.subgraphs is MISSING
                    or source.output is MISSING
                ):
                    raise ReadinessRejected()
                definition = graph.subgraphs[producer.config.body]
                if definition.outputs is MISSING:
                    raise ReadinessRejected()
                ref = definition.outputs[source.output]
                export = ExportSource(
                    ref.from_, definition.nodes[ref.from_].kind, ref.output
                )
            inputs.append(
                ReadinessInput(
                    input_name,
                    source.from_,
                    None if source.output is MISSING else source.output,
                    source.type,
                    None if source.path is MISSING else source.path,
                    source.optional is True,
                    body is not None
                    and source.from_ in nodes
                    and nodes[source.from_].attempt_invariant is True,
                    nodes[source.from_].kind
                    if body and source.from_ in nodes
                    else None,
                    export,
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
            tuple(
                target
                for target in branch_targets(node.config, ordinary=body is not None)
                if body is None or target != "$fail_attempt"
            )
            if isinstance(node, BranchNode)
            else (),
            body,
            body is not None and node.attempt_invariant is True,
            branch_groups(node.config)
            if personal_dag and isinstance(node, BranchNode)
            else (),
            personal_dag,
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


def validate_ordinary_body(wrapper: SubgraphNode, definition: Subgraph) -> None:
    if (
        wrapper.limits is not MISSING
        or wrapper.retry is not MISSING
        or wrapper.inputs is not MISSING
        or wrapper.outputs is not MISSING
    ):
        raise ReadinessRejected()

    if (
        definition.inputs is not MISSING
        or definition.outputs is not MISSING
        or (
            definition.limits is not MISSING
            and any(
                item is not MISSING
                for item in (
                    definition.limits.max_events,
                    definition.limits.budget_usd,
                    definition.limits.stall_after,
                )
            )
        )
    ):
        raise ReadinessRejected()
    for node in definition.nodes.values():
        if node.kind not in ("branch", "command", "agent"):
            raise ReadinessRejected()
        if isinstance(node, BranchNode):
            branch_targets(node.config, ordinary=True)
            if node.inputs is MISSING or len(node.inputs) != 1:
                raise ReadinessRejected()
            source = next(iter(node.inputs.values()))
            if (
                source.type != "StructuredOutput"
                or source.from_ is MISSING
                or source.from_ not in definition.nodes
                or source.path is not MISSING
                or source.output is MISSING
            ):
                raise ReadinessRejected()


def ordinary_readiness(
    checked: CheckedExecutionContract, maximum: int, body: BodyIteration | None
) -> PreparedReadiness:
    document = read_document(checked.canonical_ir, TextBudget(maximum))
    graph = document.graph
    if graph.subgraphs is MISSING or not validate_graph_links(document).links_valid:
        raise ReadinessRejected()
    wrappers = {
        name: node
        for name, node in graph.nodes.items()
        if isinstance(node, SubgraphNode)
    }
    if not wrappers or any(
        node.kind not in ("agent", "command", "subgraph")
        for node in graph.nodes.values()
    ):
        raise ReadinessRejected()
    personal = supported_dag(graph)
    for wrapper in wrappers.values():
        definition = graph.subgraphs.get(wrapper.config.body)
        if definition is None:
            raise ReadinessRejected()
        if not personal:
            validate_ordinary_body(wrapper, definition)
    if body is None:
        return graph_readiness(checked.scope, checked.pin, graph)
    if not body.valid() or body.wrapper not in wrappers:
        raise ReadinessRejected()
    definition = graph.subgraphs[wrappers[body.wrapper].config.body]
    retry = definition.retry
    maximum_attempts = (
        1 if retry is MISSING or retry.max_attempts is MISSING else retry.max_attempts
    )
    if body.number > maximum_attempts:
        raise ReadinessRejected()
    return graph_readiness(checked.scope, checked.pin, definition, body)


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

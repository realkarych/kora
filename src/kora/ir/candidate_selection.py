from dataclasses import dataclass

from pydantic import MISSING

from kora.ir.declarations import InputRef
from kora.ir.runtime import RuntimeSection
from kora.ir.topology import AgentNode, CommandNode, Graph, HumanInputNode


@dataclass(frozen=True, slots=True)
class CandidateSelectionGraph:
    candidates: tuple[str, ...]
    benchmarks: tuple[str, ...]
    selector: str
    approval: str


def _default_trigger_rule(node: AgentNode | CommandNode | HumanInputNode) -> bool:
    return node.trigger_rule is MISSING or node.trigger_rule == "all_success"


def _is_direct_input(ref: InputRef, type_name: str, source: str, output: str) -> bool:
    return (
        ref.type == type_name
        and ref.from_ == source
        and ref.output == output
        and ref.path is MISSING
        and ref.optional is not True
    )


def _valid_candidate_agent(node: AgentNode) -> bool:
    if (
        not _default_trigger_rule(node)
        or node.depends_on is not MISSING
        or node.config.trust_repo_config is not False
        or node.config.workspace.from_ref is not MISSING
        or node.config.workspace.rev is MISSING
    ):
        return False
    outputs = {name: decl.type for name, decl in node.outputs.items()}
    if outputs not in (
        {"session": "AgentSession", "change": "VcsRef"},
        {
            "session": "AgentSession",
            "change": "VcsRef",
            "summary": "StructuredOutput",
        },
    ):
        return False
    if "summary" in outputs:
        if (
            node.config.output_schema is MISSING
            or node.config.output_schema.get("type") != "object"
        ):
            return False
    elif node.config.output_schema is not MISSING:
        return False
    if node.inputs is MISSING:
        return True
    if set(node.inputs) != {"data"}:
        return False
    data = node.inputs["data"]
    return (
        data.type == "StructuredOutput"
        and data.from_ == "$params"
        and data.output is MISSING
        and data.path is MISSING
        and data.optional is not True
    )


def _valid_benchmark_command(
    node: CommandNode, candidates: dict[str, AgentNode]
) -> str | None:
    if (
        not _default_trigger_rule(node)
        or node.inputs is MISSING
        or set(node.inputs) != {"change"}
        or node.config.output_file is MISSING
        or not node.config.output_file.strip()
        or node.config.success_exit_codes is not MISSING
        or node.config.workspace.from_ref != "inputs.change"
    ):
        return None
    if {name: decl.type for name, decl in node.outputs.items()} != {
        "result": "CommandResult",
        "report": "StructuredOutput",
    }:
        return None
    change = node.inputs["change"]
    if (
        change.from_ is MISSING
        or change.from_ not in candidates
        or not _is_direct_input(change, "VcsRef", change.from_, "change")
    ):
        return None
    candidate = candidates[change.from_]
    if node.config.workspace.repo != candidate.config.workspace.repo:
        return None
    if node.depends_on is not MISSING and node.depends_on != (change.from_,):
        return None
    return change.from_


def _valid_selector_command(
    node: CommandNode,
    candidates: set[str],
    benchmarks: set[str],
    base_repo: str,
) -> bool:
    if (
        not _default_trigger_rule(node)
        or node.inputs is MISSING
        or node.config.output_file is MISSING
        or not node.config.output_file.strip()
        or node.config.success_exit_codes is not MISSING
        or node.config.workspace.repo != base_repo
        or node.config.workspace.rev is MISSING
        or node.config.workspace.from_ref is not MISSING
    ):
        return False
    if {name: decl.type for name, decl in node.outputs.items()} != {
        "result": "CommandResult",
        "winner": "StructuredOutput",
    }:
        return False
    if node.depends_on is not MISSING and not (
        set(node.depends_on) <= (candidates | benchmarks)
    ):
        return False
    seen_changes: set[str] = set()
    seen_reports: set[str] = set()
    seen_gates: set[str] = set()
    for ref in node.inputs.values():
        if ref.from_ is MISSING or ref.path is not MISSING or ref.optional is True:
            return False
        if ref.type == "VcsRef" and ref.output == "change" and ref.from_ in candidates:
            if ref.from_ in seen_changes:
                return False
            seen_changes.add(ref.from_)
        elif (
            ref.type == "StructuredOutput"
            and ref.output == "report"
            and ref.from_ in benchmarks
        ):
            if ref.from_ in seen_reports:
                return False
            seen_reports.add(ref.from_)
        elif (
            ref.type == "CommandResult"
            and ref.output == "result"
            and ref.from_ in benchmarks
        ):
            if ref.from_ in seen_gates:
                return False
            seen_gates.add(ref.from_)
        else:
            return False
    return (
        seen_changes == candidates
        and seen_reports == benchmarks
        and seen_gates == benchmarks
    )


def _valid_bound_approval(
    node: HumanInputNode,
    selector_id: str,
    candidates: set[str],
    benchmarks: set[str],
) -> bool:
    config = node.config
    if (
        not _default_trigger_rule(node)
        or node.inputs is MISSING
        or config.channel != "vcs"
        or config.on_expiry != "fail"
        or config.binds is MISSING
        or config.binds.vcs_ref != "inputs.winner.change"
        or config.binds.gate_digests is MISSING
    ):
        return False
    allowed_deps = candidates | benchmarks | {selector_id}
    if node.depends_on is not MISSING and not (set(node.depends_on) <= allowed_deps):
        return False
    inputs = node.inputs
    if "winner" not in inputs or "gate" not in inputs:
        return False
    if not _is_direct_input(
        inputs["winner"], "StructuredOutput", selector_id, "winner"
    ):
        return False
    if not _is_direct_input(inputs["gate"], "CommandResult", selector_id, "result"):
        return False
    seen_changes: set[str] = set()
    seen_gates: set[str] = set()
    gate_digest_paths: set[str] = {"inputs.gate"}
    for name, ref in inputs.items():
        if name in ("winner", "gate"):
            continue
        if ref.from_ is MISSING or ref.path is not MISSING or ref.optional is True:
            return False
        if ref.type == "VcsRef" and ref.output == "change" and ref.from_ in candidates:
            if ref.from_ in seen_changes:
                return False
            seen_changes.add(ref.from_)
        elif (
            ref.type == "CommandResult"
            and ref.output == "result"
            and ref.from_ in benchmarks
        ):
            if ref.from_ in seen_gates:
                return False
            seen_gates.add(ref.from_)
            gate_digest_paths.add(f"inputs.{name}")
        else:
            return False
    if seen_changes != candidates or seen_gates != benchmarks:
        return False
    digests = config.binds.gate_digests
    return len(digests) == len(gate_digest_paths) and set(digests) == gate_digest_paths


def draft_vcs_channel(runtime: RuntimeSection) -> bool:
    channels = runtime.approval_channels
    if channels is MISSING:
        return False
    vcs = channels.get("vcs")
    return isinstance(vcs, dict) and vcs.get("draft") is True


def candidate_selection_graph(graph: Graph) -> CandidateSelectionGraph | None:
    nodes = graph.nodes
    if len(nodes) < 6:
        return None
    agents: dict[str, AgentNode] = {}
    commands: dict[str, CommandNode] = {}
    approvals: dict[str, HumanInputNode] = {}
    for name, node in nodes.items():
        if isinstance(node, AgentNode):
            agents[name] = node
        elif isinstance(node, CommandNode):
            commands[name] = node
        elif isinstance(node, HumanInputNode):
            approvals[name] = node
        else:
            return None
    if len(agents) < 2 or len(approvals) != 1 or len(commands) != len(agents) + 1:
        return None
    if not all(_valid_candidate_agent(node) for node in agents.values()):
        return None
    repos = {agent.config.workspace.repo for agent in agents.values()}
    if len(repos) != 1:
        return None
    base_repo = next(iter(repos))
    benchmark_for: dict[str, str] = {}
    selectors: list[str] = []
    for name, node in commands.items():
        candidate_id = _valid_benchmark_command(node, agents)
        if candidate_id is not None:
            if candidate_id in benchmark_for:
                return None
            benchmark_for[candidate_id] = name
        else:
            selectors.append(name)
    if set(benchmark_for) != set(agents) or len(selectors) != 1:
        return None
    selector_id = selectors[0]
    candidate_ids = set(agents)
    benchmark_ids = set(benchmark_for.values())
    if not _valid_selector_command(
        commands[selector_id], candidate_ids, benchmark_ids, base_repo
    ):
        return None
    approval_id, approval_node = next(iter(approvals.items()))
    if not _valid_bound_approval(
        approval_node, selector_id, candidate_ids, benchmark_ids
    ):
        return None
    return CandidateSelectionGraph(
        tuple(agents),
        tuple(benchmark_for.values()),
        selector_id,
        approval_id,
    )

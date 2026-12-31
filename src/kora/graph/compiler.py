from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from kora.graph.source import (
    SOURCE_LABEL,
    SourceRefusal,
    decode_source,
    local_source_label,
    read_source,
)
from kora.graph.syntax import (
    CandidateGraph,
    DagSyntax,
    GraphSyntax,
    ParameterGraph,
    graph_syntax,
)
from kora.ir.agent_chain import agent_inputs
from kora.ir.checked_review import review_nodes
from kora.ir.deployment_checks import check_authored_document, merge_diagnostics
from kora.ir.diagnostic_collection import DiagnosticCollection, DiagnosticCollector
from kora.ir.diagnostics import Diagnostic, SourceLocation
from kora.ir.document import GraphDocument
from kora.ir.errors import GraphError
from kora.ir.export import export_ir, render_ir_json
from kora.ir.feedback import feedback_node
from kora.ir.json import JsonObject
from kora.ir.json import JsonValue as JsonValue

BUILTIN_TYPES = ("AgentSession", "CommandResult", "StructuredOutput")


@dataclass(frozen=True, slots=True)
class CompiledGraph:
    """A statically validated graph ready for inspection or deployment."""

    _ir: GraphDocument

    @property
    def document(self) -> JsonObject:
        """Return a fresh JSON document with the graph and its source locations."""
        return export_ir(self._ir)

    @property
    def text(self) -> str:
        """Render the compiled graph as JSON in the CLI output format."""
        return render_ir_json(self._ir)


@dataclass(frozen=True, slots=True)
class CompileFindings:
    """Compilation errors and warnings for a rejected graph source."""

    diagnostics: DiagnosticCollection

    def local_diagnostics(self, path: Path) -> DiagnosticCollection:
        """Show a safe local basename in findings without revealing directories."""
        label = local_source_label(path)

        def localize(finding: Diagnostic) -> Diagnostic:
            location = finding.location
            if location is None or location.file != SOURCE_LABEL:
                return finding
            return Diagnostic(
                code=finding.code,
                message=finding.message,
                path=finding.path,
                location=SourceLocation(file=label, line=location.line),
                offset=finding.offset,
                node=finding.node,
                hint=finding.hint,
            )

        displayed = replace(
            self.diagnostics,
            errors=tuple(map(localize, self.diagnostics.errors)),
            warnings=tuple(map(localize, self.diagnostics.warnings)),
        )
        return merge_diagnostics((displayed,))


class CompileIncomplete(GraphError, RuntimeError):
    """Raised if validation stops before establishing whether a graph is valid."""

    def __init__(self) -> None:
        super().__init__("Authored graph validation did not complete.")


def location(line: int) -> JsonObject:
    return {"file": SOURCE_LABEL, "line": line}


def chain_nodes(syntax: GraphSyntax) -> JsonObject:
    agent, command, approval = syntax.agent, syntax.command, syntax.approval
    workspace: JsonObject = {"repo": syntax.repo, "rev": syntax.rev}
    agent_config: JsonObject = {
        "harness": agent.harness,
        "prompt": agent.prompt,
        "workspace": workspace,
    }
    agent_outputs: JsonObject = {"session": {"type": "AgentSession"}}
    command_config: JsonObject = {
        "cmd": list(command.arguments),
        "workspace": workspace,
    }
    command_node: JsonObject = {
        "kind": "command",
        "source": location(command.line),
        "depends_on": [agent.name],
        "config": command_config,
        "outputs": {"result": {"type": "CommandResult"}},
    }
    approval_inputs: JsonObject = {
        approval.input_name: {
            "type": "CommandResult",
            "from": command.name,
            "output": "result",
        }
    }
    approval_config: JsonObject = {
        "channel": "cli",
        "on_expiry": "fail",
        "timeout": approval.timeout,
    }
    if syntax.commit_reference:
        change_input: JsonObject = {
            "type": "VcsRef",
            "from": agent.name,
            "output": "change",
        }
        agent_config["trust_repo_config"] = False
        agent_outputs["change"] = {"type": "VcsRef"}
        command_config["workspace"] = {
            "repo": syntax.repo,
            "from_ref": "inputs.change",
        }
        command_node["inputs"] = {"change": change_input}
        approval_inputs["change"] = change_input
        approval_config["binds"] = {
            "vcs_ref": "inputs.change",
            "gate_digests": ["inputs.gate"],
        }
    else:
        agent_outputs["summary"] = {"type": "StructuredOutput"}
    return {
        agent.name: {
            "kind": "agent",
            "source": location(agent.line),
            "config": agent_config,
            "outputs": agent_outputs,
        },
        command.name: command_node,
        approval.name: {
            "kind": "human_input",
            "source": location(approval.line),
            "inputs": {key: approval_inputs[key] for key in approval.input_order},
            "config": approval_config,
            "outputs": {"response": {"type": "StructuredOutput"}},
        },
    }


def _input_entries(
    items: tuple[tuple[str, str, str, str], ...],
) -> JsonObject:
    return {
        name: {"type": type_name, "from": source, "output": output}
        for name, type_name, source, output in items
    }


def candidate_nodes(syntax: CandidateGraph) -> JsonObject:
    nodes: JsonObject = {}
    base_workspace: JsonObject = {"repo": syntax.repo, "rev": syntax.rev}
    for item in syntax.candidates:
        agent = item.agent
        agent_config: JsonObject = {
            "harness": agent.harness,
            "prompt": agent.prompt,
            "workspace": base_workspace,
            "trust_repo_config": False,
        }
        agent_outputs: JsonObject = {
            "session": {"type": "AgentSession"},
            "change": {"type": "VcsRef"},
        }
        if item.output_schema is not None:
            agent_config["output_schema"] = item.output_schema
            agent_outputs["summary"] = {"type": "StructuredOutput"}
        agent_node: JsonObject = {
            "kind": "agent",
            "source": location(agent.line),
            "config": agent_config,
            "outputs": agent_outputs,
        }
        if item.uses_params:
            agent_node["inputs"] = {
                "data": {"type": "StructuredOutput", "from": "$params"}
            }
        nodes[agent.name] = agent_node
    for bench in syntax.benchmarks:
        nodes[bench.name] = {
            "kind": "command",
            "source": location(bench.line),
            "depends_on": [bench.candidate_name],
            "inputs": {
                "change": {
                    "type": "VcsRef",
                    "from": bench.candidate_name,
                    "output": "change",
                }
            },
            "config": {
                "cmd": list(bench.arguments),
                "output_file": bench.output_file,
                "workspace": {"repo": syntax.repo, "from_ref": "inputs.change"},
            },
            "outputs": {
                "result": {"type": "CommandResult"},
                "report": {"type": "StructuredOutput"},
            },
        }
    selector = syntax.selector
    nodes[selector.name] = {
        "kind": "command",
        "source": location(selector.line),
        "depends_on": [bench.name for bench in syntax.benchmarks],
        "inputs": _input_entries(selector.inputs),
        "config": {
            "cmd": list(selector.arguments),
            "output_file": selector.output_file,
            "workspace": base_workspace,
        },
        "outputs": {
            "result": {"type": "CommandResult"},
            "winner": {"type": "StructuredOutput"},
        },
    }
    approval = syntax.approval
    nodes[approval.name] = {
        "kind": "human_input",
        "source": location(approval.line),
        "inputs": _input_entries(approval.inputs),
        "config": {
            "channel": "vcs",
            "on_expiry": "fail",
            "timeout": approval.timeout,
            "binds": {
                "vcs_ref": approval.vcs_ref,
                "gate_digests": list(approval.gate_digests),
            },
        },
        "outputs": {"response": {"type": "StructuredOutput"}},
    }
    return nodes


def lower(
    syntax: GraphSyntax | ParameterGraph | CandidateGraph | DagSyntax, source: bytes
) -> GraphDocument:
    runtime: JsonObject = {"runtime": "local", "vcs": "git"}
    if isinstance(syntax, CandidateGraph):
        types: tuple[str, ...] = (*BUILTIN_TYPES, "VcsRef")
        params: JsonObject = syntax.params
        nodes: JsonObject = candidate_nodes(syntax)
        runtime["approval_channels"] = {"vcs": {"provider": "github", "draft": True}}
    elif isinstance(syntax, DagSyntax):
        params = syntax.params
        nodes = dict(syntax.nodes)
        types = (
            BUILTIN_TYPES
            if syntax.subgraphs
            or any(node["kind"] == "command" for node in syntax.nodes.values())
            else ("AgentSession", "StructuredOutput")
        )
        if any(
            isinstance(outputs := node.get("outputs"), dict)
            and outputs.get("change") == {"type": "VcsRef"}
            for node in syntax.nodes.values()
        ) or any(
            isinstance(body, dict)
            and isinstance(steps := body.get("nodes"), dict)
            and any(
                isinstance(step, dict)
                and isinstance(ports := step.get("outputs"), dict)
                and ports.get("change") == {"type": "VcsRef"}
                for step in steps.values()
            )
            for body in syntax.subgraphs.values()
        ):
            types = (*types, "VcsRef")
    elif isinstance(syntax, ParameterGraph):
        types = ("AgentSession", "StructuredOutput")
        params = syntax.params
        nodes = {}
        for producer in syntax.agents:
            agent = producer.agent
            nodes[agent.name] = {
                "kind": "agent",
                "source": location(agent.line),
                "inputs": agent_inputs(None),
                "config": {
                    "harness": agent.harness,
                    "prompt": agent.prompt,
                    **producer.workspace_config,
                    "output_schema": producer.output_schema,
                },
                "outputs": {
                    "session": {"type": "AgentSession"},
                    "summary": {"type": "StructuredOutput"},
                },
            }
        if syntax.join is not None:
            types = BUILTIN_TYPES
            nodes[syntax.join.path] = {
                **syntax.join.declaration(),
                "source": location(syntax.last_line),
            }
        if syntax.review is not None:
            if syntax.checked:
                types = BUILTIN_TYPES
                nodes.update(review_nodes(syntax.review))
            else:
                nodes[syntax.review.name] = syntax.review.declaration()
        owner = None
        if syntax.branch is not None:
            owner = syntax.branch.owner
            nodes[owner] = {
                **syntax.branch.declaration(),
                "source": location(syntax.last_line),
            }
        for report in syntax.reports:
            types = BUILTIN_TYPES
            nodes[report.name] = {
                **feedback_node(syntax.agents[0].agent.name, report.mode, owner),
                "source": location(report.line),
            }
    else:
        types = (*BUILTIN_TYPES, "VcsRef") if syntax.commit_reference else BUILTIN_TYPES
        params = {"type": "object", "properties": {}, "additionalProperties": False}
        nodes = chain_nodes(syntax)
    type_contracts: JsonObject = {name: {"builtin_revision": "1"} for name in types}
    return GraphDocument.model_validate(
        {
            "ir_version": "1.0",
            "meta": {
                "compiler": "kora early Python DSL v1",
                "source_digest": "sha256:" + sha256(source).hexdigest(),
            },
            "type_contracts": type_contracts,
            "graph": {
                "id": syntax.name,
                "namespace": syntax.namespace,
                "source": location(syntax.line),
                "params": params,
                **(
                    {"rotation": syntax.rotation}
                    if isinstance(syntax, DagSyntax) and syntax.rotation
                    else {}
                ),
                "triggers": [{"kind": "manual"}],
                "nodes": nodes,
                **(
                    {"review": syntax.assessment}
                    if isinstance(syntax, (DagSyntax, ParameterGraph))
                    and syntax.assessment
                    else {}
                ),
                **(
                    {"subgraphs": syntax.subgraphs}
                    if isinstance(syntax, DagSyntax) and syntax.subgraphs
                    else {}
                ),
            },
            "runtime": runtime,
        }
    )


def compile_graph(path: Path) -> CompiledGraph | CompileFindings:
    """Read a regular UTF-8 graph.py file without importing or executing it.

    Return CompiledGraph on success or CompileFindings for authoring errors.
    Raise CompileIncomplete if the validator could not complete its checks.
    """
    try:
        source = read_source(path)
        typed = lower(graph_syntax(decode_source(source)), source)
    except SourceRefusal as error:
        findings = DiagnosticCollector()
        findings.add(error.diagnostic)
        return CompileFindings(findings.finish())
    checked = check_authored_document(typed)
    if not checked.diagnostics.valid:
        return CompileFindings(checked.diagnostics)
    if not checked.complete:
        raise CompileIncomplete
    return CompiledGraph(typed)

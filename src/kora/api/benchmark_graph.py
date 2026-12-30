from dataclasses import dataclass

from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.review_contract import Contract, graph_contract
from kora.api.run_trigger_limits import START_PREPARATION
from kora.db.graph_catalog import read_graph_entries
from kora.db.graph_value_json import TextBudget
from kora.db.run_reviews import ReviewSource
from kora.engine.graph_execution_contract import check_detached_execution_contract
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_snapshot import acquire_graph_snapshot
from kora.engine.graph_types import read_document
from kora.engine.graph_version_identity import GraphVersionPin
from kora.ir.agent_workspace import AGENT_FIELDS
from kora.ir.first_slice_configuration import review_field
from kora.ir.json import JsonObject
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.ir.text import PLACEHOLDERS
from kora.ir.topology import AgentNode
from kora.models.graphs import OpaqueObject


def matches(value: JsonObject, schema: JsonObject, domain: SchemaDomain) -> bool:
    source = {
        "documents": [{"name": None, "schema": dict(schema)}],
        "constraints": [0],
        "metadata": None,
    }
    binding = (
        {"profile": domain.value, "limits": domain_limits(domain)}
        if domain is SchemaDomain.PARAMETERS
        else {"policy": domain.value, "parameters": domain_limits(domain)}
    )
    return (
        validate_standard_schema(dict(value), source, domain, binding).outcome
        == "valid"
    )


@dataclass(frozen=True)
class IsolatedGraph:
    deployment_digest: str
    prompt: str
    params: JsonObject
    output: OpaqueObject


async def isolated_graph(
    reader: AsyncConnection,
    ns: str,
    selected: ReviewSource,
    version: str,
    rule: Contract,
) -> IsolatedGraph:
    identity = version.removeprefix("gv_")
    entries = await read_graph_entries(
        reader, ns, name=selected.graph.name, version_id=identity, limit=1
    )
    if (
        not entries
        or not entries[0].version
        or entries[0].graph_id != selected.graph.graph_id
    ):
        raise ValueError("unavailable version")
    scope = GraphResourceScope(ns, selected.graph.graph_id, identity)
    START_PREPARATION.admit()
    snapshot = await acquire_graph_snapshot(reader, scope, START_PREPARATION.snapshot)
    raw = snapshot.graph
    pin = GraphVersionPin(scope.graph_id, identity, raw.digests[1].decode(raw.encoding))
    checked = check_detached_execution_contract(
        raw,
        pin,
        scope,
        snapshot.physical,
        snapshot.owners,
        limits=START_PREPARATION.snapshot.graph,
    )
    document = read_document(checked.canonical_ir, TextBudget(65536))
    graph = document.graph
    if (
        graph.id != selected.graph.name
        or graph.extensions
        or document.extensions
        or document.unknown_root_key_count
        or document.runtime.extensions
        or graph.params is MISSING
        or graph.target is not MISSING
        or graph.subgraphs is not MISSING
        or document.secrets is not MISSING
        or len(graph.nodes) != 1
    ):
        raise ValueError("requires a single isolated step")
    step, node = next(iter(graph.nodes.items()))
    if (
        not isinstance(node, AgentNode)
        or node.extensions
        or node.config.extensions
        or node.model_fields_set
        - {"extensions", "kind", "source", "inputs", "outputs", "config", "description"}
        or node.config.model_fields_set
        - AGENT_FIELDS
        - {"extensions", "model", "effort"}
        or node.config.workspace.model_dump() != {"repo": "local"}
        or node.config.output_schema is MISSING
        or not node.config.prompt.strip()
        or any(marker in node.config.prompt for marker in PLACEHOLDERS)
        or node.inputs is MISSING
        or len(node.inputs) != 1
        or next(iter(node.inputs.values())).model_dump(by_alias=True)
        != {"type": "StructuredOutput", "from": "$params"}
        or len(node.outputs) != 2
        or any(o.extensions or o.collect is not MISSING for o in node.outputs.values())
        or not any(o.type == "StructuredOutput" for o in node.outputs.values())
    ):
        raise ValueError("unsupported agent capabilities")
    if graph_contract(graph) != rule or (
        graph.review is not MISSING
        and (graph.review.step != step or not review_field(node, graph.review.field))
    ):
        raise ValueError("mismatched review rule")
    return IsolatedGraph(
        raw.digests[2].decode(raw.encoding),
        node.config.prompt,
        dict(graph.params),
        OpaqueObject(node.config.output_schema),
    )

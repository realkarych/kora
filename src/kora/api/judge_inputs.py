from hashlib import sha256
from typing import TYPE_CHECKING

from pydantic import MISSING
from sqlalchemy.exc import NoResultFound

from kora.api.judge_evidence import JudgeUnavailable
from kora.api.review_contract import read_contract
from kora.db.attempt_trace import trace_producers, trace_row
from kora.db.cost_reads import payload
from kora.db.run_input_reads import RunInputBinding, RunInputField
from kora.engine.attempt_inputs import read_attempt_inputs, split_attempt_inputs
from kora.engine.attempt_publication import read_published_inputs
from kora.engine.attempt_trace import BINDING_BYTES
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.readiness import ReadinessRejected, graph_readiness
from kora.engine.report_inputs import SummarySource
from kora.engine.run_input_reads import ReadRunInput
from kora.ir.export import export_ir
from kora.ir.json import JsonObject
from kora.ir.review import ReviewRule
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.run_result import RunResult
from kora.protocols.worker_claim_wire import (
    MAX_REQUEST_DESCRIPTOR_BYTES,
    ClaimWireRejected,
)

if TYPE_CHECKING:
    from kora.api.run_review import Access


async def step_inputs(
    access: "Access", rule: ReviewRule, result: RunResult, params: JsonObject
) -> JsonObject:
    item = access.selected
    version = item.graph.version_id
    ns = access.namespace
    binding = RunInputBinding(ns, item.graph.graph_id, version, item.id)
    values = ReadRunInput(binding, RunInputField.PARAMS, params)
    async with access.routes.results.database.read_snapshot(
        deadline=access.deadline
    ) as reader:
        current, graph = await read_contract(reader, ns, item)
        if graph is None or current != rule or rule.step not in graph.nodes:
            raise JudgeUnavailable
        inputs = graph.nodes[rule.step].inputs
        if (
            inputs is MISSING
            or not 1 <= len(inputs) <= 32
            or any(
                ref.type != "StructuredOutput" or ref.extensions
                for ref in inputs.values()
            )
        ):
            raise JudgeUnavailable
        declared: JsonObject = {name: export_ir(ref) for name, ref in inputs.items()}
        artifacts, parameters = split_attempt_inputs(
            declared, values, personal_dag=True
        )
        try:
            row = await trace_row(
                reader,
                ns,
                item.id,
                result.attempt_id[4:],
                descriptor_bytes=MAX_REQUEST_DESCRIPTOR_BYTES,
                binding_bytes=BINDING_BYTES,
                expired=False,
            )
        except NoResultFound:
            raise JudgeUnavailable from None
        if (
            row["graph_id"] != item.graph.graph_id
            or row["graph_version_id"] != version
            or row["execution_contract_digest"] != item.contract_digest
            or row["node_path"] != rule.step
            or row["status"] != "succeeded"
        ):
            raise JudgeUnavailable
        saved = read_attempt_inputs(
            payload(row, "input_bindings", BINDING_BYTES), artifacts
        )
        bound = {
            ref.name: ref.artifact_version_id
            for ref in saved.entries
            if ref.artifact_version_id is not None
        }
        versions = set(bound.values())
        if len(versions) > 8:
            raise JudgeUnavailable
        if artifacts:
            scope = GraphResourceScope(ns, item.graph.graph_id, version)
            pin = GraphVersionPin(item.graph.graph_id, version, item.contract_digest)
            try:
                readiness = graph_readiness(scope, pin, graph)
                node = next(node for node in readiness.nodes if node.path == rule.step)
                published = await read_published_inputs(
                    reader, item.id, readiness, node
                )
            except (ReadinessRejected, ClaimWireRejected):
                raise JudgeUnavailable from None
            if {key: ref.version_id for key, ref in published.items()} != bound:
                raise JudgeUnavailable
        producers = await trace_producers(reader, item.id, versions)
        if producers.keys() != versions:
            raise JudgeUnavailable
    checked: dict[str, JsonObject] = {}
    for identity, producer in producers.items():
        name = producer["node_path"]
        if not isinstance(name, str) or not name:
            raise JudgeUnavailable
        previous = await access.routes.results.verified(
            ns, item.id, version_id=result.graph_version_id, step=name
        )
        if previous is None or (
            previous[0].attempt_id != "att_" + producer["attempt_id"]
            or sha256(canonical_bytes(previous[0].output)).hexdigest()
            != producer["digest"]
        ):
            raise JudgeUnavailable
        checked[identity] = previous[0].output
    summaries = {key: checked[identity] for key, identity in bound.items()}
    source = SummarySource(
        item.id, version, rule.step, (), params, bound=saved.claim_map() | parameters
    )
    return source.resolve(summaries)

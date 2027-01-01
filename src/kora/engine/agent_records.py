import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from typing import cast

from pydantic import MISSING, ValidationError
from sqlalchemy import Select, and_, bindparam, insert, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.artifact_reads import ARTIFACT_JSON_MAX_DEPTH, PREVIEW_MAX_BYTES
from kora.db.attempt_patches import read_patch_chunk, read_patches
from kora.db.attempt_patches_v1 import CHUNK_BYTES
from kora.db.cost_reads import (
    COVERAGE_BYTE_LIMIT,
    CostReadRefused,
    bounded_text,
    payload,
    payload_projection,
    required_text,
    scalar_projection,
)
from kora.db.dependency_reads import (
    BodyIteration,
    rejected_route,
    selected_group,
    selected_target,
)
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.db.run_input_reads import (
    RunInputBinding,
    RunInputField,
    RunInputReadLimits,
    acquire_run_input_on_connection,
)
from kora.db.run_revisions import read_revision
from kora.db.tables import (
    artifact_lineage,
    artifact_version,
    attempt,
    attempt_dispatcher,
    graph,
    graph_version,
    node_instance,
    run,
    run_account,
)
from kora.db.worker_heartbeats import HEARTBEAT_VALUE_BYTES
from kora.db.worker_usage import StoredUsage, prepare_attempt_usage, read_attempt_usage
from kora.engine.attempt_inputs import (
    AttemptInputsRejected,
    read_attempt_inputs,
    split_attempt_inputs,
)
from kora.engine.dependency_rules import UNFINISHED, DependencyOutcome
from kora.engine.dependency_settlement import read_dependencies
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_types import read_document
from kora.engine.graph_version_identity import (
    CheckedGraphVersionIdentity,
    GraphVersionIdentityLimits,
    GraphVersionPin,
    read_graph_version_identity,
)
from kora.engine.heartbeat_evidence import HeartbeatRecovery
from kora.engine.quote_evidence import read_quote
from kora.engine.readiness import ReadinessNode, graph_readiness
from kora.engine.report_inputs import BranchValue, SummarySource, report_digest
from kora.engine.retry_history import personal_retry_policy, retry_history_current
from kora.engine.run_input_reads import ReadRunInput
from kora.engine.run_input_values import RunInputValueRejected, decode_run_input_value
from kora.ir.agent_chain import AgentChain, agent_chain
from kora.ir.agent_session import AgentSessionValidationError, parse_agent_session_json
from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.ir.agent_workspace import (
    MAX_PERSONAL_TURNS,
    commit_id,
    pinned_workspace,
    trusted_command,
)
from kora.ir.checked_review import KINDS, checked_review
from kora.ir.cost import BillingClass, UsageCoverage, UsageRow
from kora.ir.document import GraphDocument
from kora.ir.feedback import (
    FeedbackTopics,
    ReportMode,
    ReportTarget,
    feedback_config,
    feedback_node,
    feedback_topics,
    report_branch,
    report_join,
)
from kora.ir.graph_json import GraphValueRejected, TextBudget
from kora.ir.inbox import inbox_step
from kora.ir.json import (
    CanonicalBudget,
    JsonObject,
    JsonShapeError,
    JsonValue,
    parse_value,
)
from kora.ir.personal_dag import (
    MAX_EXPANDED_NODES,
    dag_issue,
    general_graph,
    legacy_parameter,
    personal_node,
)
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.ir.structured_output import same_descriptor
from kora.ir.topology import AgentNode, CommandNode, Graph, SubgraphNode
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.observability.errors import raise_safe
from kora.protocols.first_agent import SummaryReference
from kora.protocols.inbox import QuoteFacts
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor, ClaimSystem
from kora.protocols.worker_claim_wire import MAX_REQUEST_DESCRIPTOR_BYTES


class ArtifactValidationError(ValueError):
    def __init__(self, diagnosis: ValidationDiagnosis | None) -> None:
        self.diagnosis = diagnosis
        super().__init__("agent artifact verification failed")


class AgentRecordsRefused(ValueError):
    pass


class AgentPayloadMissing(AgentRecordsRefused):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class AgentArtifact:
    run_id: str
    attempt_id: str
    output_name: str
    type_name: str
    contract_digest: str
    digest: str
    payload_digest: str
    size: int
    storage_ref: str
    validation_result: JsonObject
    digest_selection: JsonObject
    payload: bytes | None = None
    version_id: str | None = None
    draft_source: SummarySource | None = None
    facts: QuoteFacts | None = None
    change: "AgentArtifact | None" = None

    def branch_value(self, producer: str, data: bytes) -> BranchValue:
        return BranchValue(
            producer,
            required_text(self.version_id),
            self.attempt_id,
            self.storage_ref,
            self.size,
            self.payload_digest,
            data,
        )


class BranchSourcesPublished(Exception):
    def __init__(self, sources: dict[str, AgentArtifact]) -> None:
        super().__init__("branch inputs were published after staging")
        self.sources = sources


@dataclass(frozen=True, slots=True, repr=False)
class AgentPublication:
    claim: ClaimSystem
    graph_version_id: str
    execution_contract_digest: str
    price_table_id: str
    output_contract: tuple[JsonObject, ...]
    source_binding_digest: str
    kind: str = "agent"


@dataclass(frozen=True, slots=True)
class AgentRecordRules:
    limits: GraphVersionIdentityLimits
    source_digest: Callable[[str, str, str, str, str, str, str, bool], str]
    team_namespace: str | None = None
    local_team: bool = False

    @property
    def billing(self) -> BillingClass:
        return "api_key" if self.team_namespace is not None else "subscription"


_DIGEST = re.compile("[0-9a-f]{64}")
_OUTPUTS = (
    ("summary", "StructuredOutput", MAX_JSON_BYTES),
    ("session", "AgentSession", MAX_LOGICAL_BYTES),
)
_REPORT_OUTPUTS = (
    ("report", "StructuredOutput", MAX_JSON_BYTES),
    ("result", "CommandResult", 8192),
)
_CHECK_BYTES = 2048
_BINDING_BYTES = 320 * 1024
_AGENT_INPUT_LIMITS = RunInputReadLimits(
    parent=4096, projection=64 * 1024, params=64 * 1024
)


def _object(value: object) -> JsonObject:
    if not isinstance(value, dict):
        raise AgentRecordsRefused()
    return cast(JsonObject, value)


def _digest(value: object) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise AgentRecordsRefused()
    return value


async def _targets(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    *,
    publishing: bool = False,
    team_namespace: str | None = None,
    local_team: bool = False,
    kind: str = "agent",
    running: bool = False,
    failed_evaluation: bool = False,
    include_body: bool = False,
) -> tuple[RowMapping, ...]:
    node = node_instance.c
    active = attempt.c
    dispatcher = attempt_dispatcher.c
    statement = (
        select(
            run.c.id.label("run_id"),
            run.c.graph_id,
            run.c.graph_version_id,
            bounded_text(connection, graph_version.c.execution_contract_digest, 64),
            node.id.label("node_id"),
            node.kind,
            node.subgraph_attempt,
            node.attempt_count,
            active.number,
            bounded_text(connection, node.node_path, 1024),
            active.id.label("attempt_id"),
            bounded_text(connection, active.runtime, 256),
            bounded_text(connection, active.execution_domain_id, 256),
            *payload_projection(connection, active.recovery, HEARTBEAT_VALUE_BYTES),
            bounded_text(connection, active.worker_id, 256),
            bounded_text(connection, active.price_table_id, 26),
            dispatcher.id.label("dispatcher_id"),
            *payload_projection(connection, node.consumed_versions, _BINDING_BYTES),
            *payload_projection(connection, active.input_bindings, _BINDING_BYTES),
            *payload_projection(connection, active.usage_coverage, COVERAGE_BYTE_LIMIT),
            *payload_projection(
                connection, active.execution_request, MAX_REQUEST_DESCRIPTOR_BYTES
            ),
        )
        .select_from(
            run.join(
                graph_version,
                and_(
                    run.c.graph_version_id == graph_version.c.id,
                    run.c.graph_id == graph_version.c.graph_id,
                ),
            )
            .join(node_instance, node.run_id == run.c.id)
            .join(
                attempt,
                and_(
                    active.id == node.current_attempt_id,
                    active.node_instance_id == node.id,
                ),
            )
            .join(
                attempt_dispatcher,
                and_(
                    dispatcher.attempt_id == active.id,
                    dispatcher.lease_epoch == active.lease_epoch,
                    dispatcher.worker_id == active.worker_id,
                ),
            )
        )
        .where(
            run.c.namespace_id == namespace_id,
            run.c.id == run_id,
            run.c.status
            == (
                "running"
                if publishing or running
                else "failed"
                if failed_evaluation
                else "succeeded"
            ),
            node.kind == kind,
            node.status.in_(("queued", "running") if publishing else ("succeeded",)),
            active.status.in_(
                ("claimed", "submitted", "running", "finishing")
                if publishing
                else ("succeeded",)
            ),
        )
        .limit(MAX_EXPANDED_NODES + 1 if team_namespace is None or local_team else 2)
    )
    if (team_namespace is not None and not local_team) or not include_body:
        statement = statement.where(node.top_level.is_(True))
    if team_namespace is not None:
        if namespace_id != team_namespace or (kind != "agent" and not local_team):
            return ()
        statement = statement.where(
            select(run_account.c.run_id)
            .where(
                run_account.c.run_id == run.c.id,
                run_account.c.graph_id == run.c.graph_id,
            )
            .exists()
        )
    matches = (await connection.execute(statement)).mappings().all()
    limit = MAX_EXPANDED_NODES if team_namespace is None or local_team else 1
    if len(matches) > limit:
        raise AgentRecordsRefused()
    return tuple(matches)


async def read_agent_version(
    connection: AsyncConnection,
    namespace_id: str,
    target: RowMapping,
    limits: GraphVersionIdentityLimits,
) -> CheckedGraphVersionIdentity:
    pin = GraphVersionPin(
        required_text(target["graph_id"]),
        required_text(target["graph_version_id"]),
        _digest(target["execution_contract_digest"]),
    )
    version = await acquire_graph_version(
        connection,
        namespace_id,
        pin.graph_id,
        pin.version_id,
        max_encoded_bytes=limits.max_encoded_bytes,
    )
    if version is None:
        raise AgentRecordsRefused()
    return read_graph_version_identity(version, pin, limits=limits)


@dataclass(frozen=True, slots=True)
class SessionProfile:
    harness: str
    personal: bool
    local_team: bool = False
    tools_disabled: bool = False
    expected_model: str | None = None


def _report_topics(config: JsonObject) -> FeedbackTopics:
    topics = feedback_topics(_object(config.get("output_schema")))
    if topics is None:
        raise AgentRecordsRefused()
    return topics


async def _contracts(
    connection: AsyncConnection,
    namespace_id: str,
    target: RowMapping,
    limits: GraphVersionIdentityLimits,
    output_contract: tuple[JsonObject, ...] | None = None,
    summary_version: str | None = None,
    *,
    plan: "DagPlan | None" = None,
    team: bool,
    local_team: bool = False,
) -> tuple[
    dict[str, str],
    ReportTarget | AgentChain | None,
    SessionProfile,
    CheckedGraphVersionIdentity | None,
]:
    checked = (
        plan.version
        if plan is not None
        else await read_agent_version(connection, namespace_id, target, limits)
    )
    if _object(checked.values.ir.get("runtime")).get("runtime") != target["runtime"]:
        raise AgentRecordsRefused()
    outputs = checked.values.execution_contract.get("outputs")
    nodes = _object(_object(checked.values.ir.get("graph")).get("nodes"))
    name = required_text(target["node_path"])
    prefix = ["graph"]
    checked_step = team and plan is None and len(nodes) == len(KINDS)
    successor: ReportTarget | AgentChain | None = None
    if checked_step:
        document = GraphDocument.model_validate(checked.values.ir)
        if (
            plan is not None
            or checked_review(document) is None
            or await connection.scalar(
                select(graph.c.id).where(
                    graph.c.namespace_id == namespace_id,
                    graph.c.id == checked.pin.graph_id,
                    graph.c.name == document.graph.id,
                )
            )
            is None
            or not isinstance(outputs, list)
            or len(outputs) != 6
            or target["kind"] != "agent"
            or target["node_path"] != "classify"
            or target["number"] != 1
            or target["subgraph_attempt"] != 1
        ):
            raise AgentRecordsRefused()
        _check_agent_inputs(target, {})
    elif plan is not None:
        declared = personal_node(plan.graph, name)
        if not isinstance(declared, AgentNode | CommandNode):
            raise AgentRecordsRefused()
        ordinal = 1
        if "@" in name:
            owner, _, suffix = name.partition("@")
            wrapper = plan.graph.nodes.get(owner)
            if not isinstance(wrapper, SubgraphNode):
                raise AgentRecordsRefused()
            number, _, name = suffix.partition(".")
            ordinal = int(number)
            prefix.extend(["subgraphs", wrapper.config.body])
            nodes = object_at(checked.values.ir, [*prefix, "nodes"])
        if (
            target["subgraph_attempt"] != ordinal
            or target["number"] != target["attempt_count"]
            or target["graph_version_id"] != checked.pin.version_id
            or target["graph_id"] != checked.pin.graph_id
            or target["execution_contract_digest"]
            != checked.pin.execution_contract_digest
            or not isinstance(outputs, list)
            or declared.kind != target["kind"]
        ):
            raise AgentRecordsRefused()
        if not await retry_history_current(
            connection,
            namespace_id,
            required_text(target["node_id"]),
            target["number"],
            payload(target, "input_bindings", _BINDING_BYTES),
            personal_retry_policy(declared.retry),
            personal=not team,
        ):
            raise AgentRecordsRefused()
    else:
        if target["number"] != 1 and (
            team
            or local_team
            or target["number"] != target["attempt_count"]
            or not await retry_history_current(
                connection,
                namespace_id,
                required_text(target["node_id"]),
                target["number"],
                payload(target, "input_bindings", _BINDING_BYTES),
                personal_retry_policy(MISSING),
                personal=True,
            )
        ):
            raise AgentRecordsRefused()
        commands = [
            name
            for name, node in nodes.items()
            if _object(node).get("kind") == "command"
        ]
        review = inbox_step(nodes) is not None
        chain = None
        if len(nodes) == 2 and not commands and not review:
            document = read_document(
                checked.canonical_ir, TextBudget(limits.max_encoded_bytes)
            )
            chain = agent_chain(document.graph)
            if chain is None:
                raise AgentRecordsRefused()
        join = None
        if len(nodes) == 3:
            document = read_document(
                checked.canonical_ir, TextBudget(limits.max_encoded_bytes)
            )
            join = report_join(document.graph)
            if join is None:
                raise AgentRecordsRefused()
        agents = 2 if join is not None or chain is not None else 1
        if (
            not isinstance(outputs, list)
            or len(outputs) != (agents + len(commands)) * 2 + int(review)
            or _object(nodes.get(name)).get("kind") != target["kind"]
        ):
            raise AgentRecordsRefused()
        if join is not None or chain is not None:
            if target["subgraph_attempt"] != 1:
                raise AgentRecordsRefused()
            successor = join or chain
        elif len(nodes) == 4:
            document = read_document(
                checked.canonical_ir, TextBudget(limits.max_encoded_bytes)
            )
            branch = report_branch(document.graph)
            if branch is None:
                raise AgentRecordsRefused()
            if summary_version is not None or target["kind"] == "command":
                chosen = await selected_target(
                    connection,
                    required_text(target["run_id"]),
                    branch.owner,
                    (branch.positive, branch.negative),
                    consumed={branch.input_name: summary_version}
                    if summary_version is not None
                    else None,
                    source=(branch.agent, "summary")
                    if summary_version is not None
                    else None,
                )
                if chosen is None or (
                    target["kind"] == "command" and chosen != target["node_path"]
                ):
                    raise AgentRecordsRefused()
                bindings = _object(_object(nodes[chosen]).get("inputs"))
                name = next(mode.value for mode in ReportMode if mode.value in bindings)
                successor = ReportTarget(chosen, ((name, branch.agent),))
        elif len(nodes) == 2 and len(commands) == 1:
            path = commands[0]
            agent = next(name for name in nodes if name != path)
            declared = {
                key: value
                for key, value in _object(nodes[path]).items()
                if key not in ("source", "description")
            }
            if (
                declared != feedback_node(agent)
                or _object(nodes[agent]).get("kind") != "agent"
            ):
                raise AgentRecordsRefused()
            config = _object(_object(nodes[agent]).get("config"))
            successor = ReportTarget(
                path, ((ReportMode.RANK.value, agent),), _report_topics(config)
            )
        elif not review and (len(nodes) != 1 or commands):
            raise AgentRecordsRefused()
    output_path = [
        *prefix,
        "nodes",
        required_text(target["node_path"]).rpartition(".")[2],
        "outputs",
    ]
    selected: list[JsonObject] = []
    for item in outputs:
        path = _object(item).get("path")
        if isinstance(path, list) and path[:-1] == output_path:
            selected.append(_object(item))
    outputs = selected
    has_change = False
    if plan is not None:
        owner = personal_node(plan.graph, required_text(target["node_path"]))
        has_change = (
            isinstance(owner, AgentNode)
            and "change" in owner.outputs
            and owner.outputs["change"].type == "VcsRef"
        )
    if len(outputs) != 2 + int(has_change):
        raise AgentRecordsRefused()
    if output_contract is not None and (
        len(output_contract) != len(outputs)
        or not all(
            any(same_descriptor(dict(entry), output) for entry in output_contract)
            for output in outputs
        )
    ):
        raise AgentRecordsRefused()
    results: dict[str, str] = {}
    spec = _REPORT_OUTPUTS if target["kind"] == "command" else _OUTPUTS
    if plan is not None:
        node = personal_node(plan.graph, required_text(target["node_path"]))
        if not isinstance(node, AgentNode | CommandNode):
            raise AgentRecordsRefused()
        port = next(
            name
            for name, output in node.outputs.items()
            if output.type == "StructuredOutput"
        )
        spec = ((port, "StructuredOutput", MAX_JSON_BYTES), spec[1])
    for item in outputs:
        entry = _object(item)
        for name, kind, _ in (
            (*spec, ("change", "VcsRef", MAX_JSON_BYTES)) if has_change else spec
        ):
            if (
                entry.get("path") == [*output_path, name]
                and _object(entry.get("contract")).get("declared_type") == kind
            ):
                results[name] = _digest(entry.get("contract_digest"))
    if len(results) != len(outputs):
        raise AgentRecordsRefused()
    config = _object(_object(nodes[output_path[-2]]).get("config"))
    harness = required_text(config.get("harness")) if target["kind"] == "agent" else ""
    tools_disabled = target["kind"] == "agent" and config.get("tools") is False
    if tools_disabled and (team or harness not in ("codex", "pi")):
        raise AgentRecordsRefused()
    expected_model = (
        required_text(config.get("model"))
        if tools_disabled and harness == "pi"
        else None
    )
    profile = SessionProfile(
        harness, not team, local_team, tools_disabled, expected_model
    )
    return results, successor, profile, checked if checked_step else None


def _validation(
    target: RowMapping,
    artifacts: tuple[AgentArtifact, AgentArtifact],
    rules: AgentRecordRules,
    profile: SessionProfile,
) -> JsonObject:
    descriptor = ClaimRequestDescriptor.model_validate(
        payload(target, "execution_request", MAX_REQUEST_DESCRIPTOR_BYTES)
    )
    if (
        descriptor.digest != descriptor.storage_ref.address.payload_digest
        or descriptor.retention_class != "combined"
        or descriptor.payload_state != "present"
    ):
        raise AgentRecordsRefused()
    if target["kind"] == "command":
        revision = _digest(artifacts[0].validation_result.get("script_revision"))
        return {
            "outcome": "valid",
            "script_revision": revision,
            "execution_contract_digest": _digest(target["execution_contract_digest"]),
            "worker_id": required_text(target["worker_id"]),
            "attempt_id": required_text(target["attempt_id"]),
            "source_binding_digest": report_digest(
                descriptor.digest, artifacts[0].digest, artifacts[1].digest
            ),
            "report_digest": _digest(artifacts[0].digest),
            "result_digest": _digest(artifacts[1].digest),
        }
    model = required_text(artifacts[0].validation_result.get("model"))
    if profile.expected_model is not None and profile.expected_model != model:
        raise AgentRecordsRefused()
    source = rules.source_digest(
        required_text(target["attempt_id"]),
        required_text(target["node_path"]),
        descriptor.digest,
        model,
        artifacts[0].digest,
        artifacts[1].digest,
        profile.harness,
        profile.tools_disabled,
    )
    change = artifacts[0].change
    return {
        **(
            {
                "change_digest": _digest(change.digest),
                "patch_sha256": _digest(change.validation_result.get("patch_sha256")),
            }
            if change
            else {}
        ),
        "outcome": "valid",
        "model": model,
        "execution_contract_digest": _digest(target["execution_contract_digest"]),
        "worker_id": required_text(target["worker_id"]),
        "attempt_id": required_text(target["attempt_id"]),
        "source_binding_digest": _digest(source),
        "summary_digest": _digest(artifacts[0].digest),
        "session_digest": _digest(artifacts[1].digest),
    }


def _all_outputs(
    artifacts: tuple[AgentArtifact, AgentArtifact],
) -> tuple[AgentArtifact, ...]:
    change = artifacts[0].change
    return artifacts if change is None else (*artifacts, change)


def _check(
    target: RowMapping,
    run_id: str,
    artifacts: tuple[AgentArtifact, AgentArtifact],
    contracts: dict[str, str],
) -> None:
    spec = _REPORT_OUTPUTS if target["kind"] == "command" else _OUTPUTS
    change = artifacts[0].change
    if ("change" in contracts and len(contracts) == 3) != (change is not None):
        raise AgentRecordsRefused()
    port = next(
        name
        for name in contracts
        if name != spec[1][0] and (change is None or name != "change")
    )
    expected = ((port, "StructuredOutput", MAX_JSON_BYTES), spec[1])
    for item, (name, kind, maximum) in zip(
        _all_outputs(artifacts),
        (*expected, ("change", "VcsRef", MAX_JSON_BYTES))
        if change is not None
        else expected,
        strict=True,
    ):
        if (
            item.run_id != run_id
            or item.attempt_id != target["attempt_id"]
            or item.output_name != name
            or item.type_name != kind
            or item.contract_digest != contracts[name]
            or item.digest != item.payload_digest
            or type(item.size) is not int
            or not 0 < item.size <= maximum
            or item.digest_selection != {"fields": [""]}
        ):
            raise AgentRecordsRefused()
        try:
            ref = ContentRef.model_validate_json(item.storage_ref)
        except ValueError:
            raise_safe(AgentRecordsRefused())
        if (
            ref.address.payload_digest != "sha256:" + _digest(item.payload_digest)
            or ref.total_size != item.size
            or ref.canonical_bytes().decode("ascii") != item.storage_ref
        ):
            raise AgentRecordsRefused()


def _artifact(row: RowMapping) -> AgentArtifact:
    return AgentArtifact(
        version_id=required_text(row["id"]),
        run_id=required_text(row["run_id"]),
        attempt_id=required_text(row["attempt_id"]),
        output_name=required_text(row["output_name"]),
        type_name=required_text(row["type_name"]),
        contract_digest=_digest(row["contract_digest"]),
        digest=_digest(row["digest"]),
        payload_digest=_digest(row["payload_digest"]),
        size=row["size"],
        storage_ref=required_text(row["storage_ref"]),
        validation_result=_object(payload(row, "validation_result", _CHECK_BYTES)),
        digest_selection=_object(payload(row, "digest_selection", _CHECK_BYTES)),
    )


async def branch_output(
    connection: AsyncConnection, version_id: str
) -> tuple[str, str, str, str, int, str]:
    saved = artifact_version.c
    row = (
        await connection.execute(
            select(
                run.c.namespace_id,
                saved.run_id,
                saved.attempt_id,
                bounded_text(connection, saved.storage_ref, 8192),
                saved.size,
                bounded_text(connection, saved.payload_digest, 64),
            )
            .select_from(artifact_version.join(run, run.c.id == saved.run_id))
            .where(
                saved.id == version_id,
                saved.type_name == "StructuredOutput",
                saved.status == "published",
                saved.payload_state == "present",
                saved.size.between(1, MAX_JSON_BYTES),
                run.c.status == "running",
            )
        )
    ).one_or_none()
    if row is None:
        raise AgentRecordsRefused()
    return (
        required_text(row[0]),
        required_text(row[1]),
        required_text(row[2]),
        required_text(row[3]),
        row[4],
        _digest(row[5]),
    )


def _pair_statement(connection: AsyncConnection) -> Select[*tuple[object, ...]]:
    saved = artifact_version.c
    node_id = bindparam("node_id", type_=saved.node_instance_id.type)
    return (
        select(
            saved.id,
            saved.run_id,
            saved.attempt_id,
            bounded_text(connection, saved.output_name, 64),
            bounded_text(connection, saved.type_name, 32),
            bounded_text(connection, saved.contract_digest, 64),
            bounded_text(connection, saved.digest, 64),
            bounded_text(connection, saved.payload_digest, 64),
            *scalar_projection(connection, saved.size, 32),
            bounded_text(connection, saved.status, 32),
            bounded_text(connection, saved.payload_state, 32),
            bounded_text(connection, saved.worker_id, 256),
            bounded_text(connection, saved.storage_ref, 2048),
            *payload_projection(connection, saved.validation_result, _CHECK_BYTES),
            *payload_projection(connection, saved.digest_selection, _CHECK_BYTES),
        )
        .where(saved.node_instance_id == node_id)
        .limit(4)
    )


async def _pair(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    target: RowMapping,
    rules: AgentRecordRules,
    plan: "DagPlan | None" = None,
    *,
    reviewing: bool = False,
    statement: Select[*tuple[object, ...]] | None = None,
) -> (
    tuple[
        tuple[AgentArtifact, AgentArtifact],
        ReportTarget | AgentChain | None,
        SessionProfile,
    ]
    | None
):
    if statement is None:
        statement = _pair_statement(connection)
    parameters = {"node_id": target["node_id"]}
    rows = (await connection.execute(statement, parameters)).mappings().all()
    if not rows:
        return None
    if len(rows) not in (2, 3) or any(
        row["status"] != "published"
        or row["payload_state"] not in ("present", "missing", "expired")
        or row["worker_id"] != target["worker_id"]
        for row in rows
    ):
        raise AgentRecordsRefused()
    items = {row["output_name"]: _artifact(row) for row in rows}
    first, second = (
        ("report", "result") if target["kind"] == "command" else ("summary", "session")
    )
    if plan is not None:
        first = next(
            (
                key
                for key, item in items.items()
                if item.type_name == "StructuredOutput"
            ),
            "",
        )
    change = items.pop("change", None) if len(rows) == 3 else None
    if len(rows) != len(items) + int(change is not None) or items.keys() != {
        first,
        second,
    }:
        raise AgentRecordsRefused()
    artifacts = (replace(items[first], change=change), items[second])
    contracts, successor, profile, checked = await _contracts(
        connection,
        namespace_id,
        target,
        rules.limits,
        plan=plan,
        team=rules.team_namespace is not None,
        local_team=rules.local_team,
        summary_version=artifacts[0].version_id if target["kind"] == "agent" else None,
    )
    _check(target, run_id, artifacts, contracts)
    expected = _validation(target, artifacts, rules, profile)
    if any(item.validation_result != expected for item in artifacts):
        raise AgentRecordsRefused()
    if change is not None:
        try:
            patches = await read_patches(
                connection, namespace_id, run_id, change.attempt_id
            )
        except ValueError:
            raise AgentRecordsRefused() from None
        if (
            len(patches) != 1
            or change.validation_result != expected
            or expected["patch_sha256"] != patches[0].sha256
        ):
            raise AgentRecordsRefused()
        record = patches[0]
        owner = (
            personal_node(plan.graph, required_text(target["node_path"]))
            if plan
            else None
        )
        if not isinstance(owner, AgentNode):
            raise AgentRecordsRefused()
        workspace = pinned_workspace(
            owner.config.model_dump(mode="json", by_alias=True)
        )
        if workspace is None or record.base_rev != await read_revision(
            connection, run_id, workspace.repo, workspace.rev
        ):
            raise AgentRecordsRefused()
        if record.present:
            digest = sha256()
            try:
                for offset in range(0, max(1, record.size_bytes), CHUNK_BYTES):
                    digest.update(await read_patch_chunk(connection, record, offset))
            except ValueError:
                raise AgentRecordsRefused() from None
            if digest.hexdigest() != record.sha256:
                raise AgentRecordsRefused()
    if any(row["payload_state"] != "present" for row in rows):
        raise AgentPayloadMissing()
    if checked is not None:
        if rules.team_namespace != namespace_id:
            raise AgentRecordsRefused()
        summary = artifacts[0]
        facts = await read_quote(
            connection,
            RunInputBinding(
                namespace_id, checked.pin.graph_id, checked.pin.version_id, run_id
            ),
            required_text(summary.version_id),
            summary.digest,
            reviewing=reviewing,
            checked=checked,
        )
        artifacts = (replace(summary, facts=facts), artifacts[1])
    return artifacts, successor, profile


def checked_session_metadata(
    session: JsonObject,
    *,
    harness: str,
    image_digest: str | None = None,
    personal: bool = False,
) -> JsonObject:
    metadata = _object(session.get("metadata"))
    denials = _object(session.get("denials"))
    turns = metadata.get("turns")
    maximum = (
        MAX_PERSONAL_TURNS
        if personal and harness in ("pi", "claude") and image_digest is None
        else 1
    )
    if (
        harness not in ("codex", "pi")
        and not (harness == "claude" and (personal or image_digest is not None))
        or metadata.get("harness") != harness
        or _object(metadata.get("provenance")).get("image_digest") != image_digest
        or metadata.get("stop_reason") != "completed"
        or type(turns) is not int
        or not 1 <= turns <= maximum
        or denials.get("complete") is not True
        or type(denials.get("total")) is not int
        or denials["total"] != 0
        or denials.get("items") != []
    ):
        raise AgentRecordsRefused()
    return metadata


def docker_session_image(
    recovery: HeartbeatRecovery | None,
    *,
    attempt_id: str,
    domain_id: str,
    request_digest: str,
) -> str:
    worker = None if recovery is None else recovery.worker
    if (
        worker is None
        or worker.termination is not None
        or (normal := worker.normal_completion) is None
        or normal.attempt_id != attempt_id
        or normal.execution_domain_id != domain_id
        or normal.container is None
        or normal.container.oom_killed
        or normal.container.labels.request_digest != request_digest
    ):
        raise AgentRecordsRefused()
    return normal.container.image_digest


def _usage(
    target: RowMapping,
    session: JsonObject,
    model: str,
    rows: tuple[StoredUsage, ...],
    coverage: UsageCoverage,
    billing: BillingClass,
    profile: SessionProfile,
) -> tuple[UsageRow, ...]:
    image_digest = None
    if target["runtime"] == "docker":
        if billing != "api_key":
            raise AgentRecordsRefused()
        request = ClaimRequestDescriptor.model_validate(
            payload(target, "execution_request", MAX_REQUEST_DESCRIPTOR_BYTES)
        )
        image_digest = docker_session_image(
            HeartbeatRecovery.model_validate(
                payload(target, "recovery", HEARTBEAT_VALUE_BYTES)
            ),
            attempt_id=target["attempt_id"],
            domain_id=target["execution_domain_id"],
            request_digest=request.digest,
        )
    metadata = checked_session_metadata(
        session,
        harness=profile.harness,
        image_digest=image_digest,
        personal=(profile.personal and billing == "subscription")
        or (profile.local_team and billing == "api_key"),
    )
    if (
        (profile.tools_disabled and metadata.get("turns") != 1)
        or _object(metadata.get("provenance")).get("worker_id") != target["worker_id"]
        or metadata.get("price_table_id") != target["price_table_id"]
        or metadata.get("billing_class") != billing
        or metadata.get("usage_coverage") != coverage.model_dump(mode="json")
        or any(
            row.dispatcher_id != target["dispatcher_id"]
            or row.row.model != model
            or row.row.billing_class != billing
            for row in rows
        )
        or metadata.get("usage")
        != [
            {
                **row.row.model_dump(mode="json", exclude={"source"}),
                "usd_estimate": row.usd_estimate,
            }
            for row in rows
        ]
    ):
        raise AgentRecordsRefused()
    return tuple(
        UsageRow.model_validate(
            {**row.row.model_dump(exclude={"source"}), "source": {}}
        )
        for row in rows
    )


@dataclass(frozen=True, slots=True, repr=False)
class SavedAgentRecords:
    target: RowMapping
    artifacts: tuple[AgentArtifact, AgentArtifact]
    rows: tuple[StoredUsage, ...]
    coverage: UsageCoverage
    successor: ReportTarget | AgentChain | None
    billing: BillingClass
    profile: SessionProfile

    def request(self) -> ClaimRequestDescriptor:
        return ClaimRequestDescriptor.model_validate(
            payload(self.target, "execution_request", MAX_REQUEST_DESCRIPTOR_BYTES)
        )

    def usage(self, session: JsonObject) -> tuple[UsageRow, ...]:
        return _usage(
            self.target,
            session,
            required_text(self.artifacts[0].validation_result["model"]),
            self.rows,
            self.coverage,
            self.billing,
            self.profile,
        )


async def read_agent_records(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    rules: AgentRecordRules,
    *,
    running: bool = False,
    failed_evaluation: bool = False,
) -> tuple[SavedAgentRecords, ...]:
    targets = await _targets(
        connection,
        namespace_id,
        run_id,
        running=running,
        failed_evaluation=failed_evaluation,
        team_namespace=rules.team_namespace,
        local_team=rules.local_team,
    )
    records: dict[str, SavedAgentRecords] = {}
    for target in targets:
        pair = await _pair(
            connection, namespace_id, run_id, target, rules, reviewing=running
        )
        if pair is None:
            if len(targets) == 1:
                return ()
            raise AgentRecordsRefused()
        attempt_id = required_text(target["attempt_id"])
        path = required_text(target["node_path"])
        if path in records:
            raise AgentRecordsRefused()
        if failed_evaluation and (pair[0][0].facts is None or pair[0][0].facts.matched):
            raise AgentRecordsRefused()
        records[path] = SavedAgentRecords(
            target,
            pair[0],
            await read_attempt_usage(connection, namespace_id, attempt_id),
            UsageCoverage.model_validate(
                payload(target, "usage_coverage", COVERAGE_BYTE_LIMIT)
            ),
            pair[1],
            rules.billing,
            pair[2],
        )
    if not records:
        return ()
    successor = next(iter(records.values())).successor
    if successor is None:
        if len(records) != 1:
            raise AgentRecordsRefused()
        return tuple(records.values())
    if isinstance(successor, AgentChain):
        order = (
            (successor.producer,) if running else (successor.producer, successor.path)
        )
        if (
            (rules.team_namespace is not None and not rules.local_team)
            or records.keys() != set(order)
            or any(item.successor != successor for item in records.values())
        ):
            raise AgentRecordsRefused()
        first = records[successor.producer]
        _check_agent_inputs(first.target, {})
        if not running:
            terminal = records[successor.path]
            version = required_text(first.artifacts[0].version_id)
            _check_agent_inputs(terminal.target, {"draft": version})
            lineage = artifact_lineage.c
            outputs = tuple(item.version_id for item in terminal.artifacts)
            rows = await connection.execute(
                select(
                    lineage.artifact_version_id,
                    bounded_text(connection, lineage.input_name, 64),
                    lineage.consumed_artifact_version_id,
                    bounded_text(connection, lineage.relation, 32),
                )
                .where(
                    lineage.artifact_version_id.in_(
                        [
                            item.version_id
                            for item in (*first.artifacts, *terminal.artifacts)
                        ]
                    )
                )
                .limit(3)
            )
            if set(rows) != {
                (output, "draft", version, "consumed") for output in outputs
            }:
                raise AgentRecordsRefused()
        return tuple(records[path] for path in order)
    if (
        (rules.team_namespace is not None and not rules.local_team)
        or records.keys() != {path for _, path in successor.producers}
        or any(item.successor != successor for item in records.values())
    ):
        raise AgentRecordsRefused()
    return tuple(records[path] for _, path in successor.producers)


def _check_agent_inputs(target: RowMapping, versions: dict[str, str]) -> None:
    inputs = read_attempt_inputs(
        payload(target, "input_bindings", _CHECK_BYTES),
        {name: {} for name in versions},
    )
    if {
        item.name: item.artifact_version_id for item in inputs.entries
    } != versions or payload(target, "consumed_versions", _CHECK_BYTES) != versions:
        raise AgentRecordsRefused()


async def read_draft_source(
    connection: AsyncConnection,
    claim: ClaimSystem,
    rules: AgentRecordRules,
    descriptor: ClaimRequestDescriptor | None,
) -> tuple[SavedAgentRecords, SummarySource]:
    if rules.team_namespace is not None and not rules.local_team:
        raise AgentRecordsRefused()
    targets = await _targets(
        connection,
        claim.namespace_id,
        claim.run_id,
        publishing=True,
        team_namespace=rules.team_namespace,
        local_team=rules.local_team,
    )
    if (
        len(targets) != 1
        or targets[0]["attempt_id"] != claim.attempt_id
        or targets[0]["dispatcher_id"] != claim.dispatcher_id
        or targets[0]["node_path"] != claim.node_path
    ):
        raise AgentRecordsRefused()
    if (
        descriptor is not None
        and ClaimRequestDescriptor.model_validate(
            payload(targets[0], "execution_request", MAX_REQUEST_DESCRIPTOR_BYTES)
        )
        != descriptor
    ):
        raise AgentRecordsRefused()
    return await _bound_draft(connection, claim, rules, targets[0])


async def _bound_draft(
    connection: AsyncConnection,
    claim: ClaimSystem,
    rules: AgentRecordRules,
    target: RowMapping,
) -> tuple[SavedAgentRecords, SummarySource]:
    records = await read_agent_records(
        connection, claim.namespace_id, claim.run_id, rules, running=True
    )
    if len(records) != 1 or not isinstance(records[0].successor, AgentChain):
        raise AgentRecordsRefused()
    source = await summary_source(connection, claim.namespace_id, claim.run_id, records)
    if source.node_path != claim.node_path:
        raise AgentRecordsRefused()
    _check_agent_inputs(target, {"draft": source.inputs[0].version_id})
    return records[0], source


async def summary_source(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    saved: tuple[SavedAgentRecords, ...],
) -> SummarySource:
    if (
        not saved
        or (successor := saved[0].successor) is None
        or len(saved) != len(successor.producers)
    ):
        raise AgentRecordsRefused()
    target = saved[0].target
    version = required_text(target["graph_version_id"])
    binding = RunInputBinding(
        namespace_id, required_text(target["graph_id"]), version, run_id
    )
    params = await acquire_run_input_on_connection(
        connection,
        binding,
        RunInputField.PARAMS,
        _AGENT_INPUT_LIMITS,
    )
    if params is None:
        raise AgentRecordsRefused()
    inputs: list[SummaryReference] = []
    for (name, path), record in zip(successor.producers, saved, strict=True):
        summary = record.artifacts[0]
        identity = required_text(summary.version_id)
        if (
            not is_identifier(identity)
            or summary.run_id != run_id
            or record.target["graph_version_id"] != version
            or record.target["node_path"] != path
        ):
            raise AgentRecordsRefused()
        inputs.append(
            SummaryReference(name, path, summary.attempt_id, identity, summary.digest)
        )
    return SummarySource(
        run_id,
        version,
        successor.path,
        tuple(inputs),
        decode_run_input_value(params, max_bytes=_AGENT_INPUT_LIMITS.params),
        topics=successor.topics if isinstance(successor, ReportTarget) else None,
    )


def _verify_report_source(
    target: RowMapping, source: SummarySource, revision: str
) -> None:
    descriptor = ClaimRequestDescriptor.model_validate(
        payload(target, "execution_request", MAX_REQUEST_DESCRIPTOR_BYTES)
    )
    request = source.report_request(required_text(target["attempt_id"]), revision)
    if source.bound is None:
        inputs = read_attempt_inputs(
            payload(target, "input_bindings", _CHECK_BYTES),
            {item.name: {"optional": False} for item in source.inputs},
        )
        if inputs.claim_map() != source.artifacts():
            raise AgentRecordsRefused()
    if (
        target["node_path"] != source.node_path
        or target["graph_version_id"] != source.graph_version_id
        or descriptor.digest != "sha256:" + sha256(request).hexdigest()
        or descriptor.storage_ref.total_size != len(request)
    ):
        raise AgentRecordsRefused()


@dataclass(frozen=True, slots=True, repr=False)
class SavedReport:
    source: SummarySource
    report: AgentArtifact
    receipt: AgentArtifact


async def read_report_records(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    saved: tuple[SavedAgentRecords, ...],
    rules: AgentRecordRules,
) -> SavedReport:
    source = await summary_source(connection, namespace_id, run_id, saved)
    targets = await _targets(
        connection,
        namespace_id,
        run_id,
        team_namespace=rules.team_namespace,
        local_team=rules.local_team,
        kind="command",
    )
    if not targets:
        raise AgentRecordsRefused()
    target = targets[0]
    result = await _pair(connection, namespace_id, run_id, target, rules)
    if result is None or result[1] != saved[0].successor:
        raise AgentRecordsRefused()
    report, receipt = result[0]
    _verify_report_source(
        target, source, _digest(report.validation_result.get("script_revision"))
    )
    return SavedReport(source, report, receipt)


def _verified_payload(item: AgentArtifact) -> bytes:
    data = item.payload
    if (
        type(data) is not bytes
        or len(data) != item.size
        or sha256(data).hexdigest() != item.payload_digest
    ):
        raise AgentRecordsRefused()
    return data


def _inline_preview(data: bytes) -> JsonValue:
    value = decode_strict_json(data, PREVIEW_MAX_BYTES, ARTIFACT_JSON_MAX_DEPTH)
    if isinstance(value, JsonRefusal):
        return None
    try:
        return parse_value(
            value, ARTIFACT_JSON_MAX_DEPTH, 1, CanonicalBudget(PREVIEW_MAX_BYTES)
        )
    except JsonShapeError:
        return None


async def publish_agent_records(
    connection: AsyncConnection,
    publication: AgentPublication,
    artifacts: tuple[AgentArtifact, AgentArtifact],
    rules: AgentRecordRules,
    clock: Clock,
    identifiers: IdentifierGenerator,
) -> None:
    claim = publication.claim
    try:
        targets = await _targets(
            connection,
            claim.namespace_id,
            claim.run_id,
            publishing=True,
            team_namespace=rules.team_namespace,
            local_team=rules.local_team,
            kind=publication.kind,
            include_body=rules.team_namespace is None or rules.local_team,
        )
        target = next(
            (row for row in targets if row["attempt_id"] == claim.attempt_id), None
        )
        if (
            target is None
            or len(artifacts) != 2
            or target["node_path"] != claim.node_path
            or target["worker_id"] != claim.current_grant.worker_id
            or target["dispatcher_id"] != claim.dispatcher_id
            or target["price_table_id"] != publication.price_table_id
            or target["graph_version_id"] != publication.graph_version_id
            or target["execution_contract_digest"]
            != publication.execution_contract_digest
            or await connection.scalar(
                select(artifact_version.c.id)
                .where(artifact_version.c.node_instance_id == target["node_id"])
                .limit(1)
            )
            is not None
        ):
            raise AgentRecordsRefused()
        plan = await _dag_plan(connection, claim.namespace_id, target, rules)
        contracts, successor, profile, _ = await _contracts(
            connection,
            claim.namespace_id,
            target,
            rules.limits,
            publication.output_contract,
            plan=plan,
            team=rules.team_namespace is not None,
            local_team=rules.local_team,
        )
        if (
            plan is None
            and len(targets) > 1
            and (
                successor is None
                or len(successor.producers) != 2
                or {row["node_path"] for row in targets}
                != {path for _, path in successor.producers}
            )
        ):
            raise AgentRecordsRefused()
        _check(target, claim.run_id, artifacts, contracts)
        validation = _validation(target, artifacts, rules, profile)
        expected = {
            key: validation[key]
            for key in (
                "outcome",
                "execution_contract_digest",
                "worker_id",
                "script_revision" if publication.kind == "command" else "model",
            )
        }
        if publication.source_binding_digest != validation[
            "source_binding_digest"
        ] or any(item.validation_result != expected for item in artifacts):
            raise AgentRecordsRefused()
        structured = _verified_payload(artifacts[0])
        data = _verified_payload(artifacts[1])
        lineage_source: SummarySource | None = None
        if plan is not None:
            snapshot = await _dag_records(
                connection, claim.namespace_id, claim.run_id, plan, rules, target
            )
            lineage_source = snapshot.sources[claim.node_path]
            bound = artifacts[0].draft_source
            if (
                bound != lineage_source
                or bound is None
                or not same_descriptor(bound.params, lineage_source.params)
            ):
                raise AgentRecordsRefused()
            for staged in bound.branch_values:
                previous = snapshot.records.get(staged.producer)
                if (
                    previous is None
                    or previous.artifacts[0].branch_value(
                        staged.producer, staged.payload
                    )
                    != staged
                ):
                    raise AgentRecordsRefused()
            published = (
                bound.branch_pending & snapshot.branch_sources & snapshot.records.keys()
            )
            if published:
                raise BranchSourcesPublished(
                    {
                        name: snapshot.records[name].artifacts[0]
                        for name in sorted(published)
                    }
                )
            if publication.kind == "command":
                _verify_report_source(
                    target, lineage_source, _digest(validation["script_revision"])
                )
        elif publication.kind == "command":
            saved = await read_agent_records(
                connection, claim.namespace_id, claim.run_id, rules, running=True
            )
            lineage_source = await summary_source(
                connection, claim.namespace_id, claim.run_id, saved
            )
            _verify_report_source(
                target, lineage_source, _digest(validation["script_revision"])
            )
        if publication.kind == "agent":
            if isinstance(successor, AgentChain):
                if rules.team_namespace is not None and not rules.local_team:
                    raise AgentRecordsRefused()
                if target["node_path"] == successor.path:
                    producer, lineage_source = await _bound_draft(
                        connection, claim, rules, target
                    )
                    draft = artifacts[0].draft_source
                    if (
                        draft is None
                        or draft != lineage_source
                        or not same_descriptor(draft.params, lineage_source.params)
                        or producer.successor != successor
                    ):
                        raise AgentRecordsRefused()
                else:
                    _check_agent_inputs(target, {})
            _usage(
                target,
                parse_agent_session_json(data).value,
                required_text(validation["model"]),
                await read_attempt_usage(
                    connection, claim.namespace_id, claim.attempt_id
                ),
                UsageCoverage.model_validate(
                    payload(target, "usage_coverage", COVERAGE_BYTE_LIMIT)
                ),
                rules.billing,
                profile,
            )
        all_outputs = _all_outputs(artifacts)
        if artifacts[0].change is not None:
            change = artifacts[0].change
            _verified_payload(change)
            _digest(change.validation_result.get("patch_sha256"))
        now = clock.now()
        artifact_ids = tuple(identifiers.new() for _ in all_outputs)
        await connection.execute(
            insert(artifact_version).values(
                [
                    {
                        "id": artifact_id,
                        "run_id": item.run_id,
                        "node_instance_id": target["node_id"],
                        "attempt_id": item.attempt_id,
                        "output_name": item.output_name,
                        "type_name": item.type_name,
                        "contract_digest": item.contract_digest,
                        "validation_result": validation,
                        "digest_selection": item.digest_selection,
                        "digest": item.digest,
                        "storage_ref": item.storage_ref,
                        "size": item.size,
                        "inline": _inline_preview(structured)
                        if item.type_name == "StructuredOutput"
                        else None,
                        "payload_digest": item.payload_digest,
                        "status": "published",
                        "payload_state": "present",
                        "worker_id": target["worker_id"],
                        "created_at": now,
                        "updated_at": now,
                    }
                    for artifact_id, item in zip(artifact_ids, all_outputs, strict=True)
                ]
            )
        )
        if lineage_source is not None and lineage_source.inputs:
            await connection.execute(
                insert(artifact_lineage).values(
                    [
                        {
                            "artifact_version_id": output,
                            "input_name": item.name,
                            "consumed_artifact_version_id": item.version_id,
                            "relation": _relation(claim.node_path, item.node_path),
                            "created_at": now,
                            "updated_at": now,
                        }
                        for output in (
                            artifact_ids
                            if publication.kind == "agent" or plan is not None
                            else artifact_ids[:1]
                        )
                        for item in lineage_source.inputs
                    ]
                )
            )
    except (
        CostReadRefused,
        GraphValueRejected,
        SQLAlchemyError,
        ValidationError,
        AgentSessionValidationError,
        AttemptInputsRejected,
        RunInputValueRejected,
    ):
        raise_safe(AgentRecordsRefused())


@dataclass(frozen=True, slots=True, repr=False)
class DagPlan:
    graph: Graph
    version: CheckedGraphVersionIdentity
    nodes: tuple[ReadinessNode, ...]
    owners: dict[str, RowMapping]
    legacy_parameter: str | None


@dataclass(frozen=True, slots=True, repr=False)
class DagRecords:
    sources: dict[str, SummarySource]
    records: dict[str, SavedAgentRecords]
    sinks: tuple[str, ...]
    legacy_parameter: str | None
    branch_sources: frozenset[str]


async def _dag_owners(
    connection: AsyncConnection, run_id: str
) -> dict[str, RowMapping]:
    node = node_instance.c
    states = (
        (
            await connection.execute(
                select(
                    node.id,
                    node.top_level,
                    node.subgraph_attempt,
                    bounded_text(connection, node.node_path, 132),
                    bounded_text(connection, node.status, 32),
                    bounded_text(connection, node.kind, 32),
                    node.attempt_count,
                    node.current_attempt_id,
                )
                .where(node.run_id == run_id)
                .limit(MAX_EXPANDED_NODES + 1)
            )
        )
        .mappings()
        .all()
    )
    owners = {required_text(row["node_path"]): row for row in states}
    if len(owners) != len(states) or len(states) > MAX_EXPANDED_NODES:
        raise AgentRecordsRefused()
    return owners


async def _dag_plan(
    connection: AsyncConnection,
    namespace_id: str,
    target: RowMapping,
    rules: AgentRecordRules,
    *,
    replay: bool = False,
) -> DagPlan | None:
    if rules.team_namespace is not None and not rules.local_team:
        return None
    version = await read_agent_version(connection, namespace_id, target, rules.limits)
    graph = read_document(
        version.canonical_ir, TextBudget(rules.limits.max_encoded_bytes)
    ).graph
    parameter = legacy_parameter(graph)
    if parameter is not None:
        agent = next(
            node for node in graph.nodes.values() if isinstance(node, AgentNode)
        )
        if len(graph.nodes) == 2:
            if not replay:
                return None
        elif parameter == "data" and agent.trigger_rule is MISSING:
            return None
        elif not replay and dag_issue(graph) is not None:
            return None
    elif not general_graph(graph) or agent_chain(graph) is not None:
        return None
    owners = await _dag_owners(connection, required_text(target["run_id"]))
    skipped = frozenset(
        name
        for name, row in owners.items()
        if replay
        and row["top_level"]
        and row["status"] == "skipped"
        and row["attempt_count"] == 0
        and row["current_attempt_id"] is None
    )
    previous_routes = (
        parameter is None
        and dag_issue(graph, replay_skipped=skipped, recorded_batches=replay)
        is not None
    )
    if previous_routes and (
        not replay
        or dag_issue(graph, replay_skipped=skipped, recorded_routes=True) is not None
    ):
        raise AgentRecordsRefused()
    pin = version.pin
    scope = GraphResourceScope(namespace_id, pin.graph_id, pin.version_id)
    recorded = frozenset(
        name
        for name, row in owners.items()
        if row["top_level"]
        and row["status"] == "succeeded"
        and row["attempt_count"] > 0
        and row["current_attempt_id"] is not None
    )
    readiness = graph_readiness(
        scope,
        pin,
        graph,
        replay_skipped=skipped,
        recorded=recorded,
        recorded_routes=previous_routes,
        recorded_batches=replay,
    )
    return DagPlan(graph, version, readiness.nodes, owners, parameter)


async def read_dag(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    rules: AgentRecordRules,
    claim: ClaimSystem | None = None,
    kind: str = "agent",
    descriptor: ClaimRequestDescriptor | None = None,
) -> DagRecords | None:
    if rules.team_namespace is not None and not rules.local_team:
        return None
    targets = await _targets(
        connection,
        namespace_id,
        run_id,
        publishing=claim is not None,
        team_namespace=rules.team_namespace,
        local_team=rules.local_team,
        kind=kind,
        include_body=True,
    )
    if claim is None and not targets:
        targets = await _targets(
            connection,
            namespace_id,
            run_id,
            team_namespace=rules.team_namespace,
            local_team=rules.local_team,
            kind="command",
            include_body=True,
        )
    if claim is None:
        if not targets:
            return None
        target = targets[0]
    else:
        target = next(
            (row for row in targets if row["attempt_id"] == claim.attempt_id), None
        )
        if (
            target is None
            or target["dispatcher_id"] != claim.dispatcher_id
            or target["node_path"] != claim.node_path
        ):
            raise AgentRecordsRefused()
        if (
            descriptor is not None
            and ClaimRequestDescriptor.model_validate(
                payload(target, "execution_request", MAX_REQUEST_DESCRIPTOR_BYTES)
            )
            != descriptor
        ):
            raise AgentRecordsRefused()
    plan = await _dag_plan(
        connection, namespace_id, target, rules, replay=claim is None
    )
    if plan is None:
        return None
    return await _dag_records(
        connection, namespace_id, run_id, plan, rules, target if claim else None
    )


def _relation(consumer: str, producer: str) -> str:
    if "@" in consumer and consumer.partition(".")[0] != producer.partition(".")[0]:
        return "reused_invariant"
    return "consumed"


def _iteration_occurrences(
    nodes: tuple[ReadinessNode, ...], iteration: BodyIteration
) -> Iterator[ReadinessNode]:
    paths = {
        node.path: replace(iteration, number=1).path(node.path)
        if node.invariant
        else node.instance_path
        for node in nodes
    }
    for child in nodes:
        if iteration.number > 1 and child.invariant:
            continue
        yield replace(
            child,
            path=child.instance_path,
            predecessors=tuple(paths[key] for key in child.predecessors),
            inputs=tuple(
                replace(entry, producer=paths.get(entry.producer, entry.producer))
                for entry in child.inputs
            ),
        )


def _expand_subgraph(
    plan: DagPlan, scope: GraphResourceScope, path: str, ordered: list[ReadinessNode]
) -> tuple[str, str] | None:
    owner = plan.owners.get(path)
    wrapper = plan.graph.nodes[path]
    if (
        owner is None
        or not isinstance(wrapper, SubgraphNode)
        or plan.graph.subgraphs is MISSING
    ):
        raise AgentRecordsRefused()
    body = plan.graph.subgraphs[wrapper.config.body]
    latest = owner["subgraph_attempt"]
    if (
        body.retry is MISSING
        or body.retry.max_attempts is MISSING
        or not 1 <= latest <= body.retry.max_attempts
        or body.outputs is MISSING
    ):
        raise AgentRecordsRefused()
    if owner["status"] == "pending":
        if latest != 1:
            raise AgentRecordsRefused()
        return None
    for number in range(1, latest + 1):
        iteration = BodyIteration(required_text(owner["id"]), path, number)
        if not iteration.valid():
            raise AgentRecordsRefused()
        local = graph_readiness(scope, plan.version.pin, body, iteration)
        ordered.extend(_iteration_occurrences(local.nodes, iteration))
    ((port, export),) = body.outputs.items()
    return port, f"{path}@{latest}.{export.from_}"


def _occurrences(
    plan: DagPlan, namespace_id: str
) -> tuple[tuple[ReadinessNode, ...], dict[str, tuple[str, str]]]:
    ordered: list[ReadinessNode] = []
    aliases: dict[str, tuple[str, str]] = {}
    pin = plan.version.pin
    scope = GraphResourceScope(namespace_id, pin.graph_id, pin.version_id)
    for root in plan.nodes:
        if root.kind == "subgraph":
            alias = _expand_subgraph(plan, scope, root.path, ordered)
            if alias is not None:
                aliases[root.path] = alias
        ordered.append(root)
    return tuple(ordered), aliases


def _checked_dag_nodes(
    ordered: tuple[ReadinessNode, ...], owners: dict[str, RowMapping]
) -> dict[str, ReadinessNode]:
    nodes = {item.path: item for item in ordered}
    if len(owners) != len(ordered) or owners.keys() != nodes.keys():
        raise AgentRecordsRefused()
    for path, row in owners.items():
        node = nodes[path]
        if row["kind"] != node.kind or row["top_level"] != (node.body is None):
            raise AgentRecordsRefused()
        iteration = node.body.number if node.body else 1
        if node.kind != "subgraph" and row["subgraph_attempt"] != iteration:
            raise AgentRecordsRefused()
        without_attempts = row["status"] == "skipped" or node.kind in (
            "branch",
            "subgraph",
        )
        if without_attempts and (
            row["attempt_count"] or row["current_attempt_id"] is not None
        ):
            raise AgentRecordsRefused()
    return nodes


def _summary_references(
    item: ReadinessNode,
    status: dict[str, str],
    aliases: dict[str, tuple[str, str]],
    records: dict[str, SavedAgentRecords],
) -> tuple[dict[str, str], list[SummaryReference]]:
    versions: dict[str, str] = {}
    refs: list[SummaryReference] = []
    for entry in item.inputs:
        if entry.producer == "$params" or (
            entry.optional
            and (
                status[entry.producer] == "skipped"
                or item.collect_skips
                and status[entry.producer] == "failed"
            )
        ):
            continue
        alias = aliases.get(entry.producer)
        producer = alias[1] if alias else entry.producer
        if producer not in records:
            raise AgentRecordsRefused()
        summary = records[producer].artifacts[0]
        if entry.output == "change" and summary.change is not None:
            summary = summary.change
        version = required_text(summary.version_id)
        output = alias[0] if alias else summary.output_name
        if entry.output != output or not is_identifier(version):
            raise AgentRecordsRefused()
        versions[entry.name] = version
        refs.append(
            SummaryReference(
                entry.name,
                producer,
                summary.attempt_id,
                version,
                summary.digest,
            )
        )
    return versions, refs


async def _check_dag_lineage(
    connection: AsyncConnection,
    records: dict[str, SavedAgentRecords],
    edges: set[tuple[str, str, str, str]],
) -> None:
    lineage = artifact_lineage.c
    version_ids = [
        artifact.version_id
        for record in records.values()
        for artifact in _all_outputs(record.artifacts)
    ]
    query = (
        select(
            lineage.artifact_version_id,
            bounded_text(connection, lineage.input_name, 64),
            lineage.consumed_artifact_version_id,
            bounded_text(connection, lineage.relation, 32),
        )
        .where(lineage.artifact_version_id.in_(version_ids))
        .limit(len(edges) + 1)
    )
    rows = (await connection.execute(query)).all()
    if len(rows) != len(edges) or set(rows) != edges:
        raise AgentRecordsRefused()


async def _declared_skip(
    connection: AsyncConnection,
    run_id: str,
    item: ReadinessNode,
    nodes: dict[str, ReadinessNode],
) -> bool:
    if not item.control_targets:
        return False
    declared = tuple(
        key
        for key in item.predecessors
        if nodes[key].kind != "branch" or item.path in nodes[key].targets
    )
    original = replace(item, predecessors=declared, control_targets=())
    decision = await read_dependencies(
        connection, run_id, original, tuple(nodes[key] for key in declared)
    )
    return decision.outcome is DependencyOutcome.SKIPPED


async def _dag_records(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    plan: DagPlan,
    rules: AgentRecordRules,
    current: RowMapping | None,
) -> DagRecords:
    pin = plan.version.pin
    binding = RunInputBinding(namespace_id, pin.graph_id, pin.version_id, run_id)
    params = await acquire_run_input_on_connection(
        connection,
        binding,
        RunInputField.PARAMS,
        _AGENT_INPUT_LIMITS,
    )
    if params is None:
        raise AgentRecordsRefused()
    parameters = ReadRunInput(
        binding,
        RunInputField.PARAMS,
        decode_run_input_value(params, max_bytes=_AGENT_INPUT_LIMITS.params),
    )
    node = node_instance.c
    owners = plan.owners
    ordered, aliases = _occurrences(plan, namespace_id)
    status = {key: row["status"] for key, row in owners.items()}
    nodes = _checked_dag_nodes(ordered, owners)
    targets: dict[str, RowMapping] = {}
    for kind in ("agent", "command"):
        for target in await _targets(
            connection,
            namespace_id,
            run_id,
            kind=kind,
            running=current is not None,
            team_namespace=rules.team_namespace,
            local_team=rules.local_team,
            include_body=True,
        ):
            path = required_text(target["node_path"])
            if path in targets or path not in nodes:
                raise AgentRecordsRefused()
            targets[path] = target
    if len(targets) > 1:
        pairs = _pair_statement(connection)
        usage = prepare_attempt_usage(connection)
    else:
        pairs = None
        usage = partial(read_attempt_usage, connection)
    active = None
    if current is not None:
        active = required_text(current["node_path"])
        targets[active] = current
    sources: dict[str, SummarySource] = {}
    records: dict[str, SavedAgentRecords] = {}
    consumed: set[str] = set()
    parameter = plan.legacy_parameter
    edges: set[tuple[str, str, str, str]] = set()
    rejected_targets: set[str] = set()
    for item in ordered:
        name = item.path
        state = status[name]
        body = item.body
        prior = (
            body is not None and body.number < owners[body.wrapper]["subgraph_attempt"]
        )
        if (
            state == "failed"
            and item.mapped is not None
            and nodes[item.mapped].collect_skips
        ):
            continue
        if state == "skipped" and name in rejected_targets:
            continue
        if name != active and state not in ("succeeded", "skipped"):
            if prior and state == "cancelled" and item.kind != "branch":
                continue
            if current is None or prior:
                raise AgentRecordsRefused()
            continue
        if item.kind == "subgraph":
            port, source_name = aliases[name]
            if source_name not in records or not await connection.scalar(
                select(node.id).where(
                    node.id == owners[name]["id"],
                    node.consumed_versions
                    == {port: records[source_name].artifacts[0].version_id},
                )
            ):
                raise AgentRecordsRefused()
            continue
        if body is None:
            decision = await read_dependencies(
                connection, run_id, item, tuple(nodes[key] for key in item.predecessors)
            )
            if state == "skipped":
                if decision.outcome is DependencyOutcome.SKIPPED:
                    continue
                if (
                    decision.outcome is not DependencyOutcome.REFUSED
                    and await _declared_skip(connection, run_id, item, nodes)
                ):
                    continue
                raise AgentRecordsRefused()
            if decision.outcome is not DependencyOutcome.SATISFIED:
                raise AgentRecordsRefused()
        elif (
            any(status[key] != "succeeded" for key in item.predecessors)
            or state == "skipped"
        ):
            raise AgentRecordsRefused()
        consumed.update(item.predecessors)
        declared, param_bindings = split_attempt_inputs(
            item.declared_inputs(), parameters, personal_dag=True
        )
        versions, refs = _summary_references(item, status, aliases, records)
        if item.kind == "branch":
            if body is not None:
                selection = node.branch_selection == list(item.targets)
                if prior:
                    selection = rejected_route(run_id, body, item.targets)
                elif status[body.wrapper] in ("running", "failed"):
                    selection = selection | rejected_route(run_id, body, item.targets)
                rejected = await connection.scalar(
                    select(node.branch_selection == []).where(
                        node.id == owners[name]["id"],
                        node.consumed_versions == versions,
                        selection,
                    )
                )
                if rejected is None:
                    raise AgentRecordsRefused()
                if rejected:
                    rejected_targets.update(
                        body.path(target) for target in item.targets
                    )
                continue
            if (
                await selected_group(
                    connection, run_id, name, item.choices, consumed=versions
                )
                is None
            ):
                raise AgentRecordsRefused()
            continue
        if name not in targets:
            raise AgentRecordsRefused()
        target = targets[name]
        inputs = read_attempt_inputs(
            payload(target, "input_bindings", _BINDING_BYTES), declared
        )
        consumed_versions = payload(target, "consumed_versions", _BINDING_BYTES)
        legacy_report = (
            item.kind == "command" and parameter is not None and consumed_versions == {}
        )
        if {entry.name: entry.artifact_version_id for entry in inputs.entries} != {
            key: versions.get(key) for key in declared
        } or consumed_versions != ({} if legacy_report else versions):
            raise AgentRecordsRefused()
        declaration = personal_node(plan.graph, name)
        if not isinstance(declaration, AgentNode | CommandNode):
            raise AgentRecordsRefused()
        config = declaration.config.model_dump(mode="json", by_alias=True)
        topics = None
        if item.kind == "command" and config == feedback_config():
            for ref in refs:
                if ref.name == ReportMode.RANK:
                    topics = _report_topics(_object(sources[ref.node_path].config))
        workspace = pinned_workspace(config)
        patch_sha256 = None
        change_ref = None
        if (
            declaration.inputs is not MISSING
            and "change" in declaration.inputs
            and declaration.inputs["change"].type == "VcsRef"
        ):
            change_input = next((ref for ref in refs if ref.name == "change"), None)
            if change_input is None:
                raise AgentRecordsRefused()
            change = records[change_input.node_path].artifacts[0].change
            if change is None or change.version_id != change_input.version_id:
                raise AgentRecordsRefused()
            patch_sha256 = _digest(change.validation_result.get("patch_sha256"))
            change_workspace = pinned_workspace(
                sources[change_input.node_path].config or {}
            )
            if change_workspace is None:
                raise AgentRecordsRefused()
            change_ref = change_workspace.rev
        resolved = None
        if workspace is not None:
            resolved = await read_revision(
                connection, run_id, workspace.repo, workspace.rev
            )
            if resolved is None and commit_id(workspace.rev):
                resolved = workspace.rev
        source = SummarySource(
            run_id,
            pin.version_id,
            name,
            tuple(refs),
            parameters.value,
            None if legacy_report else inputs.claim_map() | param_bindings,
            config,
            topics=topics,
            resolved_rev=resolved,
            patch_sha256=patch_sha256,
            change_ref=change_ref,
            verification_inputs=tuple(
                ref.name
                for ref in refs
                if trusted_command(sources[ref.node_path].config or {})
            ),
        )
        sources[name] = source
        if name == active:
            if target["number"] > 1:
                await _contracts(
                    connection,
                    namespace_id,
                    target,
                    rules.limits,
                    plan=plan,
                    team=rules.team_namespace is not None,
                    local_team=rules.local_team,
                )
            continue
        pair = await _pair(
            connection, namespace_id, run_id, target, rules, plan, statement=pairs
        )
        if pair is None:
            raise AgentRecordsRefused()
        if item.kind == "command":
            if not legacy_report:
                parameter = None
            _verify_report_source(
                target,
                source,
                _digest(pair[0][0].validation_result.get("script_revision")),
            )
        for artifact in pair[0][:1] if legacy_report else _all_outputs(pair[0]):
            for ref in refs:
                edges.add(
                    (
                        required_text(artifact.version_id),
                        ref.name,
                        ref.version_id,
                        _relation(name, ref.node_path),
                    )
                )
        records[name] = SavedAgentRecords(
            target,
            pair[0],
            await usage(namespace_id, required_text(target["attempt_id"])),
            UsageCoverage.model_validate(
                payload(target, "usage_coverage", COVERAGE_BYTE_LIMIT)
            )
            if item.kind == "agent"
            else UsageCoverage(
                version=1,
                observation_id=None,
                observation_sequence=None,
                completeness="unavailable",
                observed_at=None,
                attribution_gap=False,
                observation_gap=False,
            ),
            None,
            rules.billing,
            pair[2],
        )
    if targets.keys() != sources.keys():
        raise AgentRecordsRefused()
    if records:
        await _check_dag_lineage(connection, records, edges)
    branch_sources = frozenset(
        entry.producer
        for item in plan.nodes
        if item.kind == "branch" and status[item.path] == "pending"
        for entry in item.inputs
        if entry.producer != active
        and status[entry.producer] in ("succeeded", *UNFINISHED)
    )
    return DagRecords(
        sources,
        records,
        tuple(
            aliases[name][1] if name in aliases else name
            for name in sorted(
                {
                    item.path
                    for item in plan.nodes
                    if item.path in records or item.path in aliases
                }
                - consumed
            )
        ),
        parameter,
        branch_sources,
    )

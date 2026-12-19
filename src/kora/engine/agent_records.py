import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import cast

from pydantic import ValidationError
from sqlalchemy import and_, insert, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import (
    COVERAGE_BYTE_LIMIT,
    CostReadRefused,
    bounded_text,
    payload,
    payload_projection,
    required_text,
    scalar_projection,
)
from kora.db.dependency_reads import selected_target
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.identifiers import IdentifierGenerator, is_identifier
from kora.db.run_input_reads import (
    RunInputBinding,
    RunInputField,
    RunInputReadLimits,
    acquire_run_input_on_connection,
)
from kora.db.tables import (
    artifact_version,
    attempt,
    attempt_dispatcher,
    graph_version,
    node_instance,
    run,
    run_account,
)
from kora.db.worker_usage import StoredUsage, read_attempt_usage
from kora.engine.attempt_inputs import AttemptInputsRejected, read_attempt_inputs
from kora.engine.graph_types import read_document
from kora.engine.graph_version_identity import (
    GraphVersionIdentityLimits,
    GraphVersionPin,
    read_graph_version_identity,
)
from kora.engine.report_inputs import ReportSource, report_digest
from kora.engine.run_input_values import RunInputValueRejected, decode_run_input_value
from kora.ir.agent_session import AgentSessionValidationError, parse_agent_session_json
from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.ir.cost import BillingClass, UsageCoverage, UsageRow
from kora.ir.feedback import ReportMode, feedback_node, report_branch
from kora.ir.graph_json import GraphValueRejected, TextBudget
from kora.ir.inbox import inbox_step
from kora.ir.json import JsonObject
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.ir.structured_output import same_descriptor
from kora.observability.errors import raise_safe
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import Clock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor, ClaimSystem
from kora.protocols.worker_claim_wire import MAX_REQUEST_DESCRIPTOR_BYTES


class AgentRecordsRefused(ValueError):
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
    session_payload: bytes | None = None
    summary_payload: bytes | None = None
    version_id: str | None = None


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
    source_digest: Callable[[str, str, str, str, str, str], str]
    team_namespace: str | None = None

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


def _object(value: object) -> JsonObject:
    if not isinstance(value, dict):
        raise AgentRecordsRefused()
    return cast(JsonObject, value)


def _digest(value: object) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise AgentRecordsRefused()
    return value


async def _target(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    *,
    publishing: bool,
    team_namespace: str | None = None,
    kind: str = "agent",
    running: bool = False,
) -> RowMapping | None:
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
            bounded_text(connection, node.node_path, 1024),
            active.id.label("attempt_id"),
            bounded_text(connection, active.worker_id, 256),
            bounded_text(connection, active.price_table_id, 26),
            dispatcher.id.label("dispatcher_id"),
            *payload_projection(connection, active.input_bindings, _CHECK_BYTES),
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
            run.c.status == ("running" if publishing or running else "succeeded"),
            node.kind == kind,
            node.top_level.is_(True),
            node.status.in_(("queued", "running") if publishing else ("succeeded",)),
            active.status.in_(
                ("claimed", "submitted", "running", "finishing")
                if publishing
                else ("succeeded",)
            ),
        )
        .limit(2)
    )
    if team_namespace is not None:
        if namespace_id != team_namespace or kind != "agent":
            return None
        statement = statement.where(
            select(run_account.c.run_id)
            .where(
                run_account.c.run_id == run.c.id,
                run_account.c.graph_id == run.c.graph_id,
            )
            .exists()
        )
    matches = (await connection.execute(statement)).mappings().all()
    if len(matches) > 1:
        raise AgentRecordsRefused()
    return matches[0] if matches else None


@dataclass(frozen=True, slots=True)
class ReportTarget:
    path: str
    mode: ReportMode


async def _contracts(
    connection: AsyncConnection,
    namespace_id: str,
    target: RowMapping,
    limits: GraphVersionIdentityLimits,
    output_contract: tuple[JsonObject, ...] | None = None,
    summary_version: str | None = None,
) -> tuple[dict[str, str], ReportTarget | None]:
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
    checked = read_graph_version_identity(version, pin, limits=limits)
    outputs = checked.values.execution_contract.get("outputs")
    nodes = _object(_object(checked.values.ir.get("graph")).get("nodes"))
    commands = [
        name for name, node in nodes.items() if _object(node).get("kind") == "command"
    ]
    command = None
    review = inbox_step(nodes) is not None
    if (
        not isinstance(outputs, list)
        or len(outputs) != (1 + len(commands)) * 2 + int(review)
        or _object(nodes.get(target["node_path"])).get("kind") != target["kind"]
    ):
        raise AgentRecordsRefused()
    if len(nodes) == 4:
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
            command = ReportTarget(
                chosen,
                next(mode for mode in ReportMode if mode.value in bindings),
            )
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
        command = ReportTarget(path, ReportMode.RANK)
    elif not review and (len(nodes) != 1 or commands):
        raise AgentRecordsRefused()
    selected: list[JsonObject] = []
    for item in outputs:
        path = _object(item).get("path")
        if isinstance(path, list) and path[:4] == [
            "graph",
            "nodes",
            target["node_path"],
            "outputs",
        ]:
            selected.append(_object(item))
    outputs = selected
    if len(outputs) != 2:
        raise AgentRecordsRefused()
    if output_contract is not None and (
        len(output_contract) != 2
        or not all(
            any(same_descriptor(dict(entry), output) for entry in output_contract)
            for output in outputs
        )
    ):
        raise AgentRecordsRefused()
    results: dict[str, str] = {}
    for item in outputs:
        entry = _object(item)
        for name, kind, _ in (
            _REPORT_OUTPUTS if target["kind"] == "command" else _OUTPUTS
        ):
            if (
                entry.get("path")
                == ["graph", "nodes", target["node_path"], "outputs", name]
                and _object(entry.get("contract")).get("declared_type") == kind
            ):
                results[name] = _digest(entry.get("contract_digest"))
    if len(results) != 2:
        raise AgentRecordsRefused()
    return results, command


def _validation(
    target: RowMapping,
    artifacts: tuple[AgentArtifact, AgentArtifact],
    rules: AgentRecordRules,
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
    source = rules.source_digest(
        required_text(target["attempt_id"]),
        required_text(target["node_path"]),
        descriptor.digest,
        model,
        artifacts[0].digest,
        artifacts[1].digest,
    )
    return {
        "outcome": "valid",
        "model": model,
        "execution_contract_digest": _digest(target["execution_contract_digest"]),
        "worker_id": required_text(target["worker_id"]),
        "attempt_id": required_text(target["attempt_id"]),
        "source_binding_digest": _digest(source),
        "summary_digest": _digest(artifacts[0].digest),
        "session_digest": _digest(artifacts[1].digest),
    }


def _check(
    target: RowMapping,
    run_id: str,
    artifacts: tuple[AgentArtifact, AgentArtifact],
    contracts: dict[str, str],
) -> None:
    spec = _REPORT_OUTPUTS if target["kind"] == "command" else _OUTPUTS
    for item, (name, kind, maximum) in zip(artifacts, spec, strict=True):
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


async def _pair(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    target: RowMapping,
    rules: AgentRecordRules,
) -> tuple[tuple[AgentArtifact, AgentArtifact], ReportTarget | None] | None:
    saved = artifact_version.c
    statement = (
        select(
            saved.id,
            saved.run_id,
            saved.attempt_id,
            bounded_text(connection, saved.output_name, 16),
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
        .where(saved.node_instance_id == target["node_id"])
        .limit(3)
    )
    rows = (await connection.execute(statement)).mappings().all()
    if not rows:
        return None
    if len(rows) != 2 or any(
        row["status"] != "published"
        or row["payload_state"] != "present"
        or row["worker_id"] != target["worker_id"]
        for row in rows
    ):
        raise AgentRecordsRefused()
    items = {row["output_name"]: _artifact(row) for row in rows}
    first, second = (
        ("report", "result") if target["kind"] == "command" else ("summary", "session")
    )
    if items.keys() != {first, second}:
        raise AgentRecordsRefused()
    artifacts = (items[first], items[second])
    contracts, command = await _contracts(
        connection,
        namespace_id,
        target,
        rules.limits,
        summary_version=artifacts[0].version_id if target["kind"] == "agent" else None,
    )
    _check(target, run_id, artifacts, contracts)
    expected = _validation(target, artifacts, rules)
    if any(item.validation_result != expected for item in artifacts):
        raise AgentRecordsRefused()
    return artifacts, command


def _usage(
    target: RowMapping,
    session: JsonObject,
    model: str,
    rows: tuple[StoredUsage, ...],
    coverage: UsageCoverage,
    billing: BillingClass,
) -> tuple[UsageRow, ...]:
    metadata = _object(session.get("metadata"))
    if (
        _object(metadata.get("provenance")).get("worker_id") != target["worker_id"]
        or metadata.get("price_table_id") != target["price_table_id"]
        or metadata.get("billing_class") != billing
        or metadata.get("harness") != "codex"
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
    report_target: ReportTarget | None
    billing: BillingClass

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
        )


async def read_agent_records(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    rules: AgentRecordRules,
    *,
    running: bool = False,
) -> SavedAgentRecords | None:
    target = await _target(
        connection,
        namespace_id,
        run_id,
        publishing=False,
        running=running,
        team_namespace=rules.team_namespace,
    )
    if target is None:
        return None
    pair = await _pair(connection, namespace_id, run_id, target, rules)
    if pair is None:
        return None
    attempt_id = required_text(target["attempt_id"])
    return SavedAgentRecords(
        target,
        pair[0],
        await read_attempt_usage(connection, namespace_id, attempt_id),
        UsageCoverage.model_validate(
            payload(target, "usage_coverage", COVERAGE_BYTE_LIMIT)
        ),
        pair[1],
        rules.billing,
    )


async def report_source(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    saved: SavedAgentRecords,
) -> ReportSource:
    if saved.report_target is None:
        raise AgentRecordsRefused()
    target = saved.target
    version = required_text(target["graph_version_id"])
    binding = RunInputBinding(
        namespace_id, required_text(target["graph_id"]), version, run_id
    )
    params = await acquire_run_input_on_connection(
        connection,
        binding,
        RunInputField.PARAMS,
        RunInputReadLimits(4096, 65536, 65536),
    )
    if params is None:
        raise AgentRecordsRefused()
    summary = saved.artifacts[0]
    if not is_identifier(required_text(summary.version_id)):
        raise AgentRecordsRefused()
    return ReportSource(
        run_id,
        version,
        saved.report_target.path,
        summary.attempt_id,
        required_text(summary.version_id),
        summary.digest,
        decode_run_input_value(params, max_bytes=65536),
        saved.report_target.mode,
    )


def _verify_report_source(
    target: RowMapping, source: ReportSource, revision: str
) -> None:
    descriptor = ClaimRequestDescriptor.model_validate(
        payload(target, "execution_request", MAX_REQUEST_DESCRIPTOR_BYTES)
    )
    request = source.request(required_text(target["attempt_id"]), revision)
    name = source.mode.value
    inputs = read_attempt_inputs(
        payload(target, "input_bindings", _CHECK_BYTES), {name: {"optional": False}}
    )
    if (
        target["node_path"] != source.node_path
        or target["graph_version_id"] != source.graph_version_id
        or descriptor.digest != "sha256:" + sha256(request).hexdigest()
        or descriptor.storage_ref.total_size != len(request)
        or inputs.claim_map() != {name: source.bindings()[name]}
    ):
        raise AgentRecordsRefused()


@dataclass(frozen=True, slots=True, repr=False)
class SavedReport:
    source: ReportSource
    report: AgentArtifact
    receipt: AgentArtifact


async def read_report_records(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    saved: SavedAgentRecords,
    rules: AgentRecordRules,
) -> SavedReport:
    source = await report_source(connection, namespace_id, run_id, saved)
    target = await _target(
        connection, namespace_id, run_id, publishing=False, kind="command"
    )
    if target is None:
        raise AgentRecordsRefused()
    result = await _pair(connection, namespace_id, run_id, target, rules)
    if result is None or result[1] != saved.report_target:
        raise AgentRecordsRefused()
    report, receipt = result[0]
    _verify_report_source(
        target, source, _digest(report.validation_result.get("script_revision"))
    )
    return SavedReport(source, report, receipt)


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
        target = await _target(
            connection,
            claim.namespace_id,
            claim.run_id,
            publishing=True,
            team_namespace=rules.team_namespace,
            kind=publication.kind,
        )
        if (
            target is None
            or len(artifacts) != 2
            or target["attempt_id"] != claim.attempt_id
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
        contracts, _ = await _contracts(
            connection,
            claim.namespace_id,
            target,
            rules.limits,
            publication.output_contract,
        )
        _check(target, claim.run_id, artifacts, contracts)
        validation = _validation(target, artifacts, rules)
        expected = {
            key: validation[key]
            for key in (
                "outcome",
                "execution_contract_digest",
                "worker_id",
                "script_revision" if publication.kind == "command" else "model",
            )
        }
        data = artifacts[1].session_payload
        if (
            publication.source_binding_digest != validation["source_binding_digest"]
            or any(item.validation_result != expected for item in artifacts)
            or type(data) is not bytes
            or len(data) != artifacts[1].size
            or sha256(data).hexdigest() != artifacts[1].payload_digest
        ):
            raise AgentRecordsRefused()
        if publication.kind == "command":
            saved = await read_agent_records(
                connection, claim.namespace_id, claim.run_id, rules, running=True
            )
            if saved is None:
                raise AgentRecordsRefused()
            source = await report_source(
                connection, claim.namespace_id, claim.run_id, saved
            )
            _verify_report_source(
                target, source, _digest(validation["script_revision"])
            )
        else:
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
            )
        now = clock.now()
        await connection.execute(
            insert(artifact_version).values(
                [
                    {
                        "id": identifiers.new(),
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
                        "payload_digest": item.payload_digest,
                        "status": "published",
                        "payload_state": "present",
                        "worker_id": target["worker_id"],
                        "created_at": now,
                        "updated_at": now,
                    }
                    for item in artifacts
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

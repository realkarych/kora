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
from kora.db.graph_version_reads import acquire_graph_version
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    artifact_version,
    attempt,
    attempt_dispatcher,
    graph_version,
    node_instance,
    run,
)
from kora.db.worker_usage import StoredUsage, read_attempt_usage
from kora.engine.graph_version_identity import (
    GraphVersionIdentityLimits,
    GraphVersionPin,
    read_graph_version_identity,
)
from kora.ir.agent_session import AgentSessionValidationError, parse_agent_session_json
from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.ir.cost import UsageCoverage, UsageRow
from kora.ir.graph_json import GraphValueRejected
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


@dataclass(frozen=True, slots=True, repr=False)
class AgentPublication:
    claim: ClaimSystem
    graph_version_id: str
    execution_contract_digest: str
    price_table_id: str
    output_contract: tuple[JsonObject, ...]
    source_binding_digest: str


@dataclass(frozen=True, slots=True)
class AgentRecordRules:
    limits: GraphVersionIdentityLimits
    source_digest: Callable[[str, str, str, str, str, str], str]


_DIGEST = re.compile("[0-9a-f]{64}")
_OUTPUTS = (
    ("summary", "StructuredOutput", MAX_JSON_BYTES),
    ("session", "AgentSession", MAX_LOGICAL_BYTES),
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
    connection: AsyncConnection, namespace_id: str, run_id: str, *, publishing: bool
) -> RowMapping | None:
    node = node_instance.c
    active = attempt.c
    dispatcher = attempt_dispatcher.c
    statement = (
        select(
            run.c.graph_id,
            run.c.graph_version_id,
            bounded_text(connection, graph_version.c.execution_contract_digest, 64),
            node.id.label("node_id"),
            bounded_text(connection, node.node_path, 1024),
            active.id.label("attempt_id"),
            bounded_text(connection, active.worker_id, 256),
            bounded_text(connection, active.price_table_id, 26),
            dispatcher.id.label("dispatcher_id"),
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
            run.c.status == ("running" if publishing else "succeeded"),
            node.kind == "agent",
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
    matches = (await connection.execute(statement)).mappings().all()
    if len(matches) > 1:
        raise AgentRecordsRefused()
    return matches[0] if matches else None


async def _contracts(
    connection: AsyncConnection,
    namespace_id: str,
    target: RowMapping,
    limits: GraphVersionIdentityLimits,
    output_contract: tuple[JsonObject, ...] | None = None,
) -> dict[str, str]:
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
    if not isinstance(outputs, list) or len(outputs) != 2:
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
        for name, kind, _ in _OUTPUTS:
            if (
                entry.get("path")
                == ["graph", "nodes", target["node_path"], "outputs", name]
                and _object(entry.get("contract")).get("declared_type") == kind
            ):
                results[name] = _digest(entry.get("contract_digest"))
    if len(results) != 2:
        raise AgentRecordsRefused()
    return results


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
    for item, (name, kind, maximum) in zip(artifacts, _OUTPUTS, strict=True):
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
) -> tuple[AgentArtifact, AgentArtifact] | None:
    saved = artifact_version.c
    statement = (
        select(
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
    if items.keys() != {"summary", "session"}:
        raise AgentRecordsRefused()
    artifacts = (items["summary"], items["session"])
    _check(
        target,
        run_id,
        artifacts,
        await _contracts(connection, namespace_id, target, rules.limits),
    )
    expected = _validation(target, artifacts, rules)
    if any(item.validation_result != expected for item in artifacts):
        raise AgentRecordsRefused()
    return artifacts


def _usage(
    target: RowMapping,
    session: JsonObject,
    model: str,
    rows: tuple[StoredUsage, ...],
    coverage: UsageCoverage,
) -> tuple[UsageRow, ...]:
    metadata = _object(session.get("metadata"))
    if (
        _object(metadata.get("provenance")).get("worker_id") != target["worker_id"]
        or metadata.get("price_table_id") != target["price_table_id"]
        or metadata.get("billing_class") != "subscription"
        or metadata.get("harness") != "codex"
        or metadata.get("usage_coverage") != coverage.model_dump(mode="json")
        or any(
            row.dispatcher_id != target["dispatcher_id"]
            or row.row.model != model
            or row.row.billing_class != "subscription"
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

    def usage(self, session: JsonObject) -> tuple[UsageRow, ...]:
        return _usage(
            self.target,
            session,
            required_text(self.artifacts[0].validation_result["model"]),
            self.rows,
            self.coverage,
        )


async def read_agent_records(
    connection: AsyncConnection, namespace_id: str, run_id: str, rules: AgentRecordRules
) -> SavedAgentRecords | None:
    target = await _target(connection, namespace_id, run_id, publishing=False)
    if target is None:
        return None
    pair = await _pair(connection, namespace_id, run_id, target, rules)
    if pair is None:
        return None
    attempt_id = required_text(target["attempt_id"])
    return SavedAgentRecords(
        target,
        pair,
        await read_attempt_usage(connection, namespace_id, attempt_id),
        UsageCoverage.model_validate(
            payload(target, "usage_coverage", COVERAGE_BYTE_LIMIT)
        ),
    )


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
            connection, claim.namespace_id, claim.run_id, publishing=True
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
        contracts = await _contracts(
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
                "model",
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
        _usage(
            target,
            parse_agent_session_json(data).value,
            required_text(validation["model"]),
            await read_attempt_usage(connection, claim.namespace_id, claim.attempt_id),
            UsageCoverage.model_validate(
                payload(target, "usage_coverage", COVERAGE_BYTE_LIMIT)
            ),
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
    ):
        raise_safe(AgentRecordsRefused())

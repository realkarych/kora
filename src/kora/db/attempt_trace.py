from sqlalchemy import and_, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text, payload_projection
from kora.db.tables import (
    artifact_version,
    attempt,
    attempt_patch,
    attempt_trace,
    graph_version,
    node_instance,
    run,
    usage_record,
)
from kora.db.worker_heartbeats import HEARTBEAT_VALUE_BYTES

DIAGNOSIS_BYTES = 4096
TRACE_RECEIPT_BYTES = 8192


async def owned_attempt(
    connection: AsyncConnection, namespace: str, run_id: str, attempt_id: str
) -> bool:
    return bool(
        await connection.scalar(
            select(attempt.c.id)
            .join(node_instance, node_instance.c.id == attempt.c.node_instance_id)
            .join(run, run.c.id == node_instance.c.run_id)
            .where(
                run.c.namespace_id == namespace,
                run.c.id == run_id,
                attempt.c.id == attempt_id,
            )
        )
    )


async def trace_row(
    connection: AsyncConnection,
    namespace: str,
    run_id: str,
    attempt_id: str,
    *,
    descriptor_bytes: int,
    binding_bytes: int | None,
    expired: bool,
) -> RowMapping:
    node, work = node_instance.c, attempt.c
    statement = (
        select(
            run.c.graph_id,
            run.c.graph_version_id,
            bounded_text(connection, graph_version.c.execution_contract_digest, 64),
            node.id.label("node_id"),
            bounded_text(connection, node.node_path, 256),
            bounded_text(connection, node.kind, 64),
            node.subgraph_attempt,
            work.number,
            bounded_text(connection, work.status, 32),
            bounded_text(connection, work.error_class, 64),
            work.started_at,
            work.finished_at,
            work.execution_request.is_not(None).label("has_request"),
            work.error.is_not(None).label("has_error"),
        )
        .select_from(
            run.join(node_instance, node.run_id == run.c.id)
            .join(attempt, work.node_instance_id == node.id)
            .join(
                graph_version,
                and_(
                    graph_version.c.id == run.c.graph_version_id,
                    graph_version.c.graph_id == run.c.graph_id,
                ),
            )
        )
        .where(
            run.c.namespace_id == namespace, run.c.id == run_id, work.id == attempt_id
        )
    )
    if not expired:
        statement = statement.add_columns(
            *payload_projection(connection, work.execution_request, descriptor_bytes)
        )
    if not expired and binding_bytes is not None:
        statement = statement.add_columns(
            *payload_projection(connection, work.input_bindings, binding_bytes),
            *payload_projection(connection, work.error, DIAGNOSIS_BYTES),
            *payload_projection(connection, work.recovery, HEARTBEAT_VALUE_BYTES),
            bounded_text(connection, work.execution_domain_id, 256),
        )
    return (await connection.execute(statement)).mappings().one()


async def trace_models(connection: AsyncConnection, attempt_id: str) -> list[str]:
    fields = usage_record.c
    return list(
        await connection.scalars(
            select(bounded_text(connection, fields.model, 1024))
            .where(fields.attempt_id == attempt_id, fields.normalization_version == 1)
            .limit(2)
        )
    )


async def trace_producers(
    connection: AsyncConnection, run_id: str, versions: set[str]
) -> dict[str, RowMapping]:
    if not versions:
        return {}
    item, node = artifact_version.c, node_instance.c
    statement = (
        select(
            item.id,
            bounded_text(connection, node.node_path, 256),
            item.attempt_id,
            bounded_text(connection, item.digest, 64),
            bounded_text(connection, item.type_name, 64),
            bounded_text(connection, attempt_patch.c.sha256, 64).label("patch_sha256"),
        )
        .outerjoin(
            attempt_patch,
            and_(
                attempt_patch.c.attempt_id == item.attempt_id,
                attempt_patch.c.run_id == item.run_id,
            ),
        )
        .join(node_instance, item.node_instance_id == node.id)
        .join(
            attempt,
            and_(
                item.attempt_id == attempt.c.id, attempt.c.node_instance_id == node.id
            ),
        )
        .where(
            item.id.in_(versions),
            item.run_id == run_id,
            node.run_id == run_id,
            (item.type_name == "StructuredOutput")
            | and_(
                item.type_name == "VcsRef",
                item.output_name == "change",
                item.validation_result["patch_sha256"].as_string()
                == attempt_patch.c.sha256,
                item.validation_result["change_digest"].as_string() == item.digest,
                item.digest == item.payload_digest,
                node.current_attempt_id == item.attempt_id,
            ),
            item.status == "published",
            attempt.c.status == "succeeded",
        )
    )
    return {row["id"]: row for row in (await connection.execute(statement)).mappings()}


async def trace_allowed(
    connection: AsyncConnection, namespace: str, run_id: str
) -> bool:
    key = run.c.idempotency_key
    return bool(
        await connection.scalar(
            select(run.c.id).where(
                run.c.id == run_id,
                run.c.namespace_id == namespace,
                key.is_(None) | key.not_like("experiment %"),
            )
        )
    )


async def captured_row(
    connection: AsyncConnection, attempt_id: str
) -> RowMapping | None:
    item = attempt_trace.c
    return (
        (
            await connection.execute(
                select(
                    bounded_text(connection, item.format_version, 16),
                    bounded_text(connection, item.payload_state, 8),
                    bounded_text(connection, item.receipt, TRACE_RECEIPT_BYTES),
                    bounded_text(connection, item.blob_digest, 64),
                    bounded_text(connection, item.availability, 11),
                    bounded_text(connection, item.raw_output_availability, 11),
                    bounded_text(connection, item.turns_availability, 11),
                    item.turn_count,
                    item.tool_call_count,
                    item.candidate_count,
                    item.source_bytes,
                    item.retained_bytes,
                    item.masked,
                    item.truncated,
                ).where(item.attempt_id == attempt_id)
            )
        )
        .mappings()
        .one_or_none()
    )

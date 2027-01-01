from datetime import datetime
from hashlib import sha256

from sqlalchemy import bindparam, insert, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import (
    artifact_version,
    attempt,
    fan_out_item,
    graph_state_entry,
    node_instance,
    run,
)
from kora.db.types import POSTGRESQL, normalise_timestamp
from kora.engine.dependency_rules import DependencyOutcome
from kora.engine.expiry import close_expired_waits, request_cancellation
from kora.engine.expiry_context import ExpiryContext
from kora.engine.lease_recovery import close_undispatched_attempt
from kora.ir.json import JsonObject, JsonValue
from kora.ir.structured_output import parse_structured_output_json
from kora.ir.transforms import InvalidTransform, project
from kora.ir.vcs_ref_json import canonical_bytes


def entry_key(item: JsonValue, key: str) -> str:
    value = project(item, key) if isinstance(item, dict) else item
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 256
        or not value.isprintable()
    ):
        raise InvalidTransform("invalid_id")
    return value


async def unseen(
    connection: AsyncConnection,
    namespace: str,
    run_id: str,
    state_key: str,
    key: str,
    items: JsonValue,
) -> JsonObject:
    if not isinstance(items, list) or len(items) > 512:
        raise InvalidTransform("expected_bounded_list")
    unique: dict[str, JsonValue] = {}
    for item in items:
        unique.setdefault(entry_key(item, key), item)
    c = graph_state_entry.c
    seen = await connection.scalars(
        select(c.entry_key)
        .join(
            run, (run.c.graph_id == c.graph_id) & (run.c.namespace_id == c.namespace_id)
        )
        .where(
            run.c.id == run_id,
            run.c.namespace_id == namespace,
            c.state_key == state_key,
            c.entry_key.in_(tuple(unique)),
            c.created_at <= run.c.created_at,
            c.last_run_id.is_(None) | (c.last_run_id != run_id),
        )
    )
    for identity in seen:
        unique.pop(identity, None)
    return {"items": list(unique.values())}


async def create_items(
    context: ExpiryContext, owner: str, spec: JsonObject, summary: bytes
) -> None:
    batch = parse_structured_output_json(summary).value
    limit = spec["limit"]
    if not isinstance(batch, dict) or not isinstance(limit, int) or len(batch) > limit:
        raise ValueError("invalid_batch")
    now = normalise_timestamp(context.clock())
    rows: list[dict[str, object]] = []
    for index in range(len(batch)):
        value = batch[f"item{index}"]
        rows.append(
            dict(
                run_id=context.run_id,
                fan_out_node_instance_id=owner,
                item_index=index,
                item_digest=sha256(canonical_bytes({"item": value})).hexdigest(),
                child_node_prefix=f"{spec['wrapper']}__item{index}",
                status="pending",
                attempts=0,
                state_key=spec["state_key"],
                entry_key=entry_key(value, str(spec["key"]))
                if spec["state_key"]
                else None,
                created_at=now,
                updated_at=now,
            )
        )
    if rows:
        await context.connection.execute(insert(fan_out_item), rows)


_ITEM_DECISION_STATEMENT = (
    select(fan_out_item.c.child_node_prefix, fan_out_item.c.status)
    .join(node_instance, node_instance.c.id == fan_out_item.c.fan_out_node_instance_id)
    .where(
        fan_out_item.c.run_id
        == bindparam("item_run_id", type_=fan_out_item.c.run_id.type),
        node_instance.c.run_id
        == bindparam("owner_run_id", type_=node_instance.c.run_id.type),
        node_instance.c.node_path
        == bindparam("owner_path", type_=node_instance.c.node_path.type),
    )
)


async def item_decision(
    connection: AsyncConnection, run_id: str, path: str, owner: str, spec: JsonObject
) -> DependencyOutcome:
    rows = (
        await connection.execute(
            _ITEM_DECISION_STATEMENT,
            {
                "item_run_id": run_id,
                "owner_run_id": run_id,
                "owner_path": owner,
            },
        )
    ).all()
    statuses = {row[0]: row[1] for row in rows}
    if path not in statuses or statuses[path] == "skipped":
        return DependencyOutcome.SKIPPED
    if statuses[path] == "pending" and sum(
        state == "running" for state in statuses.values()
    ) >= int(str(spec["parallel"])):
        return DependencyOutcome.WAITING
    return DependencyOutcome.SATISFIED


async def claim_item(
    connection: AsyncConnection, run_id: str, path: str, now: datetime
) -> None:
    c = fan_out_item.c
    claimed = await connection.scalar(
        update(fan_out_item)
        .where(c.run_id == run_id, c.child_node_prefix == path, c.status == "pending")
        .values(status="running", attempts=1, updated_at=now)
        .returning(c.item_index)
    )
    if claimed is None:
        raise ValueError("invalid_item")


async def finish_item(
    context: ExpiryContext, path: str, attempt_id: str, success: bool, skip: bool
) -> set[str]:
    connection = context.connection
    now = normalise_timestamp(context.clock())
    c = fan_out_item.c
    number, error = (
        await connection.execute(
            select(attempt.c.number, attempt.c.error_class).where(
                attempt.c.id == attempt_id
            )
        )
    ).one()
    result = None
    if success:
        a = artifact_version.c
        result = (
            await connection.execute(
                select(a.id).where(
                    a.attempt_id == attempt_id,
                    a.type_name == "StructuredOutput",
                    a.status == "published",
                    a.run_id == context.run_id,
                )
            )
        ).scalar_one()
    row = (
        await connection.execute(
            update(fan_out_item)
            .where(
                c.run_id == context.run_id,
                c.child_node_prefix == path,
                c.status == "running",
            )
            .values(
                status="succeeded" if success else "failed",
                attempts=number,
                error_class=error,
                result_artifact_version_id=result,
                updated_at=now,
            )
            .returning(
                c.fan_out_node_instance_id, c.state_key, c.entry_key, c.item_digest
            )
        )
    ).one()
    if success and row[1] is not None:
        create = (
            postgres_insert if connection.dialect.name == POSTGRESQL else sqlite_insert
        )
        await connection.execute(
            create(graph_state_entry)
            .values(
                namespace_id=context.scope.namespace_id,
                graph_id=context.scope.graph_id,
                state_key=row[1],
                entry_key=row[2],
                last_run_id=context.run_id,
                value_json={"digest": row[3], "artifact_version_id": result},
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing()
        )
    closed: set[str] = set()
    if not success and not skip:
        remaining = (
            await connection.scalars(
                update(fan_out_item)
                .where(
                    c.run_id == context.run_id,
                    c.fan_out_node_instance_id == row[0],
                    c.status.in_(("pending", "running")),
                )
                .values(status="skipped", updated_at=now)
                .returning(c.child_node_prefix)
            )
        ).all()
        node = node_instance.c
        for child in remaining:
            sibling = (
                await connection.execute(
                    select(node.id, node.current_attempt_id).where(
                        node.run_id == context.run_id, node.node_path == child
                    )
                )
            ).one()
            if sibling[1] is not None:
                await request_cancellation(context, now, sibling[1], cause="cancel")
                await close_undispatched_attempt(context, sibling[1])
            await close_expired_waits(context, now, sibling[0])
            status = "cancelled" if sibling[1] is not None else "skipped"
            await connection.execute(
                update(node_instance)
                .where(node.id == sibling[0])
                .values(status=status, updated_at=now)
            )
            await context.event(
                f"node.{status}",
                {
                    "node_path": child,
                    "reason": "cancel" if sibling[1] else "trigger_rule_unsatisfied",
                },
                now,
                sibling[0],
            )
            closed.add(child)
    return closed


async def cancelled_item(context: ExpiryContext, attempt_id: str) -> bool:
    item = fan_out_item.c
    failed = fan_out_item.alias("failed_sibling").c
    node = node_instance.c
    return (
        await context.connection.scalar(
            select(node.id)
            .join(
                fan_out_item,
                (item.run_id == node.run_id)
                & (item.child_node_prefix == node.node_path),
            )
            .where(
                node.run_id == context.run_id,
                node.current_attempt_id == attempt_id,
                node.status == "cancelled",
                node.top_level.is_(True),
                item.status == "skipped",
                select(failed.item_index)
                .where(
                    failed.run_id == context.run_id,
                    failed.fan_out_node_instance_id == item.fan_out_node_instance_id,
                    failed.status == "failed",
                )
                .exists(),
            )
            .limit(1)
        )
        is not None
    )

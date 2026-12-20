from datetime import datetime

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import graph, namespace, trigger_binding
from kora.engine.expiry_context import bounded_json
from kora.ir.json import JsonObject


async def webhook_row(
    reader: AsyncConnection, ns: str, graph_name: str, name: str
) -> tuple[str, str, str, int, object] | None:
    fields = trigger_binding.c
    statement = (
        select(
            fields.id,
            fields.graph_id,
            graph.c.namespace_id,
            fields.binding_revision,
            bounded_json(fields.spec, 8192),
        )
        .select_from(trigger_binding)
        .join(graph, fields.graph_id == graph.c.id)
        .join(namespace, graph.c.namespace_id == namespace.c.id)
        .where(
            namespace.c.name == ns,
            graph.c.name == graph_name,
            fields.webhook_name == name,
            fields.kind == "webhook",
        )
    )
    with await reader.execute(statement) as result:
        row = result.one_or_none()
    if row is None:
        return None
    return row[0], row[1], row[2], row[3], row[4]


async def save_webhook(
    writer: AsyncConnection,
    binding_id: str,
    graph_id: str,
    name: str,
    spec: JsonObject,
    revision: int,
    now: datetime,
) -> None:
    values = {
        "spec": spec,
        "binding_revision": revision,
        "updated_at": now,
    }
    if revision == 1:
        await writer.execute(
            insert(trigger_binding).values(
                id=binding_id,
                graph_id=graph_id,
                kind="webhook",
                webhook_name=name,
                created_at=now,
                **values,
            )
        )
    else:
        await writer.execute(
            update(trigger_binding)
            .where(trigger_binding.c.id == binding_id)
            .values(**values)
        )

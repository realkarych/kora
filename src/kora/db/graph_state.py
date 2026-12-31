from datetime import datetime
from typing import cast

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.graph_defaults import default_number
from kora.db.graph_value_json import ObjectReader
from kora.db.tables import graph as graphs
from kora.db.tables import (
    graph_rotation_state,
    graph_state_entry,
    graph_version,
    run,
)
from kora.ir.json import JsonObject
from kora.ir.topology import Rotation, RotationTarget


async def rotation_snapshot(
    connection: AsyncConnection, namespace_id: str, graph_id: str, rotation: Rotation
) -> tuple[int, str | None, str | None, int, datetime | None]:
    columns = graph_rotation_state.c
    row = (
        await connection.execute(
            select(
                columns.cursor_target_id,
                columns.last_selected_target_id,
                columns.last_run_id,
                columns.selection_count,
                columns.updated_at,
                run.c.status,
            )
            .select_from(
                graph_rotation_state.outerjoin(run, columns.last_run_id == run.c.id)
            )
            .where(columns.namespace_id == namespace_id, columns.graph_id == graph_id)
        )
    ).one_or_none()
    if row is None:
        return 0, None, None, 0, None
    cursor = (
        row[1]
        if rotation.on_failure == "hold" and row[5] in ("failed", "cancelled")
        else row[0]
    )
    index = next(
        (i for i, target in enumerate(rotation.targets) if target.id == cursor), 0
    )
    return index, row[1], row[2], row[3], row[4]


async def select_rotation(
    connection: AsyncConnection,
    namespace_id: str,
    graph_id: str,
    rotation: Rotation,
    override: str | None,
    run_id: str,
    at: datetime,
) -> RotationTarget:
    targets = rotation.targets
    if override is not None:
        return next(target for target in targets if target.id == override)
    index, _, _, count, updated = await rotation_snapshot(
        connection, namespace_id, graph_id, rotation
    )
    columns = graph_rotation_state.c
    statement = (
        insert(graph_rotation_state).values(
            namespace_id=namespace_id, graph_id=graph_id
        )
        if updated is None
        else update(graph_rotation_state).where(
            columns.namespace_id == namespace_id, columns.graph_id == graph_id
        )
    )
    await connection.execute(
        statement.values(
            cursor_target_id=targets[(index + 1) % len(targets)].id,
            last_selected_target_id=targets[index].id,
            last_run_id=run_id,
            selection_count=count + 1,
            updated_at=at,
        )
    )
    return targets[index]


async def read_rotation(
    connection: AsyncConnection, namespace_id: str, graph_id: str, name: str
) -> JsonObject | None:
    version = graph_version.c
    raw = await connection.scalar(
        select(version.ir)
        .join(graphs, version.graph_id == graphs.c.id)
        .where(
            version.graph_id == graph_id,
            graphs.c.namespace_id == namespace_id,
            version.number == default_number(graphs.c.id),
        )
    )
    document = (
        ObjectReader(raw).object()
        if isinstance(raw, str)
        else cast(JsonObject | None, raw)
    )
    if (
        not isinstance(document, dict)
        or not isinstance(graph := document.get("graph"), dict)
        or "rotation" not in graph
    ):
        return None
    rotation = Rotation.model_validate(graph["rotation"])
    index, current, last, count, updated = await rotation_snapshot(
        connection, namespace_id, graph_id, rotation
    )
    return {
        "graph": name,
        "targets": [target.model_dump(mode="json") for target in rotation.targets],
        "current_target_id": current,
        "next_target_id": rotation.targets[index].id,
        "last_run_id": f"run_{last}" if last else None,
        "selection_count": count,
        "updated_at": updated.isoformat() if updated else None,
    }


async def read_state(
    connection: AsyncConnection, namespace_id: str, graph_id: str, name: str
) -> JsonObject:
    columns = graph_state_entry.c
    rows = (
        await connection.execute(
            select(
                columns.state_key,
                columns.entry_key,
                columns.last_run_id,
                columns.updated_at,
            )
            .where(columns.namespace_id == namespace_id, columns.graph_id == graph_id)
            .order_by(columns.updated_at.desc(), columns.state_key, columns.entry_key)
            .limit(101)
        )
    ).all()
    return {
        "graph": name,
        "entries": [
            {
                "state_key": row[0],
                "entry_key": row[1],
                "last_run_id": f"run_{row[2]}" if row[2] else None,
                "updated_at": row[3].isoformat(),
            }
            for row in rows[:100]
        ],
        "has_more": len(rows) > 100,
    }

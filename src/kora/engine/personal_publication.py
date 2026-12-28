from datetime import datetime

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import node_instance, run, wait
from kora.ir.json import JsonObject


async def simulation_target(
    connection: AsyncConnection,
    namespace_id: str,
    run_id: str,
    path: str,
    attempt_id: str,
) -> tuple[str, str]:
    graph_id, node_id = (
        await connection.execute(
            select(run.c.graph_id, node_instance.c.id)
            .join(node_instance, node_instance.c.run_id == run.c.id)
            .where(
                run.c.namespace_id == namespace_id,
                run.c.id == run_id,
                node_instance.c.node_path == path,
                node_instance.c.top_level.is_(True),
                node_instance.c.current_attempt_id == attempt_id,
            )
        )
    ).one()
    return graph_id, node_id


async def record_simulation(
    connection: AsyncConnection, node_id: str, observation: JsonObject, now: datetime
) -> None:
    await connection.execute(
        insert(wait).values(
            id=node_id,
            node_instance_id=node_id,
            kind="simulation",
            status="resolved",
            observation=observation,
            created_at=now,
            updated_at=now,
        )
    )

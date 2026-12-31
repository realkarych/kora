from datetime import datetime

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import node_instance, personal_publication_action, run, wait
from kora.db.types import as_json_value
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
    connection: AsyncConnection,
    run_id: str,
    node_id: str,
    attempt_id: str,
    observation: JsonObject,
    now: datetime,
) -> None:
    destination = str(observation["destination"])
    await connection.execute(
        insert(personal_publication_action).values(
            run_id=run_id,
            node_instance_id=node_id,
            attempt_id=attempt_id,
            reservation_id=attempt_id,
            destination=destination,
            provider=destination.partition(":")[0],
            mode="dry_run",
            on_existing="reuse",
            intent_digest=observation["intent_digest"],
            state="reconciled",
            action_document={"action": observation},
            created_at=now,
            updated_at=now,
        )
    )


async def saved_action(
    connection: AsyncConnection, run_id: str, node_id: str
) -> JsonObject | None:
    c = personal_publication_action.c
    row = (
        await connection.execute(
            select(c.action_document, c.intent_digest, c.state, c.mode).where(
                c.run_id == run_id, c.node_instance_id == node_id
            )
        )
    ).one_or_none()
    if row is None:
        legacy = await connection.scalar(
            select(wait.c.observation).where(
                wait.c.id == node_id,
                wait.c.node_instance_id == node_id,
                wait.c.kind == "simulation",
                wait.c.status == "resolved",
            )
        )
        value = as_json_value(legacy)
        return value if isinstance(value, dict) else None
    action = as_json_value(row[0].get("action"))
    if (
        not isinstance(action, dict)
        or action.get("intent_digest") != row[1]
        or action.get("node_instance_id") != "node_" + node_id
        or (row[3] == "live" and action.get("publication_status") != row[2])
    ):
        raise ValueError("Invalid publication action.")
    return action

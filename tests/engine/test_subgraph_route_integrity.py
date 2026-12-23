from dataclasses import replace

import pytest
from sqlalchemy import delete, select, update

from kora.db.connection import Database
from kora.db.tables import artifact_version, attempt, attempt_dispatcher, node_instance
from tests.engine.subgraph_support import loop_case


@pytest.mark.asyncio
@pytest.mark.parametrize("mask_target", [False, True])
async def test_reopened_loop_refuses_rejection_after_target_publication(
    database: Database,
    mask_target: bool,
) -> None:
    loop = await loop_case(database)
    await loop.step()
    await loop.step()
    await loop.finish("loop@1.seed")
    await loop.step()
    await loop.finish("loop@1.find", b'{"left":true,"stop":true}')
    for _ in range(3):
        await loop.step()
    await loop.finish("loop@1.left")
    await loop.step()
    await loop.step()
    await loop.finish("loop@1.end")
    node = node_instance.c
    async with database.transaction() as writer:
        gate = node.node_path == "loop@1.exit"
        selected = await writer.scalar(select(node.branch_selection).where(gate))
        await writer.execute(
            update(node_instance).where(gate).values(branch_selection=[])
        )
        target = node.node_path == "loop@1.end"
        completed = await writer.scalar(
            select(attempt_dispatcher.c.id)
            .join(attempt, attempt.c.id == attempt_dispatcher.c.attempt_id)
            .join(node_instance, node.id == attempt.c.node_instance_id)
            .where(target, node.status == "succeeded", attempt.c.status == "succeeded")
        )
        if mask_target:
            await writer.execute(
                delete(artifact_version).where(
                    artifact_version.c.node_instance_id
                    == select(node.id).where(target).scalar_subquery()
                )
            )
            await writer.execute(
                update(node_instance)
                .where(target)
                .values(status="cancelled", attempt_count=0, current_attempt_id=None)
            )
    await database.close()
    reopened = Database(database.settings)

    try:
        resumed = replace(loop, database=reopened)
        changed = await resumed.step()
        _, rows, _ = await resumed.graph.promotion.snapshot(reopened)
    finally:
        await reopened.close()

    nodes = {row["node_path"]: row for row in rows}
    assert selected == ["end"]
    assert completed is not None
    assert not changed
    assert nodes["loop"]["subgraph_attempt"] == 1
    assert not any(str(path).startswith("loop@2.") for path in nodes)

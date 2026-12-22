import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import select, update

from kora.db.connection import Database
from kora.db.tables import (
    artifact_lineage,
    artifact_version,
    node_instance,
)
from tests.engine.subgraph_support import first_iteration, loop_case
from tests.engine.test_join_readiness import EMPTY


@pytest.mark.asyncio
async def test_exit_and_downstream_after_restart(database: Database) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)

    assert await loop.step()
    assert await loop.step()
    await database.close()
    reopened = Database(database.settings)
    try:
        loop = replace(loop, database=reopened)
        assert await loop.step()
        await loop.finish("loop@2.find", b'{"left":false,"stop":true}')
        assert await loop.step()
        assert await loop.step()
        assert await loop.step()
        await loop.finish("loop@2.right")
        assert await loop.step()
        assert await loop.step()
        await loop.finish("loop@2.end")
        assert await loop.step()
        assert await loop.step()
        await loop.finish("after")
        assert await loop.step()
        saved, rows, events = await loop.graph.promotion.snapshot(reopened)
        capacity = await loop.graph.capacity(reopened)
        async with reopened.read_transaction() as reader:
            links = (
                await reader.execute(
                    select(
                        artifact_lineage.c.consumed_artifact_version_id,
                        artifact_lineage.c.relation,
                    )
                    .join(
                        artifact_version,
                        artifact_version.c.id == artifact_lineage.c.artifact_version_id,
                    )
                    .join(
                        node_instance,
                        node_instance.c.id == artifact_version.c.node_instance_id,
                    )
                    .where(
                        node_instance.c.node_path == "loop@2.find",
                        artifact_lineage.c.input_name == "prior",
                    )
                )
            ).all()
    finally:
        await reopened.close()

    nodes = {row["node_path"]: row for row in rows}
    assert saved["status"] == "succeeded"
    assert nodes["loop"]["subgraph_attempt"] == 2
    assert nodes["loop@1.decide"]["branch_selection"] == ["left"]
    assert nodes["loop@2.decide"]["branch_selection"] == ["right"]
    assert (
        nodes["loop@1.right"]["status"] == nodes["loop@2.left"]["status"] == "skipped"
    )
    assert "loop@2.seed" not in nodes
    assert (
        nodes["loop@1.find"]["consumed_versions"]
        == nodes["loop@2.find"]["consumed_versions"]
    )
    assert nodes["after"]["status"] == "succeeded"
    assert len(links) == 2
    assert {link.relation for link in links} == {"reused_invariant"}
    assert nodes["loop@1.find"]["consumed_versions"] == {
        "prior": links[0].consumed_artifact_version_id
    }
    assert links[0] == links[1]
    assert capacity == EMPTY
    assert sum(row["kind"] == "run.succeeded" for row in events) == 1


@pytest.mark.asyncio
async def test_mismatched_output_does_not_commit_a_route(database: Database) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    invalid = iter((b'{"left":true,"stop":true}', b'{"left":false,"stop":true}'))

    async def wrong_bytes(identity: str) -> bytes:
        return next(invalid)

    scheduler = replace(loop.scheduler, read_output=wrong_bytes)

    changes = [
        await scheduler.process(
            loop.graph.promotion.run_id,
            deadline=asyncio.get_running_loop().time() + 10,
            stopped=lambda: False,
        )
        for _ in range(2)
    ]
    _, rows, events = await loop.graph.promotion.snapshot(database)
    recovered = await loop.step()
    _, restored, _ = await loop.graph.promotion.snapshot(database)

    nodes = {row["node_path"]: row for row in rows}
    assert changes == [False, False]
    assert nodes["loop@1.exit"]["branch_selection"] is None
    assert nodes["loop@1.exit"]["consumed_versions"] == {}
    assert nodes["loop@1.exit"]["status"] == "pending"
    assert nodes["loop"]["subgraph_attempt"] == 1
    (rejected,) = [row for row in events if row["kind"] == "branch.output_rejected"]
    assert rejected["node_instance_id"] == nodes["loop@1.exit"]["id"]
    assert rejected["payload"] == {
        "node_path": "loop@1.exit",
        "reason": "integrity_error",
    }
    assert recovered
    exit_node = next(row for row in restored if row["node_path"] == "loop@1.exit")
    assert exit_node["branch_selection"] == []


@pytest.mark.asyncio
async def test_saved_exit_must_still_own_its_consumed_version(
    database: Database,
) -> None:
    loop = await loop_case(database)
    await first_iteration(loop)
    assert await loop.step()
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.node_path == "loop@1.exit")
            .values(consumed_versions={})
        )

    changed = await loop.step()
    _, rows, _ = await loop.graph.promotion.snapshot(database)

    assert not changed
    assert not any(str(row["node_path"]).startswith("loop@2.") for row in rows)

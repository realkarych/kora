import pytest
from sqlalchemy import update

from kora.db.connection import Database
from kora.db.graph_state import rotation_snapshot, select_rotation
from kora.db.tables import run
from kora.ir.topology import Rotation
from tests.db.seed import Seeder


def targets(*names: str, hold: bool = False) -> Rotation:
    return Rotation.model_validate(
        {
            "targets": [{"id": key, "params": {"path": key}} for key in names],
            "on_failure": "hold" if hold else "advance",
        }
    )


@pytest.mark.asyncio
async def test_cursor_survives_reorder_and_holds_failures(database: Database) -> None:
    async with database.transaction() as connection:
        seed = Seeder(connection)
        ns = await seed.namespace()
        graph = await seed.graph(ns)
        version = await seed.graph_version(graph)
        initial = await seed.run(ns, graph, version)
        second = await seed.run(ns, graph, version)
        original = targets("api", "ui", "cli")
        reordered = targets("cli", "api", "ui")
        held = targets("cli", "api", "ui", hold=True)

        one = await select_rotation(
            connection, ns, graph, original, None, initial, seed.clock.now()
        )
        override = await select_rotation(
            connection, ns, graph, reordered, "cli", initial, seed.clock.now()
        )
        two = await select_rotation(
            connection, ns, graph, reordered, None, second, seed.clock.now()
        )
        await connection.execute(
            update(run)
            .where(run.c.id == second)
            .values(status="failed", finished_at=seed.clock.now())
        )
        normal = await rotation_snapshot(connection, ns, graph, reordered)
        retry = await rotation_snapshot(connection, ns, graph, held)
        removed = await rotation_snapshot(connection, ns, graph, targets("new", "api"))

    assert [one.id, override.id, two.id] == ["api", "cli", "ui"]
    assert normal[:4] == (0, "ui", second, 2)
    assert retry[:4] == (2, "ui", second, 2)
    assert removed[0] == 0

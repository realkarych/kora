import json
import sys
from collections.abc import Sequence
from contextlib import closing
from enum import StrEnum
from typing import cast

from sqlalchemy import Connection, Engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.pool import Pool, PoolResetState

from kora.__main__ import main as installed_main
from kora.db.run_event_position_v1 import POSITION_REVISION

REVISION_SQL = "SELECT version_num FROM main.alembic_version"
POSITIONS_SQL = (
    "SELECT run_id, position, event_id FROM main.run_event_position "
    "ORDER BY run_id, position"
)
TRANSITION_SQL = (
    "SELECT operation, proof, ready FROM main.run_event_position_transition"
)
SavedPositions = tuple[tuple[str, int, str], ...]


class PreparationCut(StrEnum):
    MIGRATION = "migration"
    BACKFILL = "backfill"
    CHECKPOINT = "checkpoint"


def interrupt_preparation(cut: PreparationCut, arguments: Sequence[str]) -> int:
    written: DBAPIConnection | None = None
    committed: DBAPIConnection | None = None

    def observe_write(
        connection: Connection, cursor: object, statement: str, *details: object
    ) -> None:
        nonlocal written
        if cut is PreparationCut.MIGRATION:
            selected = (
                statement.startswith("UPDATE alembic_version ")
                and POSITION_REVISION in statement
            )
        else:
            selected = statement.startswith("INSERT INTO run_event_position (")
        if selected:
            written = connection.connection.dbapi_connection

    def observe_commit(connection: Connection) -> None:
        nonlocal committed
        if written is not None and connection.connection.dbapi_connection is written:
            committed = written

    def park_after_commit(
        native: DBAPIConnection, record: object, state: PoolResetState
    ) -> None:
        if state.terminate_only or native is not committed:
            return
        with closing(native.cursor()) as cursor:
            cursor.execute(REVISION_SQL)
            assert cursor.fetchone() == (POSITION_REVISION,)
            if cut is PreparationCut.CHECKPOINT:
                cursor.execute("PRAGMA main.wal_checkpoint(FULL)")
                checkpoint: object = cursor.fetchone()
                assert isinstance(checkpoint, tuple)
                busy, frames, checkpointed = cast(tuple[object, ...], checkpoint)
                assert busy == 0
                assert type(frames) is int
                assert frames == checkpointed
                assert frames > 0
            cursor.execute(POSITIONS_SQL)
            positions: Sequence[object] = cursor.fetchall()
            assert bool(positions) is (cut is not PreparationCut.MIGRATION)
        sys.stdout.write(json.dumps(positions) + "\n")
        sys.stdout.flush()
        sys.stdin.buffer.read(1)
        raise RuntimeError(
            "The maintenance process must be killed at its committed cut."
        )

    event.listen(Engine, "after_cursor_execute", observe_write)
    event.listen(Engine, "commit", observe_commit)
    event.listen(Pool, "reset", park_after_commit)
    return installed_main(arguments)


if __name__ == "__main__":
    sys.exit(interrupt_preparation(PreparationCut(sys.argv[1]), sys.argv[2:]))

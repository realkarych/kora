import asyncio
import socket
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def wait_for_release(control: socket.socket, seconds: int) -> None:
    control.settimeout(seconds)
    control.sendall(b"R")
    if control.recv(2) != b"L":
        raise AssertionError("expected SQLite peer release")


def hold_reader(path: Path, revision: str, control: socket.socket) -> None:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT version_num FROM alembic_version").fetchone() == (
            revision,
        )
        wait_for_release(control, 10)
        reader.rollback()


async def hold_writer(path: Path, revision: str, control: socket.socket) -> None:
    from kora.db.connection import Database
    from kora.db.migrations import current_revision
    from tests.support.databases import sqlite_settings

    previous = Database(sqlite_settings(path))
    try:
        async with previous.transaction() as writer:
            assert await writer.run_sync(current_revision) == revision
            await asyncio.to_thread(wait_for_release, control, 20)
            assert await writer.run_sync(current_revision) == revision
    finally:
        await previous.close()


def leave_uncommitted_rollback(path: Path, control: socket.socket) -> None:
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA cache_size=8").close()
        writer.execute("PRAGMA synchronous=FULL").close()
        writer.execute("BEGIN IMMEDIATE").close()
        writer.execute("UPDATE legacy_payload SET contents = zeroblob(4096)").close()
        control.settimeout(20)
        control.sendall(b"R")
        control.recv(1)
        raise AssertionError("expected interruption with a live rollback journal")


def main() -> None:
    mode, database, revision, descriptor = sys.argv[1:]
    path = Path(database)
    with socket.socket(fileno=int(descriptor)) as control:
        if not path.is_absolute():
            raise ValueError("expected an absolute SQLite path")
        if mode == "reader":
            hold_reader(path, revision, control)
        elif mode == "writer":
            asyncio.run(hold_writer(path, revision, control))
        elif mode == "rollback":
            leave_uncommitted_rollback(path, control)
        else:
            raise ValueError("unknown SQLite peer")


if __name__ == "__main__":
    main()

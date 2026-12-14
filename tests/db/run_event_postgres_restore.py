import asyncio
import os
import sys
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select

import kora
from kora.db.connection import DATABASE_URL_VARIABLE, Database, parse_database_url
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.migrations import current_revision
from kora.db.tables import event
from kora.engine.claim_context import ClaimQuery
from kora.protocols.authentication import Principal


async def verify() -> bytes:
    from tests.api.claim_support import poller
    from tests.engine.test_claim_snapshot import SELECTION
    from tests.plugins.authentication.support import AuthorityClock

    query = ClaimQuery.model_validate_json(sys.stdin.readline())
    principal = Principal.model_validate_json(sys.stdin.readline())
    expected = sys.stdin.read().splitlines()
    database = Database(parse_database_url(os.environ[DATABASE_URL_VARIABLE]))
    try:
        async with database.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
            events = await reader.scalars(select(event.c.id).order_by(event.c.id))
            assert list(events) == expected
        claims = poller(database, AuthorityClock(), SELECTION.default_stall_after)
        replay = await claims.replay(query, principal)
        return sha256(replay.encode()).digest()
    finally:
        await database.close()


if __name__ == "__main__":
    package = kora.__file__
    assert package is not None
    assert Path(package).resolve().is_relative_to(Path(sys.prefix).resolve())
    sys.path.extend(sys.argv[1:])
    sys.stdout.buffer.write(asyncio.run(verify()))

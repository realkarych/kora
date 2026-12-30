import hashlib
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.attempt_patches import (
    PatchRecord,
    expire_patches,
    read_patch_chunk,
    read_patches,
    save_patch,
)
from kora.db.connection import Database
from kora.db.tables import attempt_patch, attempt_patch_payload, run
from tests.db.seed import START, Seeder

BASE = "b" * 40
PAGE = 196_608
LIMIT = 8_388_608


async def _scope(seed: Seeder) -> tuple[str, str, str]:
    namespace = await seed.namespace()
    graph = await seed.graph(namespace)
    version = await seed.graph_version(graph)
    run_id = await seed.run(namespace, graph, version)
    node = await seed.node(run_id, "repair", "succeeded")
    return namespace, run_id, node


async def _save(
    writer: AsyncConnection,
    identity: str,
    data: bytes,
    *,
    store: bool = True,
    base: str = BASE,
) -> None:
    await save_patch(
        writer,
        identity,
        base_rev=base,
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        payload=data if store else None,
        now=START,
    )


async def _finish(
    writer: AsyncConnection, run_id: str, transcripts: str, artifacts: str
) -> None:
    await writer.execute(
        update(run)
        .where(run.c.id == run_id)
        .values(
            status="succeeded",
            finished_at=START,
            retention_version=1,
            retention={"transcripts": transcripts, "artifact_payloads": artifacts},
        )
    )


@pytest.mark.asyncio
async def test_empty_patch_and_disabled_storage_are_distinct_and_ordered(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await _scope(seed)
        other = await seed.namespace("other")
        first = await seed.attempt(node, "succeeded")
        second = await seed.attempt(node, "succeeded", 2)
        await _save(writer, second, b"", store=False, base="a" * 64)
        await _save(writer, first, b"")
    digest = hashlib.sha256(b"").hexdigest()

    async with database.read_snapshot() as reader:
        records = await read_patches(reader, namespace, run_id)
        single = await read_patches(reader, namespace, run_id, second)
        foreign = await read_patches(reader, other, run_id)
        different = await read_patches(reader, namespace, seed.new_id(), first)
        data = await read_patch_chunk(reader, records[0], 0)
        with pytest.raises(ValueError, match="invalid patch page"):
            await read_patch_chunk(reader, records[1], 0)
        rows = (await reader.execute(select(attempt_patch_payload.c.attempt_id))).all()

    assert records == (
        PatchRecord(first, "repair", BASE, 0, digest, True, True),
        PatchRecord(second, "repair", "a" * 64, 0, digest, False, False),
    )
    assert single == (records[1],)
    assert foreign == different == ()
    assert data == b""
    assert rows == [(first,)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transcripts", "artifacts"), [("1d", "30d"), ("forever", "1d")]
)
async def test_payload_expires_at_the_first_frozen_deadline(
    database: Database, transcripts: str, artifacts: str
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await _scope(seed)
        identity = await seed.attempt(node, "succeeded")
        await _save(writer, identity, b"binary\x00patch")
        await _finish(writer, run_id, transcripts, artifacts)
        before = (await writer.execute(select(run))).one()
        (record,) = await read_patches(writer, namespace, run_id)
    deadline = START + timedelta(days=1)

    async with database.transaction() as writer:
        early = await expire_patches(writer, namespace, START)
        due = await writer.scalar(select(attempt_patch.c.next_check_at))
        just_before = await expire_patches(
            writer, namespace, deadline - timedelta(microseconds=1)
        )
        data = await read_patch_chunk(writer, record, 0)
        removed = await expire_patches(writer, namespace, deadline)
        repeated = await expire_patches(writer, namespace, deadline)
    async with database.read_snapshot() as reader:
        (expired,) = await read_patches(reader, namespace, run_id)
        with pytest.raises(ValueError, match="patch payload unavailable"):
            await read_patch_chunk(reader, record, 0)
        after = (await reader.execute(select(run))).one()

    assert early == just_before == repeated == 0
    assert due == deadline
    assert data == b"binary\x00patch"
    assert removed == 1
    assert expired == PatchRecord(
        identity, "repair", BASE, 12, record.sha256, True, False
    )
    assert after == before

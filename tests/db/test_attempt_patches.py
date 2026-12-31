import hashlib
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.attempt_patches import (
    PatchRecord,
    expire_patches,
    read_patch_chunk,
    read_patches,
    save_patch,
)
from kora.db.connection import Database
from kora.db.tables import attempt, attempt_patch, attempt_patch_payload, run
from kora.db.transactions import WriterTransactionError, writer_transaction
from tests.db.seed import START, Seeder

BASE = "b" * 40
PAGE = 196_608
LIMIT = 8_388_608


async def seed_patch_scope(seed: Seeder) -> tuple[str, str, str]:
    namespace = await seed.namespace()
    graph = await seed.graph(namespace)
    version = await seed.graph_version(graph)
    run_id = await seed.run(namespace, graph, version)
    node = await seed.node(run_id, "repair", "succeeded")
    return namespace, run_id, node


async def save_bytes(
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
        namespace, run_id, node = await seed_patch_scope(seed)
        other = await seed.namespace("other")
        first = await seed.attempt(node, "succeeded")
        second = await seed.attempt(node, "succeeded", 2)
        await save_bytes(writer, second, b"", store=False, base="a" * 64)
        await save_bytes(writer, first, b"")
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
        namespace, run_id, node = await seed_patch_scope(seed)
        identity = await seed.attempt(node, "succeeded")
        await save_bytes(writer, identity, b"binary\x00patch")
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


@pytest.mark.asyncio
async def test_largest_patch_reads_only_requested_pages_and_page_hashes(
    database: Database,
) -> None:
    data = bytes(range(256)) * (LIMIT // 256)
    last = 42 * PAGE
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        identity = await seed.attempt(node, "succeeded")
        await save_bytes(writer, identity, data, base="a" * 64)
    statements: list[str] = []

    def observe(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        statements.append(statement)

    async with database.read_snapshot() as reader:
        event.listen(reader.sync_connection, "before_cursor_execute", observe)
        try:
            (record,) = await read_patches(reader, namespace, run_id)
            end = await read_patch_chunk(reader, record, last)
            middle = await read_patch_chunk(reader, record, PAGE)
        finally:
            event.remove(reader.sync_connection, "before_cursor_execute", observe)
        for offset in (-PAGE, 1, 43 * PAGE, True):
            with pytest.raises(ValueError, match="invalid patch page"):
                await read_patch_chunk(reader, record, offset)

    assert record.size_bytes == LIMIT
    assert end == data[last:]
    assert middle == data[PAGE : PAGE * 2]
    assert len(statements) == 3
    assert "attempt_patch_payload.payload" not in statements[0]
    assert "attempt_patch_payload.page_hashes" not in statements[0]
    for statement in statements[1:]:
        assert statement.startswith("SELECT substr(attempt_patch_payload.payload,")
        assert "substr(attempt_patch_payload.page_hashes," in statement


@pytest.mark.asyncio
async def test_chunk_verification_rejects_changed_bytes_hashes_and_receipts(
    database: Database,
) -> None:
    data = b"X" * PAGE + b"tail"
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        identity = await seed.attempt(node, "succeeded")
        await save_bytes(writer, identity, data)
        (record,) = await read_patches(writer, namespace, run_id)
    change = update(attempt_patch_payload)

    async with database.transaction() as writer:
        await writer.execute(change.values(payload=data[:-1] + b"x"))
        first = await read_patch_chunk(writer, record, 0)
        with pytest.raises(ValueError, match="invalid patch page"):
            await read_patch_chunk(writer, record, PAGE)
        await writer.execute(change.values(payload=data, page_hashes=b"x" * 64))
        with pytest.raises(ValueError, match="invalid patch page"):
            await read_patch_chunk(writer, record, 0)
        await writer.execute(change.values(page_hashes=b"x" * 32))
        with pytest.raises(ValueError, match="patch payload unavailable"):
            await read_patch_chunk(writer, record, 0)
        await writer.execute(change.values(payload=data[:-1], page_hashes=b"x" * 64))
        with pytest.raises(ValueError, match="patch payload unavailable"):
            await read_patch_chunk(writer, record, 0)
        await writer.execute(change.values(payload=data))
        with pytest.raises(ValueError, match="patch payload unavailable"):
            await read_patch_chunk(writer, replace(record, base_rev="c" * 40), 0)

    assert first == data[:PAGE]


@pytest.mark.asyncio
async def test_patch_validation_refuses_invalid_fields_and_non_success(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        failed = await seed.attempt(node, "failed")
        identity = await seed.attempt(node, "succeeded", 2)
    digest = hashlib.sha256(b"x").hexdigest()

    async with database.transaction() as writer:
        with pytest.raises(ValueError, match="cannot accept"):
            await save_bytes(writer, failed, b"x")
        with pytest.raises(ValueError, match="invalid patch identity"):
            await save_bytes(writer, f"att_{identity}", b"x")
        for base, size, sha256, payload in (
            (BASE, -1, digest, None),
            (BASE, LIMIT + 1, digest, None),
            (BASE, True, digest, b"x"),
            (BASE, 0, digest, None),
            (BASE, 1, digest[:-1], None),
            (BASE, 1, "G" * 64, None),
            (BASE, 1, f"sha256:{digest}", b"x"),
            (BASE * 2, 1, digest, None),
            ("z" * 40, 1, digest, None),
            ("b" * 41, 1, digest, None),
            (BASE, 1, digest, b"y"),
            (BASE, 2, digest, b"x"),
        ):
            with pytest.raises(ValueError, match="invalid patch"):
                await save_patch(
                    writer,
                    identity,
                    base_rev=base,
                    size_bytes=size,
                    sha256=sha256,
                    payload=payload,
                    now=START,
                )
        empty = await read_patches(writer, namespace, run_id)
        await save_bytes(writer, identity, b"x")
        with pytest.raises(ValueError, match="cannot accept"):
            await save_bytes(writer, identity, b"y")
        (saved,) = await read_patches(writer, namespace, run_id)

    assert empty == ()
    assert saved.sha256 == digest


@pytest.mark.asyncio
async def test_attempt_and_patch_rollback_together_if_final_check_refuses(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        identity = await seed.attempt(node)

    def refuse() -> None:
        raise PermissionError("publication refused")

    async def publish() -> None:
        async with database.transaction() as writer:
            await writer.execute(update(attempt).values(status="succeeded"))
            await save_bytes(writer, identity, b"data")
            writer_transaction(writer).before_commit(refuse)

    with pytest.raises(PermissionError, match="publication refused"):
        await publish()
    async with database.read_snapshot() as reader:
        with pytest.raises(WriterTransactionError):
            await save_bytes(reader, identity, b"data")
        with pytest.raises(WriterTransactionError):
            await expire_patches(reader, namespace, START)
        status = await reader.scalar(select(attempt.c.status))
        receipt = await reader.scalar(select(attempt_patch.c.attempt_id))
        payload = await reader.scalar(select(attempt_patch_payload.c.attempt_id))
        records = await read_patches(reader, namespace, run_id)

    assert status == "running"
    assert receipt is payload is None
    assert records == ()


@pytest.mark.asyncio
async def test_metadata_query_rejects_overflow_without_truncation(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        ids = [await seed.attempt(node, "succeeded", n) for n in range(1, 514)]
        command = insert(attempt_patch).values(
            namespace_id=namespace,
            run_id=run_id,
            base_rev=BASE,
            size_bytes=1,
            sha256="d" * 64,
            stored=False,
        )
        await writer.execute(
            command, [{"attempt_id": key} for key in reversed(ids[:512])]
        )

    async with database.transaction() as writer:
        full = await read_patches(writer, namespace, run_id)
        await writer.execute(command.values(attempt_id=ids[-1]))
        with pytest.raises(ValueError, match="too many attempt patches"):
            await read_patches(writer, namespace, run_id)
        (last,) = await read_patches(writer, namespace, run_id, ids[-1])

    assert [record.attempt_id for record in full] == ids[:512]
    assert last.attempt_id == ids[-1]


@pytest.mark.asyncio
async def test_expiry_bounds_work_and_reschedules_unfinished_runs(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        other = await seed.namespace("other")
        for number in range(1, 19):
            await save_bytes(
                writer, await seed.attempt(node, "succeeded", number), b"same"
            )

    async with database.transaction() as writer:
        waiting = await expire_patches(writer, namespace, START)
        await _finish(writer, run_id, "0d", "forever")
        wrong_scope = await expire_patches(writer, other, START)
        immediate = await expire_patches(writer, namespace, START)
        first = await read_patches(writer, namespace, run_id)
        later = await expire_patches(writer, namespace, START + timedelta(seconds=30))
        after = await read_patches(writer, namespace, run_id)

    assert waiting == wrong_scope == 0
    assert immediate == 2
    assert [record.present for record in first] == [True] * 16 + [False] * 2
    assert later == 16
    assert after == tuple(replace(record, present=False) for record in first)


@pytest.mark.asyncio
async def test_corrupt_or_missing_policy_cannot_expire_bytes_or_block_valid_runs(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        graph = await seed.graph(namespace)
        version = await seed.graph_version(graph)
        runs = await seed.runs(namespace, graph, version, 6)
        for run_id in runs:
            node = await seed.node(run_id, "fix")
            await save_bytes(writer, await seed.attempt(node, "succeeded"), b"same")
        await _finish(writer, runs[0], "0d", "invalid")
        await _finish(writer, runs[1], "forever", "forever")
        await _finish(writer, runs[2], "9" * 5000 + "d", "9999999d")
        await _finish(writer, runs[3], "forever", "0d")
        await _finish(writer, runs[4], "0d", "0d")
        await writer.execute(
            update(run).where(run.c.id == runs[4]).values(finished_at=None)
        )
        await writer.execute(
            update(run)
            .where(run.c.id == runs[5])
            .values(status="succeeded", finished_at=START)
        )

    async with database.transaction() as writer:
        removed = await expire_patches(writer, namespace, START)
        records = [(await read_patches(writer, namespace, key))[0] for key in runs]
        checks = (
            await writer.scalars(
                select(attempt_patch.c.next_check_at).order_by(
                    attempt_patch.c.attempt_id
                )
            )
        ).all()
        await _finish(writer, runs[0], "0d", "0d")
        repaired = await expire_patches(
            writer, namespace, START + timedelta(seconds=30)
        )

    assert removed == repaired == 1
    assert [record.present for record in records] == [
        True,
        True,
        True,
        False,
        True,
        True,
    ]
    retry = START + timedelta(seconds=30)
    assert checks == [retry, None, None, None, retry, retry]


@pytest.mark.asyncio
async def test_misbound_run_cannot_expose_or_expire_another_runs_payload(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace, run_id, node = await seed_patch_scope(seed)
        identity = await seed.attempt(node, "succeeded")
        await save_bytes(writer, identity, b"retained")
        (record,) = await read_patches(writer, namespace, run_id)
        graph = await seed.graph(namespace, name="other")
        other = await seed.run(namespace, graph, await seed.graph_version(graph))
        await _finish(writer, other, "0d", "0d")
        await writer.execute(update(attempt_patch).values(run_id=other))

    async with database.transaction() as writer:
        visible = await read_patches(writer, namespace, other)
        with pytest.raises(ValueError, match="patch payload unavailable"):
            await read_patch_chunk(writer, record, 0)
        removed = await expire_patches(writer, namespace, START)
        retained = await writer.scalar(select(attempt_patch_payload.c.attempt_id))

    assert visible == ()
    assert removed == 0
    assert retained == identity

from pathlib import Path

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from kora.db.connection import Database
from kora.db.judge_preferences import StoredPreference, read_preference, save_preference
from kora.db.migrations import upgrade_database
from kora.db.tables import judge_preference
from kora.db.transactions import WriterTransactionError
from tests.db.seed import DIGEST, Seeder
from tests.support.databases import encoded_sqlite_settings

FIRST = StoredPreference("a" * 64, '{"enabled":true,"question":"Ready?"}')
NEXT = StoredPreference("b" * 64, '{"enabled":false}')


@pytest.mark.asyncio
async def test_preference_compare_and_swap_is_private_to_actor_and_graph_version(
    database: Database,
) -> None:
    other = "1" * 64
    async with database.transaction() as writer:
        seed = Seeder(writer)
        graph = await seed.graph(await seed.namespace())
        version = await seed.graph_version(graph)
        later = await seed.graph_version(graph, number=2)

    async with database.transaction() as writer:
        initial = await read_preference(writer, version, DIGEST)
        absent = await save_preference(writer, version, DIGEST, FIRST.revision, NEXT)
        created = await save_preference(writer, version, DIGEST, None, FIRST)
        duplicate = await save_preference(writer, version, DIGEST, None, NEXT)
        distinct_actor = await save_preference(writer, version, other, None, FIRST)
        distinct_version = await save_preference(writer, later, DIGEST, None, FIRST)
    async with database.read_snapshot() as reader:
        prior = await read_preference(reader, version, DIGEST)
    async with database.transaction() as writer:
        updated = await save_preference(writer, version, DIGEST, FIRST.revision, NEXT)
    async with database.transaction() as writer:
        stale = await save_preference(writer, version, DIGEST, FIRST.revision, FIRST)
    async with database.read_snapshot() as reader:
        current = await read_preference(reader, version, DIGEST)
        untouched_actor = await read_preference(reader, version, other)
        untouched_version = await read_preference(reader, later, DIGEST)
        missing = await read_preference(reader, later, other)

    assert initial is None
    assert absent is False
    assert created
    assert distinct_actor
    assert distinct_version
    assert duplicate is False
    assert prior == FIRST
    assert updated
    assert stale is False
    assert current == NEXT
    assert untouched_actor == untouched_version == FIRST
    assert missing is None
    assert "Ready?" not in repr(prior)


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be"])
async def test_preference_limit_is_in_utf8_bytes_on_utf16_sqlite(
    tmp_path: Path, encoding: str
) -> None:
    settings = encoded_sqlite_settings(tmp_path / "utf16.db", encoding)
    await upgrade_database(settings)
    database = Database(settings)
    value = StoredPreference(FIRST.revision, '{"question":"' + "x" * 4081 + '"}')
    try:
        async with database.transaction() as writer:
            seed = Seeder(writer)
            graph = await seed.graph(await seed.namespace())
            version = await seed.graph_version(graph)

        async with database.transaction() as writer:
            saved = await save_preference(writer, version, DIGEST, None, value)
        async with database.read_snapshot() as reader:
            current = await read_preference(reader, version, DIGEST)

        assert len(value.document.encode()) == 4096
        assert saved
        assert current == value
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_schema_enforces_one_bounded_document_for_an_existing_version(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        graph = await seed.graph(await seed.namespace())
        version = await seed.graph_version(graph)
        missing = seed.new_id()
    document = '{"question":"' + "界" * 1360 + 'x"}'
    preference = StoredPreference(FIRST.revision, document)
    row = insert(judge_preference).values(
        graph_version_id=version,
        actor_digest=DIGEST,
        revision=FIRST.revision,
        document=document.encode(),
    )

    for invalid in (
        row.values(graph_version_id=missing),
        row.values(actor_digest="a" * 63),
        row.values(actor_digest="A" * 64),
        row.values(revision="1" * 63),
        row.values(revision="g" * 64),
        row.values(document=b""),
        row.values(document=document.encode() + b" "),
    ):
        with pytest.raises(IntegrityError):
            async with database.transaction() as writer:
                await writer.execute(invalid)
    with pytest.raises(IntegrityError):
        async with database.transaction() as writer:
            await save_preference(writer, missing, DIGEST, None, FIRST)
    async with database.transaction() as writer:
        created = await save_preference(writer, version, DIGEST, None, preference)
    with pytest.raises(IntegrityError):
        async with database.transaction() as writer:
            await writer.execute(row)
    async with database.read_snapshot() as reader:
        value = await read_preference(reader, version, DIGEST)
        stored = (
            await reader.execute(select(judge_preference.c.document))
        ).scalar_one()

    assert len(document.encode()) == 4096
    assert created
    assert value == preference
    assert stored == document.encode()


@pytest.mark.asyncio
async def test_storage_rejects_invalid_inputs_and_refuses_corrupt_utf8(
    database: Database,
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        graph = await seed.graph(await seed.namespace())
        version = await seed.graph_version(graph)
        await writer.execute(
            insert(judge_preference).values(
                graph_version_id=version,
                actor_digest=DIGEST,
                revision=FIRST.revision,
                document=b"private\xff",
            )
        )
    other = "e" * 64

    async with database.transaction() as writer:
        for invalid in (
            StoredPreference("Z" * 64, "{}"),
            StoredPreference(FIRST.revision, ""),
            StoredPreference(FIRST.revision, "界" * 1366),
            StoredPreference(FIRST.revision, "x" * 4097),
            StoredPreference(FIRST.revision, "private\x00"),
            StoredPreference(FIRST.revision, "private\ud800"),
        ):
            with pytest.raises(ValueError, match="^invalid judge preference "):
                await save_preference(writer, version, other, None, invalid)
        with pytest.raises(ValueError, match="digest"):
            await save_preference(writer, version, other, "invalid", FIRST)
        with pytest.raises(ValueError, match="digest"):
            await save_preference(writer, version, "A" * 64, None, FIRST)
    async with database.read_snapshot() as reader:
        with pytest.raises(ValueError, match="^invalid judge preference encoding$"):
            await read_preference(reader, version, DIGEST)
        with pytest.raises(ValueError, match="digest"):
            await read_preference(reader, version, "bad")
        with pytest.raises(ValueError, match="version"):
            await read_preference(reader, "wrong", DIGEST)
        with pytest.raises(WriterTransactionError):
            await save_preference(reader, version, other, None, NEXT)
        missing = await read_preference(reader, version, other)

    assert missing is None

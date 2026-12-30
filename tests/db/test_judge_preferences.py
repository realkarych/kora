import pytest

from kora.db.connection import Database
from kora.db.judge_preferences import StoredPreference, read_preference, save_preference
from tests.db.seed import DIGEST, Seeder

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

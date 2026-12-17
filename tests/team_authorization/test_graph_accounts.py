import asyncio
from dataclasses import dataclass

import pytest
import pytest_asyncio
from sqlalchemy import insert, select

from kora.db.connection import Database
from kora.db.tables import run
from kora.db.types import JsonValue
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from tests.db.closing import ConnectionLedger
from tests.db.seed import START, Seeder
from tests.engine.claim_support import wait_for_claim_waiter


@dataclass(frozen=True)
class Deployment:
    namespace_id: str
    graph_id: str
    version_id: str
    other_graph_id: str
    other_version_id: str
    legacy_id: str

    def start(self, seed: Seeder) -> dict[str, object]:
        return seed.run_values(self.namespace_id, self.graph_id, self.version_id)


@pytest_asyncio.fixture
async def deployment(database: Database, accounts: GraphAccounts) -> Deployment:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        graph = await seed.graph(namespace)
        other = await seed.graph(namespace, "other")
        version = await seed.graph_version(graph)
        alternate = await seed.graph_version(other)
        legacy = await seed.run(namespace, graph, version)
    return Deployment(namespace, graph, version, other, alternate, legacy)


async def bindings(
    database: Database, accounts: GraphAccounts
) -> list[tuple[str, str, int]]:
    fields = accounts.bindings.c
    async with database.read_transaction() as reader:
        with await reader.execute(
            select(fields.run_id, fields.graph_id, fields.revision).order_by(
                fields.revision
            )
        ) as rows:
            return [(row.run_id, row.graph_id, row.revision) for row in rows]


@pytest.mark.asyncio
async def test_revision_is_pinned_for_each_new_run_and_never_rebound(
    database: Database, accounts: GraphAccounts, deployment: Deployment
) -> None:
    ledger = ConnectionLedger(database)
    namespace, graph = deployment.namespace_id, deployment.graph_id
    async with database.transaction() as writer:
        seed = Seeder(writer)
        original = deployment.start(seed)
        another = deployment.start(seed)
        old_id, new_id = str(original["id"]), str(another["id"])
        await accounts.set_enabled(writer, namespace, graph, True, START)
        await accounts.insert_run(writer, original)
        await accounts.guard_claim(writer, namespace, graph, old_id)

    async with database.read_transaction() as reader:
        await accounts.require_current(reader, namespace, graph, old_id)
        with pytest.raises(GraphAccountRejected):
            await accounts.require_current(
                reader, namespace, graph, deployment.legacy_id
            )
    async with database.transaction() as writer:
        revoked = await accounts.set_enabled(writer, namespace, graph, False, START)
    async with database.transaction() as writer:
        with pytest.raises(GraphAccountRejected):
            await accounts.guard_claim(writer, namespace, graph, old_id)
        with pytest.raises(GraphAccountRejected):
            await accounts.insert_run(writer, another)
    async with database.transaction() as writer:
        enabled = await accounts.set_enabled(writer, namespace, graph, True, START)
        await accounts.insert_run(writer, another)
        await accounts.guard_claim(writer, namespace, graph, new_id)
        with pytest.raises(GraphAccountRejected):
            await accounts.guard_claim(writer, namespace, graph, old_id)
    async with database.read_transaction() as reader:
        with pytest.raises(GraphAccountRejected):
            await accounts.require_current(reader, namespace, graph, old_id)
        await accounts.require_current(reader, namespace, graph, new_id)
        ids = (await reader.execute(select(run.c.id))).scalars().all()

    assert revoked == 2
    assert enabled == 3
    assert set(ids) == {deployment.legacy_id, old_id, new_id}
    assert await bindings(database, accounts) == [
        (old_id, graph, 1),
        (new_id, graph, 3),
    ]
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "permissions",
    [
        {},
        {"version": 1, "tools": []},
        {"version": 1, "secrets": []},
        {"version": 1, "tools": [], "secrets": [], "other": False},
        {"version": True, "tools": [], "secrets": []},
        {"version": 1.0, "tools": [], "secrets": []},
        {"version": 2, "tools": [], "secrets": []},
        {"version": 1, "tools": ["shell"], "secrets": []},
        {"version": 1, "tools": [], "secrets": ["secret-name"]},
        {"version": 1, "tools": {}, "secrets": []},
        {"version": 1, "tools": [], "secrets": None},
        {"version": 1, "tools": ["x" * 4096], "secrets": []},
        [],
        False,
        "unknown",
    ],
)
async def test_unsupported_new_permissions_never_fall_back_to_a_valid_revision(
    database: Database,
    accounts: GraphAccounts,
    deployment: Deployment,
    permissions: JsonValue,
) -> None:
    namespace, graph = deployment.namespace_id, deployment.graph_id
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await accounts.set_enabled(writer, namespace, graph, True, START)
        started = deployment.start(seed)
        await accounts.insert_run(writer, started)
        await writer.execute(
            insert(accounts.revisions).values(
                graph_id=graph,
                revision=2,
                enabled=True,
                permissions=permissions,
                **seed.stamps(),
            )
        )
        next_run = deployment.start(seed)

    async with database.transaction() as writer:
        with pytest.raises(GraphAccountRejected):
            await accounts.insert_run(writer, next_run)
        with pytest.raises(GraphAccountRejected):
            await accounts.guard_claim(writer, namespace, graph, str(started["id"]))
        with pytest.raises(GraphAccountRejected):
            await accounts.require_for_skip(writer, namespace, graph, lock=True)
    async with database.read_transaction() as reader:
        with pytest.raises(GraphAccountRejected):
            await accounts.require_current(reader, namespace, graph, str(started["id"]))
        with pytest.raises(GraphAccountRejected):
            await accounts.require_for_skip(reader, namespace, graph, lock=False)
        ids = (await reader.execute(select(run.c.id))).scalars().all()

    assert set(ids) == {deployment.legacy_id, started["id"]}
    assert await bindings(database, accounts) == [(started["id"], graph, 1)]


@pytest.mark.asyncio
async def test_graph_account_cannot_cross_a_namespace_graph_or_version(
    database: Database, accounts: GraphAccounts, deployment: Deployment
) -> None:
    namespace, graph = deployment.namespace_id, deployment.graph_id
    async with database.transaction() as writer:
        seed = Seeder(writer)
        other = await seed.namespace("another")
        data = deployment.start(seed)
        await accounts.set_enabled(
            writer, namespace, deployment.other_graph_id, True, START
        )

    async with database.transaction() as writer:
        with pytest.raises(GraphAccountRejected):
            await accounts.insert_run(writer, data)
        with pytest.raises(GraphAccountRejected):
            await accounts.set_enabled(writer, other, graph, True, START)
        await accounts.set_enabled(writer, namespace, graph, True, START)
        with pytest.raises(GraphAccountRejected):
            await accounts.require_for_skip(writer, other, graph, lock=True)
        with pytest.raises(GraphAccountRejected):
            await accounts.insert_run(writer, data | {"namespace_id": other})
        with pytest.raises(GraphAccountRejected):
            await accounts.insert_run(
                writer, data | {"graph_version_id": deployment.other_version_id}
            )
        await accounts.insert_run(writer, data)
        with pytest.raises(GraphAccountRejected):
            await accounts.guard_claim(
                writer, namespace, deployment.other_graph_id, str(data["id"])
            )
    async with database.read_transaction() as reader:
        with pytest.raises(GraphAccountRejected):
            await accounts.require_current(reader, other, graph, str(data["id"]))
        with pytest.raises(GraphAccountRejected):
            await accounts.require_for_skip(reader, other, graph, lock=False)

    assert await bindings(database, accounts) == [(data["id"], graph, 1)]


@pytest.mark.asyncio
async def test_cancelled_start_rolls_back_both_rows(
    database: Database, accounts: GraphAccounts, deployment: Deployment
) -> None:
    ledger = ConnectionLedger(database)
    async with database.transaction() as writer:
        await accounts.set_enabled(
            writer, deployment.namespace_id, deployment.graph_id, True, START
        )
        data = deployment.start(Seeder(writer))
    bound = asyncio.Event()

    async def start() -> None:
        async with database.transaction() as writer:
            await accounts.insert_run(writer, data)
            bound.set()
            await asyncio.Future[None]()

    task = asyncio.create_task(start())
    try:
        async with asyncio.timeout(10):
            await bound.wait()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with database.read_transaction() as reader:
        ids = (await reader.execute(select(run.c.id))).scalars().all()

    assert ids == [deployment.legacy_id]
    assert await bindings(database, accounts) == []
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["claim", "start", "enable"])
async def test_change_during_writer_wait_is_visible_after_commit(
    database: Database, accounts: GraphAccounts, deployment: Deployment, operation: str
) -> None:
    ledger = ConnectionLedger(database)
    namespace, graph = deployment.namespace_id, deployment.graph_id
    async with database.transaction() as writer:
        seed = Seeder(writer)
        await accounts.set_enabled(writer, namespace, graph, True, START)
        first, second = deployment.start(seed), deployment.start(seed)
        await accounts.insert_run(writer, first)

    async def contend() -> int | None:
        async with database.transaction() as writer:
            if operation == "start":
                await accounts.insert_run(writer, second)
            elif operation == "claim":
                await accounts.guard_claim(writer, namespace, graph, str(first["id"]))
            else:
                return await accounts.set_enabled(writer, namespace, graph, True, START)
        return None

    async with asyncio.timeout(10):
        async with database.transaction() as writer:
            await accounts.set_enabled(writer, namespace, graph, False, START)
            task = asyncio.create_task(contend())
            await wait_for_claim_waiter(database)
            assert not task.done()
        if operation == "enable":
            revision = await task
            assert revision == 3
        else:
            with pytest.raises(GraphAccountRejected):
                await task
    async with database.read_transaction() as reader:
        ids = (await reader.execute(select(run.c.id))).scalars().all()
        with pytest.raises(GraphAccountRejected):
            await accounts.require_current(reader, namespace, graph, str(first["id"]))

    assert set(ids) == {first["id"], deployment.legacy_id}
    assert await bindings(database, accounts) == [(first["id"], graph, 1)]
    assert ledger.outstanding == 0

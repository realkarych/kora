from dataclasses import dataclass, replace
from hashlib import sha256

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Database
from kora.db.dependency_reads import (
    BodyIteration,
    DependencyNodeState,
    read_dependency_node,
    selected_target,
)
from kora.db.tables import artifact_version, attempt, node_instance
from kora.engine.attempt_publication import BranchGate, inputs_current, published_input
from tests.db.native_read_support import owned_reader
from tests.db.seed import DIGEST, Seeder
from tests.db.test_graph_physical_work import select_runs

TARGETS = ("left", "right")


@dataclass(frozen=True)
class Route:
    run_id: str
    body: BodyIteration | None
    owner: str
    left: str
    right: str
    version: str

    async def choice(
        self,
        reader: AsyncConnection,
        targets: tuple[str, ...] = TARGETS,
    ) -> str | None:
        return await selected_target(
            reader,
            self.run_id,
            "decide",
            targets,
            consumed={"choice": self.version},
            source=("find", "summary"),
            body=self.body,
        )

    async def left_state(self, reader: AsyncConnection) -> DependencyNodeState | None:
        return await read_dependency_node(
            reader,
            self.run_id,
            "left",
            "command",
            "all_success",
            node_id=self.left,
            body=self.body,
        )


async def wrapper(seed: Seeder, run_id: str, name: str) -> BodyIteration:
    key = await seed.node(run_id, name, "running")
    await seed.connection.execute(
        update(node_instance).where(node_instance.c.id == key).values(kind="subgraph")
    )
    return BodyIteration(key, name, 1)


async def save_route(
    seed: Seeder, run_id: str, body: BodyIteration | None, choice: str
) -> Route:
    writer = seed.connection
    number = body.number if body else 1
    prefix = f"{body.wrapper}@{number}." if body else ""
    version = seed.new_id()
    paths: dict[str, str] = {}
    for name, kind in (
        ("find", "agent"),
        ("decide", "branch"),
        ("left", "command"),
        ("right", "command"),
    ):
        status = "succeeded" if name in ("find", "decide") else "pending"
        values = seed.node_values(run_id, prefix + name, status, body is None)
        paths[name] = str(values["id"])
        values.update(kind=kind, subgraph_attempt=number)
        if name == "decide":
            values.update(
                branch_selection=[choice], consumed_versions={"choice": version}
            )
        await writer.execute(insert(node_instance).values(**values))
    worker = await seed.worker(
        await seed.token(sha256(version.encode()).hexdigest(), kind="worker"), version
    )
    active = await seed.attempt(paths["find"], "succeeded")
    await writer.execute(
        update(attempt).where(attempt.c.id == active).values(worker_id=worker)
    )
    await writer.execute(
        update(node_instance)
        .where(node_instance.c.id == paths["find"])
        .values(current_attempt_id=active, attempt_count=1)
    )
    await writer.execute(
        insert(artifact_version).values(
            id=version,
            run_id=run_id,
            node_instance_id=paths["find"],
            attempt_id=active,
            output_name="summary",
            type_name="StructuredOutput",
            contract_digest=DIGEST,
            validation_result={"outcome": "valid"},
            digest_selection={"fields": [""]},
            digest=DIGEST,
            payload_digest=DIGEST,
            size=2,
            status="published",
            payload_state="present",
            worker_id=worker,
            **seed.stamps(),
        )
    )
    return Route(run_id, body, paths["decide"], paths["left"], paths["right"], version)


@pytest.mark.asyncio
async def test_changed_selection_survives_reopening(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        (run,) = await select_runs(seed, await seed.namespace(), 1)
        body = await wrapper(seed, run.run_id, "loop")
        first = await save_route(seed, run.run_id, body, "left")
        completed = await seed.attempt(first.left, "succeeded")
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == first.left)
            .values(status="succeeded", current_attempt_id=completed, attempt_count=1)
        )
    async with database.read_transaction() as reader:
        previous = await first.choice(reader), await first.left_state(reader)
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == body.wrapper_id)
            .values(subgraph_attempt=2)
        )
        second = await save_route(
            Seeder(writer), run.run_id, replace(body, number=2), "right"
        )

    async def check_current(db: Database) -> None:
        async with db.read_transaction() as reader:
            chosen = await second.choice(reader)
            left = await second.left_state(reader)
            excluded = await second.choice(reader, ("left",))
            stale_target = await replace(second, left=first.left).left_state(reader)
            stale_input = await replace(second, version=first.version).choice(reader)
            stale_choice = await first.choice(reader)
            stale_state = await first.left_state(reader)
            top = await selected_target(reader, run.run_id, "decide", TARGETS)

        assert chosen == "right"
        assert left == DependencyNodeState("pending", True, True)
        assert excluded is None
        assert stale_target is stale_input is None
        assert stale_choice is stale_state is None
        assert top is None
        assert db.units_in_flight() == 0

    assert previous == ("left", DependencyNodeState("succeeded", False, True))
    await check_current(database)
    settings = database.settings
    await database.close()
    async with owned_reader(settings) as reopened:
        await check_current(reopened)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "old_version",
        "old_attempt",
        "missing_owner",
        "missing_target",
        "owner_attempt",
        "target_attempt",
        "wrong_level",
        "duplicate_version",
        "multiple_targets",
        "pending",
        "expired",
    ],
)
async def test_body_does_not_fall_back_to_other_instances(
    database: Database, fault: str
) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        (run,) = await select_runs(seed, await seed.namespace(), 1)
        body = await wrapper(seed, run.run_id, "loop")
        previous = await save_route(seed, run.run_id, body, "right")
        current = replace(body, number=2)
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == body.wrapper_id)
            .values(subgraph_attempt=2)
        )
        route = await save_route(seed, run.run_id, current, "right")
        owner = update(node_instance).where(node_instance.c.id == route.owner)
        if fault == "old_version":
            route = replace(route, version=previous.version)
            await writer.execute(
                owner.values(consumed_versions={"choice": route.version})
            )
        elif fault == "old_attempt":
            prior = (
                await writer.execute(
                    select(
                        artifact_version.c.attempt_id, artifact_version.c.worker_id
                    ).where(artifact_version.c.id == previous.version)
                )
            ).one()
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.node_path == "loop@2.find")
                .values(current_attempt_id=prior.attempt_id)
            )
            await writer.execute(
                update(artifact_version)
                .where(artifact_version.c.id == route.version)
                .values(attempt_id=prior.attempt_id, worker_id=prior.worker_id)
            )
        elif fault in ("missing_owner", "missing_target"):
            key = route.owner if fault == "missing_owner" else route.right
            await writer.execute(delete(node_instance).where(node_instance.c.id == key))
        elif fault == "owner_attempt":
            await writer.execute(owner.values(subgraph_attempt=1))
        elif fault == "target_attempt":
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.id == route.right)
                .values(subgraph_attempt=1)
            )
        elif fault == "wrong_level":
            await writer.execute(owner.values(top_level=True))
        elif fault == "duplicate_version":
            statement = select(artifact_version).where(
                artifact_version.c.id == route.version
            )
            row = (await writer.execute(statement)).mappings().one()
            await writer.execute(
                insert(artifact_version).values(dict(row) | {"id": seed.new_id()})
            )
        elif fault == "multiple_targets":
            await writer.execute(owner.values(branch_selection=list(TARGETS)))
        elif fault == "pending":
            await writer.execute(owner.values(status="pending", branch_selection=None))
        else:
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.id == body.wrapper_id)
                .values(deadline_expired_at=seed.clock.now())
            )

    async with database.read_transaction() as reader:
        choice = await route.choice(reader)

    assert choice is None
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_same_local_names_require_one_concrete_owner(database: Database) -> None:
    async with database.transaction() as writer:
        seed = Seeder(writer)
        run, other = await select_runs(seed, await seed.namespace(), 2)
        first = await wrapper(seed, run.run_id, "loop")
        second = await wrapper(seed, run.run_id, "other")
        route = await save_route(seed, run.run_id, first, "left")
        sibling = await save_route(seed, run.run_id, second, "right")
        top = await save_route(seed, run.run_id, None, "right")
        source = await published_input(
            writer, run.run_id, "find", "agent", "summary", "StructuredOutput"
        )
        assert source is not None
    gate = BranchGate("decide", "right", "choice")

    async with database.read_transaction() as reader:
        top_level = await inputs_current(reader, run.run_id, (source,), (gate,))
        wrong = await inputs_current(
            reader, run.run_id, (source,), (replace(gate, target="left"),)
        )
        choices = [await record.choice(reader) for record in (top, route, sibling)]
        foreign = await replace(route, run_id=other.run_id).choice(reader)
        mixed = await replace(
            route, body=replace(first, wrapper_id=second.wrapper_id)
        ).choice(reader)
        duplicate = await route.choice(reader, ("left", "left"))
        unscoped = await selected_target(reader, run.run_id, "loop@1.decide", TARGETS)
        incomplete = await selected_target(
            reader, run.run_id, "decide", TARGETS, body=first
        )

    assert top_level
    assert not wrong
    assert choices == ["right", "left", "right"]
    assert foreign is mixed is duplicate is unscoped is incomplete is None
    assert database.units_in_flight() == 0

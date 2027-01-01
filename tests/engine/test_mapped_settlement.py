import asyncio
from hashlib import sha256

import pytest
from sqlalchemy import insert, select, update

from kora.db.connection import Database
from kora.db.tables import artifact_version, graph_state_entry, node_instance, run
from kora.engine.expiry_context import ExpiryContext
from kora.engine.fan_out import claim_item, create_items, finish_item
from kora.engine.run_settlement import RunSettlementState, settle_run
from kora.ir.vcs_ref_json import canonical_bytes
from tests.db.seed import Seeder
from tests.engine.promotion_support import PromotionCase, append_pending
from tests.engine.settlement_support import finished_run, settlement_context


async def _finish_batch(
    context: ExpiryContext, wrapper: str, key: str, *, deferred: bool
) -> str:
    writer = context.connection
    seed = Seeder(writer, generator=context.identifiers)
    owner = await seed.node(context.run_id, wrapper, "succeeded")
    await create_items(
        context,
        owner,
        {"limit": 2, "wrapper": wrapper, "key": "id", "state_key": key},
        b'{"item0":{"id":"failed"},"item1":{"id":"accepted"}}',
    )
    result = seed.new_id()
    for index, state in enumerate(("failed", "succeeded")):
        path = f"{wrapper}__item{index}"
        child = await seed.node(context.run_id, path, state)
        attempt = await seed.attempt(child, state)
        await claim_item(writer, context.run_id, path, context.clock())
        success = state == "succeeded"
        if success:
            await writer.execute(
                insert(artifact_version).values(
                    id=result,
                    run_id=context.run_id,
                    node_instance_id=child,
                    attempt_id=attempt,
                    output_name="output",
                    type_name="StructuredOutput",
                    contract_digest="a" * 64,
                    validation_result={"outcome": "valid"},
                    digest_selection={"fields": [""]},
                    digest="b" * 64,
                    size=2,
                    payload_digest="b" * 64,
                    status="published",
                    payload_state="present",
                    inline={},
                    **seed.stamps(),
                )
            )
        await finish_item(
            context, path, attempt, success, skip=True, defer_state=deferred
        )
    return result


async def _seen(database: Database) -> dict[str, dict[str, object]]:
    async with database.read_snapshot() as connection:
        rows = (await connection.execute(select(graph_state_entry))).mappings().all()
    return {row["state_key"]: dict(row) for row in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_only_success_commits_eligible_mapped_outputs(
    database: Database, failure: bool
) -> None:
    case = await finished_run(database, "failed" if failure else "succeeded")
    async with database.transaction() as writer:
        context = await settlement_context(writer, case)
        await _finish_batch(context, "first", "immediate", deferred=False)
        artifact = await _finish_batch(context, "second", "later", deferred=True)
        await _finish_batch(context, "third", "immediate", deferred=True)
    original = await _seen(database)
    case.clock.advance(5)

    async with database.transaction() as writer:
        result = await settle_run(await settlement_context(writer, case))
    after = await _seen(database)
    saved, _, _ = await case.snapshot(database)
    case.clock.advance(5)
    async with database.transaction() as writer:
        duplicate = await settle_run(await settlement_context(writer, case))
    repeated = await _seen(database)

    assert result is RunSettlementState.SETTLED
    assert set(original) == {"immediate"}
    assert original["immediate"]["entry_key"] == "accepted"
    assert after["immediate"] == original["immediate"]
    assert duplicate is RunSettlementState.UNCHANGED
    assert repeated == after
    if failure:
        assert saved["status"] == "failed"
        assert after == original
    else:
        assert saved["status"] == "succeeded"
        assert set(after) == {"immediate", "later"}
        assert after["later"] == {
            "namespace_id": case.scope.namespace_id,
            "graph_id": case.scope.graph_id,
            "last_run_id": case.run_id,
            "state_key": "later",
            "entry_key": "accepted",
            "value_json": {
                "artifact_version_id": artifact,
                "digest": sha256(
                    canonical_bytes({"item": {"id": "accepted"}})
                ).hexdigest(),
            },
            "created_at": saved["finished_at"],
            "updated_at": saved["finished_at"],
        }


@pytest.mark.asyncio
async def test_interrupted_settlement_rolls_back_mapped_state_with_run(
    database: Database,
) -> None:
    case = await finished_run(database)
    async with database.transaction() as writer:
        context = await settlement_context(writer, case)
        await _finish_batch(context, "pending", "later", deferred=True)
    before = await case.snapshot(database)

    applied = asyncio.Event()
    hold = asyncio.Event()

    async def settle_and_hold() -> None:
        async with database.transaction() as writer:
            await settle_run(await settlement_context(writer, case))
            assert (
                await writer.scalar(select(graph_state_entry.c.entry_key)) == "accepted"
            )
            applied.set()
            await hold.wait()

    task = asyncio.create_task(settle_and_hold())
    try:
        await asyncio.wait_for(applied.wait(), 10)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    after = await case.snapshot(database)
    rolled_back = await _seen(database)
    async with database.transaction() as writer:
        retried = await settle_run(await settlement_context(writer, case))
    final = await _seen(database)

    assert before == after
    assert not rolled_back
    assert retried is RunSettlementState.SETTLED
    assert set(final) == {"later"}
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_concurrent_settlements_keep_one_complete_result(
    database: Database,
) -> None:
    first = await finished_run(database)
    second = await append_pending(database, first)
    await second.promote(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.run_id == second.run_id)
            .values(status="succeeded")
        )
        await writer.execute(
            update(run).where(run.c.id == second.run_id).values(needs_scheduling=False)
        )
    versions: dict[str, str] = {}
    for case in (first, second):
        async with database.transaction() as writer:
            context = await settlement_context(writer, case)
            versions[case.run_id] = await _finish_batch(
                context, "scan", "shared", deferred=True
            )
    before = await _seen(database)
    ready = asyncio.Barrier(2)

    async def finish(case: PromotionCase) -> RunSettlementState:
        await ready.wait()
        async with database.transaction() as writer:
            return await settle_run(await settlement_context(writer, case))

    async with asyncio.timeout(30):
        results = await asyncio.gather(finish(first), finish(second))
    async with database.read_snapshot() as reader:
        row = (await reader.execute(select(graph_state_entry))).mappings().one()
        statuses = list(await reader.scalars(select(run.c.status)))

    assert not before
    assert results == [RunSettlementState.SETTLED, RunSettlementState.SETTLED]
    assert statuses == ["succeeded", "succeeded"]
    assert row["state_key"] == "shared"
    assert row["entry_key"] == "accepted"
    assert row["value_json"]["artifact_version_id"] == versions[row["last_run_id"]]
    assert database.units_in_flight() == 0

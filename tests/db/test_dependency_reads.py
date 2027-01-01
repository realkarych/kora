from pathlib import Path

import pytest
from sqlalchemy import event, insert, select, update
from sqlalchemy.engine import ExecutionContext

from kora.db.connection import Database, Dialect
from kora.db.dependency_reads import (
    BodyIteration,
    DependencyNodeState,
    read_dependency_node,
)
from kora.db.tables import fan_out_item, node_instance
from kora.engine.dependency_rules import DependencyOutcome
from kora.engine.dependency_settlement import DependencySettlementState
from kora.engine.fan_out import item_decision
from tests.db.seed import DIGEST, Seeder
from tests.db.test_expiry_query_work import query_plan
from tests.db.test_graph_read_admission import executed_queries
from tests.engine.dependency_settlement_support import dependency_case, dependency_cases


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [0, 3000])
async def test_dependency_reads_are_fixed_scalar_point_queries(
    database: Database, history: int, tmp_path: Path
) -> None:
    case = await dependency_case(database)
    async with database.transaction() as writer:
        seed = Seeder(writer)
        with await writer.execute(
            select(node_instance).where(node_instance.c.id == case.node_ids["producer"])
        ) as result:
            prototype = dict(result.mappings().one())
        for offset in range(0, history, 100):
            await writer.execute(
                insert(node_instance),
                [
                    {
                        **prototype,
                        "id": seed.new_id(),
                        "node_path": f"history_{number}",
                        "consumed_versions": {"retained": "x" * 4096},
                    }
                    for number in range(offset, offset + 100)
                ],
            )

    async with database.transaction() as writer:
        with executed_queries(writer) as statements:
            outcome = await case.apply(writer)
        reads = [
            query
            for query in statements
            if query[0].startswith("SELECT") and "FROM node_instance" in query[0]
        ]
        plans = [
            await query_plan(writer, database.dialect is Dialect.POSTGRESQL, query)
            for query in reads
        ]
        (tmp_path / "dependency-query-plans.txt").write_text(
            "\n\n".join("\n".join(plan) for plan in plans)
        )

    assert outcome is DependencySettlementState.SETTLED
    assert len(reads) == 3
    for sql, _ in reads:
        assert "node_instance.run_id =" in sql
        assert "node_instance.node_path =" in sql
        assert "consumed_versions" not in sql
        assert "branch_selection" not in sql
        assert "node_instance.status IN" in sql
        assert "node_instance.current_attempt_id IS NULL" in sql
        assert "node_instance.deadline_expired_at IS NULL" in sql
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_dependency_read_never_returns_unknown_status_content(
    database: Database,
) -> None:
    case = await dependency_case(database)
    async with database.transaction() as writer:
        await writer.execute(
            update(node_instance)
            .where(node_instance.c.id == case.node_ids["producer"])
            .values(status="private-status-" * 16)
        )

    async with database.read_transaction() as reader:
        unknown = await read_dependency_node(
            reader, case.promotion.run_id, "producer", "command", "all_success"
        )
        pending = await read_dependency_node(
            reader,
            case.promotion.run_id,
            "approval",
            "human_input",
            "all_success",
            node_id=case.node_ids["approval"],
        )

    assert unknown is None
    assert pending == DependencyNodeState("pending", True, True)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_dependency_and_item_statements_recheck_state_in_the_same_transaction(
    database: Database,
) -> None:
    case, other_run = await dependency_cases(
        database, "all_success", (("succeeded", "failed"), ("succeeded", "succeeded"))
    )
    run_id, producer_id = case.promotion.run_id, case.node_ids["producer"]
    async with database.transaction() as writer:
        seed = Seeder(writer)
        batch_id = await seed.node(run_id, "items__batch", "succeeded")
        stamps = seed.stamps()
        await writer.execute(
            insert(fan_out_item),
            [
                dict(
                    run_id=run_id,
                    fan_out_node_instance_id=batch_id,
                    item_index=i,
                    item_digest=DIGEST,
                    child_node_prefix=f"items__item{i}",
                    status="pending",
                    attempts=0,
                    state_key=None,
                    entry_key=None,
                    **stamps,
                )
                for i in (0, 1)
            ],
        )

        active = await seed.attempt(producer_id, "running")
    reads: list[object] = []

    def capture(
        connection: object,
        cursor: object,
        statement: str,
        parameters: tuple[object, ...],
        context: ExecutionContext,
        many: bool,
    ) -> None:
        if statement.startswith("SELECT"):
            reads.append(context.invoked_statement)

    async with database.transaction() as writer:
        event.listen(writer.sync_connection, "before_cursor_execute", capture)
        try:
            initial = await read_dependency_node(
                writer, run_id, "producer", "command", "all_success"
            )
            first = await item_decision(
                writer, run_id, "items__item0", "items__batch", {"parallel": 1}
            )
            await writer.execute(
                update(node_instance)
                .where(node_instance.c.id == producer_id)
                .values(
                    status="running",
                    current_attempt_id=active,
                    deadline_expired_at=case.promotion.clock.now(),
                )
            )
            await writer.execute(
                update(fan_out_item)
                .where(
                    fan_out_item.c.run_id == run_id,
                    fan_out_item.c.child_node_prefix == "items__item1",
                )
                .values(status="running")
            )
            changed = await read_dependency_node(
                writer, run_id, "producer", "command", "all_success"
            )
            waiting = await item_decision(
                writer, run_id, "items__item0", "items__batch", {"parallel": 1}
            )
            alternate = await read_dependency_node(
                writer, other_run.promotion.run_id, "producer", "command", "all_success"
            )
            missing = await item_decision(
                writer,
                other_run.promotion.run_id,
                "items__item0",
                "items__batch",
                {"parallel": 1},
            )
            independent = await read_dependency_node(
                writer, run_id, "approval", "human_input", "all_success"
            )
            other = await item_decision(
                writer, run_id, "items__item0", "different_batch", {"parallel": 1}
            )
        finally:
            event.remove(writer.sync_connection, "before_cursor_execute", capture)
    async with database.read_transaction() as reader:
        observed = await read_dependency_node(
            reader, run_id, "producer", "command", "all_success"
        )
        with executed_queries(reader) as blocked:
            invalid = await read_dependency_node(
                reader,
                run_id,
                "producer",
                "command",
                "all_success",
                body=BodyIteration(producer_id, "loop", 0),
            )
        malformed = await read_dependency_node(
            reader, run_id, "BAD/PATH", "command", "all_success"
        )

    assert initial == DependencyNodeState("failed", True, True)
    assert changed == observed == DependencyNodeState("running", False, False)
    assert alternate == DependencyNodeState("succeeded", True, True)
    assert missing is DependencyOutcome.SKIPPED
    assert independent == DependencyNodeState("pending", True, True)
    assert first is DependencyOutcome.SATISFIED
    assert waiting is DependencyOutcome.WAITING
    assert other is DependencyOutcome.SKIPPED
    assert invalid is malformed is None
    assert blocked == []
    assert len(reads) == 8
    assert all(stmt is reads[0] for stmt in reads[::2])
    assert all(stmt is reads[1] for stmt in reads[1::2])
    assert reads[0] is not reads[1]
    assert database.units_in_flight() == 0

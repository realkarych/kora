from pathlib import Path

import pytest
from sqlalchemy import update

from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.connection import Database, Dialect
from kora.db.run_input_parent import sqlite_storage_width
from kora.db.tables import attempt
from kora.db.worker_claims import claim_row
from tests.db.test_grant_history_reads import row_allowance
from tests.db.test_graph_read_admission import executed_queries
from tests.db.test_run_input_parent import open_sqlite
from tests.engine.test_grant_history import seed
from tests.support.call_observation import ObservedCalls, observing_calls


@pytest.mark.asyncio
async def test_claim_row_reuses_width_expression_with_exact_byte_limit(
    tmp_path: Path,
) -> None:
    database = await open_sqlite(tmp_path, "UTF-16le")
    try:
        scope = await seed(database)
        match = attempt.c.id == scope.attempt_id
        width = await row_allowance(database, attempt)
        calls = ObservedCalls()

        async with database.read_transaction() as reader:
            with observing_calls(calls, claim_row.__code__):
                row = await claim_row(reader, attempt, match, ("id",), width)
                with pytest.raises(ClaimSourcesRejected):
                    await claim_row(reader, attempt, match, ("id",), width - 1)

        assert row is not None
        assert row["id"] == scope.attempt_id
        assert sqlite_storage_width.__code__ not in calls.functions
        assert database.units_in_flight() == 0
    finally:
        await database.close()


@pytest.mark.asyncio
async def test_claim_row_checks_all_fields_before_returning_the_attempt(
    database: Database,
) -> None:
    scope = await seed(database)
    match = attempt.c.id == scope.attempt_id
    fields = ("id", "node_instance_id", "execution_domain_id", "recovery_required")
    maximum = 65_536

    async with database.read_transaction() as reader:
        with executed_queries(reader) as queries:
            row = await claim_row(
                reader, attempt, match, fields, maximum, field_bytes=256
            )
        with pytest.raises(ClaimSourcesRejected):
            await claim_row(reader, attempt, match, fields, maximum, field_bytes=255)
        missing = await claim_row(
            reader, attempt, attempt.c.id == scope.node_id, fields, maximum
        )

    assert row is not None
    assert row["id"] == scope.attempt_id
    assert row["node_instance_id"] == scope.node_id
    assert row["execution_domain_id"] == scope.execution_domain_id
    assert row["recovery_required"] is False
    assert missing is None
    assert len(queries) == 1
    if database.dialect is Dialect.SQLITE:
        assert queries[0][1].count(maximum) == 1
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_claim_scalar_read_refuses_wide_sqlite_row(database: Database) -> None:
    scope = await seed(database)
    async with database.transaction() as writer:
        await writer.execute(update(attempt).values(error={"content": "x" * 50_000}))
        if database.dialect is Dialect.SQLITE:
            await writer.exec_driver_sql("UPDATE attempt SET created_at = 'invalid'")

    async with database.read_transaction() as reader:
        if database.dialect is Dialect.SQLITE:
            with pytest.raises(ClaimSourcesRejected):
                await claim_row(
                    reader,
                    attempt,
                    attempt.c.id == scope.attempt_id,
                    ("id", "created_at"),
                    4096,
                )
        else:
            row = await claim_row(
                reader, attempt, attempt.c.id == scope.attempt_id, ("id",), 4096
            )
            assert row is not None
            assert row["id"] == scope.attempt_id

    assert database.units_in_flight() == 0

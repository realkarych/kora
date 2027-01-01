import json
from dataclasses import replace

import pytest
from sqlalchemy import insert, text, update

from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database, Dialect
from kora.db.grant_history import GrantHistoryRejected
from kora.db.tables import attempt_dispatcher
from kora.db.worker_heartbeats import HEARTBEAT_VALUE_BYTES, heartbeat_dispatchers
from kora.engine.heartbeat_evidence import HeartbeatGrant
from tests.api.deployment_cases import evaluator
from tests.db.test_graph_read_admission import executed_queries
from tests.engine.claim_support import another_run, claim_case
from tests.engine.heartbeat_support import HEARTBEAT_LIMITS, self_closure

__all__ = ["evaluator"]


@pytest.mark.asyncio
async def test_single_dispatcher_checks_exact_closed_grant_once(
    database: Database, evaluator: Evaluator
) -> None:
    case = await claim_case(database, evaluator)
    other = await another_run(database, case)
    decision = await case.claim(database)
    assert decision.delivery is not None
    granted = decision.delivery.system
    closure = self_closure(granted)
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt_dispatcher).values(
                closed_at=closure.quiescence.closed_at,
                evidence=closure.model_dump(mode="json"),
            )
        )
    attempt_id = granted.attempt_id
    key = closure.dispatcher_key()
    dispatcher, epoch = key
    fields = tuple(HeartbeatGrant.model_fields)
    limits = HEARTBEAT_LIMITS

    async with database.read_transaction() as reader:
        with executed_queries(reader) as statements:
            found = await heartbeat_dispatchers(
                reader, attempt_id, (key,), fields, limits
            )
        batch = await heartbeat_dispatchers(
            reader, attempt_id, (key, ("missing", epoch)), fields, limits
        )
        with executed_queries(reader) as missed_queries:
            misses = [
                await heartbeat_dispatchers(reader, attempt, (lookup,), fields, limits)
                for attempt, lookup in (
                    (other.binding.attempt_id, key),
                    (attempt_id, ("missing", epoch)),
                    (attempt_id, (dispatcher, epoch + 1)),
                )
            ]
        ((sql, parameters),) = statements
        encoded: str | None = None
        if database.dialect is Dialect.SQLITE:
            plan = await reader.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)
            encoded = str(plan.all())

    assert database.units_in_flight() == 0
    if database.dialect is Dialect.SQLITE:
        assert encoded is not None
        assert "SEARCH attempt_dispatcher USING INDEX" in encoded
        assert "SCAN attempt_dispatcher" not in encoded
        assert parameters.count(limits.dispatcher_row) == 1
        assert parameters.count(2 * HEARTBEAT_VALUE_BYTES) == len(fields)
    assert len(missed_queries) == len(misses)
    assert misses == [(), (), ()]
    assert found == batch
    (row,) = found
    grant = HeartbeatGrant.model_validate(row)
    assert grant.closed_at == closure.quiescence.closed_at
    assert grant.evidence == closure


@pytest.mark.asyncio
async def test_single_dispatcher_guards_row_and_projected_fields(
    database: Database, evaluator: Evaluator
) -> None:
    case = await claim_case(database, evaluator)
    decision = await case.claim(database)
    assert decision.delivery is not None
    granted = decision.delivery.system
    attempt_id = granted.attempt_id
    dispatcher = granted.current_grant.dispatcher_id
    keys = ((dispatcher, granted.lease_epoch),)
    async with database.transaction() as writer:
        await writer.execute(
            update(attempt_dispatcher).values(evidence="é" * HEARTBEAT_VALUE_BYTES)
        )
        if database.dialect is Dialect.SQLITE:
            await writer.exec_driver_sql(
                "UPDATE attempt_dispatcher SET closed_at = x'00'"
            )

    async with database.read_transaction() as reader:
        projected = await heartbeat_dispatchers(
            reader, attempt_id, keys, ("id",), HEARTBEAT_LIMITS
        )
        with pytest.raises(GrantHistoryRejected):
            await heartbeat_dispatchers(
                reader,
                attempt_id,
                keys,
                tuple(HeartbeatGrant.model_fields),
                HEARTBEAT_LIMITS,
            )
        if database.dialect is Dialect.SQLITE:
            short = replace(HEARTBEAT_LIMITS, dispatcher_row=2 * HEARTBEAT_VALUE_BYTES)
            with pytest.raises(GrantHistoryRejected):
                await heartbeat_dispatchers(
                    reader, attempt_id, keys, ("id", "closed_at"), short
                )

    assert projected == ({"id": dispatcher},)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_submitted_dispatcher_batch_uses_indexed_lookup_independent_of_history(
    database: Database, evaluator: Evaluator
) -> None:
    case = await claim_case(database, evaluator)
    decision = await case.claim(database)
    assert decision.delivery is not None
    granted = decision.delivery.system
    records = [
        dict(
            id=f"{number:026d}",
            attempt_id=granted.attempt_id,
            execution_domain_id=granted.execution_domain_id,
            worker_id=case.principal.owner,
            incarnation_id=case.query.incarnation_id,
            lease_epoch=number,
            mode="recover",
            granted_at=case.clock.now(),
            closed_at=case.clock.now(),
            evidence=None,
            created_at=case.clock.now(),
            updated_at=case.clock.now(),
        )
        for number in range(2, 10_002)
    ]
    async with database.transaction() as writer:
        await writer.execute(insert(attempt_dispatcher), records)
        if database.dialect is Dialect.POSTGRESQL:
            await writer.execute(text("ANALYZE attempt_dispatcher"))
    keys = tuple((f"{number:026d}", number) for number in range(5000, 5128))

    async with database.read_transaction() as reader:
        with executed_queries(reader) as statements:
            found = await heartbeat_dispatchers(
                reader,
                granted.attempt_id,
                keys,
                tuple(HeartbeatGrant.model_fields),
                HEARTBEAT_LIMITS,
            )
        assert len(statements) == 1
        sql, parameters = statements[0]
        prefix = (
            "EXPLAIN QUERY PLAN "
            if database.dialect is Dialect.SQLITE
            else "EXPLAIN (FORMAT JSON) "
        )
        plan = (await reader.exec_driver_sql(prefix + sql, parameters)).all()
        encoded = json.dumps([list(row) for row in plan])

    assert len(found) == 128
    assert {(row["id"], row["lease_epoch"]) for row in found} == set(keys)
    if database.dialect is Dialect.SQLITE:
        assert "SEARCH attempt_dispatcher USING INDEX" in encoded
        assert "SCAN attempt_dispatcher" not in encoded
    else:
        assert '"Node Type": "Seq Scan"' not in encoded, encoded
        assert any(
            f'"Index Name": "{name}"' in encoded
            for name in (
                "pk_attempt_dispatcher",
                "uq_attempt_dispatcher_attempt_id_lease_epoch",
            )
        ), encoded

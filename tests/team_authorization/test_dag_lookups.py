from dataclasses import replace

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.engine import ExecutionContext
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.connection import Dialect
from kora.db.cost_reads import bounded_text, payload_projection, scalar_projection
from kora.db.tables import artifact_version, node_instance, usage_record
from kora.db.worker_usage import (
    MAX_SAVED_USAGE_ROWS,
    StoredUsage,
    prepare_attempt_usage,
    read_attempt_usage,
)
from kora.engine.agent_records import read_dag
from kora.models.runs import RUN_PREFIX
from tests.db.seed import Seeder
from tests.team_authorization.test_team_local_worker import (
    LiveTeam,
    api_capture,
    case,
    client,
    live,
    preparer,
    signer,
    storage_dir,
)
from tests.team_authorization.test_team_worker import BASE

__all__ = ["api_capture", "case", "client", "live", "preparer", "signer", "storage_dir"]

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.parametrize(("harness", "scenario"), [("codex", "report")]),
]


async def _single_pair_ids(connection: AsyncConnection, node_id: str) -> set[str]:
    saved = artifact_version.c
    statement = (
        select(
            saved.id,
            saved.run_id,
            saved.attempt_id,
            bounded_text(connection, saved.output_name, 64),
            bounded_text(connection, saved.type_name, 32),
            bounded_text(connection, saved.contract_digest, 64),
            bounded_text(connection, saved.digest, 64),
            bounded_text(connection, saved.payload_digest, 64),
            *scalar_projection(connection, saved.size, 32),
            bounded_text(connection, saved.status, 32),
            bounded_text(connection, saved.payload_state, 32),
            bounded_text(connection, saved.worker_id, 256),
            bounded_text(connection, saved.storage_ref, 2048),
            *payload_projection(connection, saved.validation_result, 2048),
            *payload_projection(connection, saved.digest_selection, 2048),
        )
        .where(saved.node_instance_id == node_id)
        .limit(4)
    )
    return set(await connection.scalars(statement))


async def test_dag_reuses_only_statements_within_one_read(live: LiveTeam) -> None:
    reference = await live.start()
    await live.finish(reference)
    service = live.workflow.service
    namespace_id = service.namespace_id
    run_id = reference.removeprefix(RUN_PREFIX)
    rules = replace(service.records.rules, local_team=True)
    pairs: list[object] = []
    usage: list[object] = []
    queries: list[tuple[str, tuple[object, ...]]] = []
    versions: dict[str, set[str]] = {}
    rows: dict[str, tuple[StoredUsage, ...]] = {}

    def capture(
        connection: object,
        cursor: object,
        statement: str,
        parameters: tuple[object, ...],
        context: ExecutionContext,
        many: bool,
    ) -> None:
        if "digest_selection_bytes" in statement:
            pairs.append(context.invoked_statement)
        elif "same_basis_usd_floor_bytes" in statement:
            usage.append(context.invoked_statement)
        else:
            return
        queries.append((statement, parameters))

    async with service.database.read_snapshot() as reader:
        node = node_instance.c
        nodes = await reader.execute(
            select(node.node_path, node.id, node.current_attempt_id)
            .where(node.run_id == run_id)
            .order_by(node.node_path)
        )
        event.listen(reader.sync_connection, "before_cursor_execute", capture)
        try:
            for path, node_id, attempt_id in nodes:
                versions[path] = await _single_pair_ids(reader, node_id)
                rows[path] = await read_attempt_usage(reader, namespace_id, attempt_id)

            first = await read_dag(reader, namespace_id, run_id, rules)
            second = await read_dag(reader, namespace_id, run_id, rules)
        finally:
            event.remove(reader.sync_connection, "before_cursor_execute", capture)

    assert first is not None
    assert second is not None
    assert first.records == second.records
    agent, report = first.records["analyze"], first.records["results"]
    assert [item.output_name for item in agent.artifacts] == ["summary", "session"]
    assert [item.output_name for item in report.artifacts] == ["report", "result"]
    assert agent.artifacts[0].attempt_id != report.artifacts[0].attempt_id
    assert len(agent.rows) == 1
    assert report.rows == ()
    assert len(queries) == 12
    assert queries[:4] == queries[4:8] == queries[8:]
    offset = (0,) if service.database.dialect is Dialect.SQLITE else ()
    for path, (_, parameters) in zip(
        ("analyze", "results"), queries[1:4:2], strict=True
    ):
        record = first.records[path]
        attempt_id = record.artifacts[0].attempt_id
        expected = (
            attempt_id,
            namespace_id,
            attempt_id,
            MAX_SAVED_USAGE_ROWS + 1,
            *offset,
        )
        assert parameters[-len(expected) :] == expected
        assert {item.version_id for item in record.artifacts} == versions[path]
        assert record.rows == rows[path]
    for statements in (pairs, usage):
        single_agent, single_report, a1, a2, b1, b2 = statements
        assert single_agent is not single_report
        assert a1 is a2
        assert b1 is b2
        assert a1 is not b1


async def test_dag_checks_visibility_and_rechecks_saved_evidence(
    live: LiveTeam,
) -> None:
    reference = await live.start()
    await live.finish(reference)
    result = await live.result(reference)
    service = live.workflow.service
    run_id = reference.removeprefix(RUN_PREFIX)
    async with service.database.transaction() as writer:
        seed = Seeder(writer)
        foreign = await seed.namespace("foreign")
        graph = await seed.graph(foreign, "feedback")
        version = await seed.graph_version(graph)
        other = await seed.run(foreign, graph, version, "succeeded")
        agent = (
            await writer.execute(
                select(node_instance.c.current_attempt_id).where(
                    node_instance.c.run_id == run_id,
                    node_instance.c.node_path == "analyze",
                )
            )
        ).scalar_one()
    request = {
        "baseline_version_id": result.graph_version_id,
        "candidate_version_id": "gv_" + version,
        "cases": [
            {
                "id": "report",
                "baseline_run_id": reference,
                "candidate_run_id": RUN_PREFIX + other,
                "expected": dict(result.output),
            }
        ],
    }
    path = f"/api/v1/namespaces/default/runs/{reference}/result"
    receipt = update(artifact_version).where(
        artifact_version.c.run_id == run_id, artifact_version.c.output_name == "result"
    )

    async with service.database.read_snapshot() as reader:
        lookup = prepare_attempt_usage(reader)
        visible = await lookup(service.namespace_id, agent)
        hidden = await lookup(foreign, agent)
    denied = await live.browser.post(
        BASE + "/evals/compare", json=request, headers=live.operator
    )
    crossed = await live.browser.post(
        BASE + "/evals/compare", json=request, headers=live.viewer
    )
    async with service.database.transaction() as writer:
        await writer.execute(receipt.values(payload_state="missing"))
    missing = await live.browser.get(path, headers=live.viewer)
    async with service.database.transaction() as writer:
        await writer.execute(receipt.values(payload_state="present"))
        await writer.execute(
            update(usage_record)
            .where(usage_record.c.attempt_id == agent)
            .values(source=["invalid"])
        )
    malformed = await live.browser.get(path, headers=live.viewer)

    assert len(visible) == 1
    assert hidden == ()
    assert denied.status_code == 403
    assert crossed.status_code == missing.status_code == 404
    assert malformed.status_code == 503

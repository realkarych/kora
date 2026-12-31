from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update

from kora.api.application import create_application
from kora.api.artifact_routes import ArtifactDetailRoute, RunArtifactsRoute
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_cost_route import RunCostRoute
from kora.api.run_event_route import RunEventRoute
from kora.api.run_result_route import RunResultRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database, DatabaseSettings
from kora.db.evaluations_v1 import EVALUATIONS_REVISION
from kora.db.migrations import upgrade_database
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.tables import artifact_version, run
from kora.ir.cost import timestamp_wire
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.storage.content_files import content_path
from kora.protocols.common import ProtocolContext
from kora.protocols.storage_models import ContentRef
from kora.standalone.agent_artifacts import AgentArtifacts
from kora.standalone.agent_records import AgentRecords
from tests.api.deployment_cases import preparer
from tests.api.personal_dag_support import running_scenario
from tests.api.support import RequestIds, api_capture, client_for, storage_dir
from tests.api.test_agent_records import Case, case
from tests.db.test_ordinary_sqlite_upgrade import prepare_revision
from tests.team_authorization.test_experiment_migration import HISTORY, snapshot

__all__ = ["api_capture", "case", "preparer", "storage_dir"]

BASE = "/api/v1/namespaces/default"


def application(records: AgentRecords, capture: Capture) -> ApiExchange:
    database, clock = records.database, records.clock
    return create_application(
        StaticTokenAuthenticator({}, database),
        capture.diagnostics,
        clock,
        RequestIds(),
        run_result=RunResultRoute(database, records.read),
        run_artifacts=RunArtifactsRoute(database, clock),
        artifact_detail=ArtifactDetailRoute(database, clock),
        run_cost=RunCostRoute(database, clock),
        run_events=RunEventRoute(database, clock),
    )


@pytest.mark.asyncio
async def test_explicitly_missing_result_differs_from_storage_loss(
    case: Case, database: Database, api_capture: Capture, storage_dir: Path
) -> None:
    await case.finish()
    reference = ContentRef.model_validate_json(case.artifacts[0].storage_ref)
    path = (storage_dir / "store").joinpath(*content_path(reference.address))
    headers = {"Authorization": str(case.setup.user.request.authorization)}
    url = f"{BASE}/runs/run_{case.claim.run_id}/result"
    async with client_for(application(case.records, api_capture)) as client:
        intact = await client.get(url, headers=headers)
        held = path.rename(path.with_suffix(".held"))
        path.write_bytes(b"x" * reference.total_size)

        damaged = await client.get(url, headers=headers)
        path.rename(path.with_suffix(".damaged"))
        absent = await client.get(url, headers=headers)
        async with database.transaction() as writer:
            await writer.execute(
                update(artifact_version)
                .where(
                    artifact_version.c.run_id == case.claim.run_id,
                    artifact_version.c.output_name == "summary",
                )
                .values(payload_state="missing", inline=None)
            )
        missing = await client.get(url, headers=headers)
        held.rename(path)
        marked = await client.get(url, headers=headers)

    assert intact.status_code == 200
    assert damaged.status_code == absent.status_code == 503
    assert damaged.json()["error"]["code"] == absent.json()["error"]["code"] == "API011"
    assert missing.status_code == marked.status_code == 404
    assert missing.json()["error"]["code"] == marked.json()["error"]["code"] == "API001"
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_invalid_periods_block_reads_only_on_versioned_results(
    case: Case, database: Database, api_capture: Capture
) -> None:
    await case.finish()
    case.setup.clock.moment += timedelta(days=31)
    headers = {"Authorization": str(case.setup.user.request.authorization)}
    url = f"{BASE}/runs/run_{case.claim.run_id}"
    async with database.transaction() as writer:
        await writer.execute(
            update(run).values(
                retention={
                    "transcripts": "9" * 5000 + "d",
                    "artifact_payloads": "forever",
                }
            )
        )

    async with client_for(application(case.records, api_capture)) as client:
        long_lived = await client.get(url + "/result", headers=headers)
        async with database.transaction() as writer:
            await writer.execute(
                update(run).values(
                    retention={"transcripts": "01d", "artifact_payloads": "0d"}
                )
            )
        invalid = await client.get(url + "/result", headers=headers)
        invalid_page = await client.get(url + "/artifacts", headers=headers)
        async with database.transaction() as writer:
            await writer.execute(update(run).values(retention_version=None))
        legacy = await client.get(url + "/result", headers=headers)
        page = await client.get(url + "/artifacts", headers=headers)

    assert long_lived.status_code == legacy.status_code == page.status_code == 200
    assert legacy.json() == long_lived.json()
    assert [row["payload_state"] for row in page.json()["items"]] == ["present"] * 2
    assert invalid.status_code == invalid_page.status_code == 503
    assert (
        invalid.json()["error"]["code"]
        == invalid_page.json()["error"]["code"]
        == "API011"
    )


@pytest.mark.asyncio
async def test_command_only_result_does_not_require_a_transcript(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    body = """
    seed = node.transform(
        "seed", inputs=[Input("p", PARAMS)],
        op=Project([Copy("ids", "p.ids")]), output_schema=Ids,
    )
    """
    async with running_scenario(storage_dir, api_capture, preparer) as scenario:
        original = await scenario.execute(body, {"ids": ["a"]}, {})
        async with scenario.database.transaction() as writer:
            await writer.execute(
                update(run)
                .where(run.c.id == scenario.run_id[4:])
                .values(retention={"transcripts": "0d", "artifact_payloads": "forever"})
            )

        result = await scenario.client.get_run_result("default", scenario.run_id)

        assert result.response.output == original == {"ids": ["a"]}
        assert result.response.usage == ()


@pytest.mark.asyncio
async def test_migrated_saved_result_expires_after_restart_without_rewriting_evidence(
    case: Case,
    database: Database,
    empty_database_settings: DatabaseSettings,
    api_capture: Capture,
    storage_dir: Path,
) -> None:
    await case.finish()
    objects = [
        (storage_dir / "store").joinpath(
            *content_path(ContentRef.model_validate_json(item.storage_ref).address)
        )
        for item in case.artifacts
    ]
    content = [path.read_bytes() for path in objects]
    settings = empty_database_settings
    await prepare_revision(settings, EVALUATIONS_REVISION)
    async with database.read_snapshot() as reader:
        history = await snapshot(reader)
        finished = await reader.scalar(select(run.c.finished_at))
        summary = await reader.scalar(
            select(artifact_version.c.id).where(
                artifact_version.c.output_name == "summary"
            )
        )
    assert finished is not None
    assert summary is not None
    previous = Database(settings)
    try:
        async with previous.transaction() as writer:
            for table in HISTORY:
                if rows := history[table.name]:
                    await writer.execute(insert(table), rows)
    finally:
        await previous.close()
    upgrade = await upgrade_database(settings)
    clock = case.setup.clock
    cutoff = finished + timedelta(days=30)
    headers = {"Authorization": str(case.setup.user.request.authorization)}
    url = f"{BASE}/runs/run_{case.claim.run_id}"
    artifact = f"{BASE}/artifacts/art_{summary}"

    clock.moment = cutoff - timedelta(microseconds=1)
    before = Database(settings)
    try:
        app = application(replace(case.records, database=before), api_capture)
        async with client_for(app) as client:
            original = await client.get(url + "/result", headers=headers)
            preview = await client.get(artifact, headers=headers)
            cost = await client.get(url + "/cost", headers=headers)
    finally:
        await before.close()
    clock.moment = cutoff + timedelta(days=2)
    after = Database(settings)
    try:
        app = application(replace(case.records, database=after), api_capture)
        async with client_for(app) as client:
            expired = await client.get(url + "/result", headers=headers)
            detail = await client.get(artifact, headers=headers)
            page = await client.get(url + "/artifacts", headers=headers)
            retained = await client.get(url + "/cost", headers=headers)
            events = await client.get(url + "/events", headers=headers)
        async with after.read_snapshot() as reader:
            current = await snapshot(reader)
    finally:
        await after.close()

    assert (upgrade.from_revision, upgrade.to_revision, upgrade.steps) == (
        EVALUATIONS_REVISION,
        PERSONAL_PUBLICATION_REVISION,
        7,
    )
    assert original.status_code == preview.status_code == 200
    assert original.json()["output"] == preview.json()["preview"] == case.result.summary
    assert expired.status_code == 404
    assert detail.status_code == page.status_code == events.status_code == 200
    assert detail.json() == preview.json() | {
        "payload_state": "expired",
        "preview_source": None,
        "preview": None,
    }
    assert [row["payload_state"] for row in page.json()["items"]] == ["expired"] * 2
    assert cost.status_code == retained.status_code == 200
    assert retained.json()["cost"] == cost.json()["cost"] | {
        "as_of": timestamp_wire(clock.now())
    }
    assert retained.json()["token_totals"] == cost.json()["token_totals"]
    assert current == history
    assert [path.read_bytes() for path in objects] == content


@pytest.mark.asyncio
async def test_transcript_expires_during_verification_and_summary_stays_available(
    case: Case, database: Database, api_capture: Capture, storage_dir: Path
) -> None:
    await case.finish()
    clock = case.setup.clock
    async with database.transaction() as writer:
        await writer.execute(
            update(run).values(
                retention={"transcripts": "1d", "artifact_payloads": "forever"}
            )
        )
        finished = await writer.scalar(select(run.c.finished_at))
        summary = await writer.scalar(
            select(artifact_version.c.id).where(
                artifact_version.c.output_name == "summary"
            )
        )
    assert finished is not None
    assert summary is not None
    cutoff = finished + timedelta(days=1)
    clock.moment = cutoff - timedelta(microseconds=1)
    reads: list[str] = []

    class Storage(AgentArtifacts):
        async def _content(
            self,
            ctx: ProtocolContext,
            content: ContentRef,
            size: int,
            payload_digest: str,
        ) -> bytes:
            data = await super()._content(ctx, content, size, payload_digest)
            reads.append(payload_digest)
            if payload_digest == case.artifacts[0].payload_digest:
                clock.moment = cutoff
            return data

    records = replace(case.records, storage=Storage(storage_dir / "store"))
    headers = {"Authorization": str(case.setup.user.request.authorization)}
    url = f"{BASE}/runs/run_{case.claim.run_id}"
    async with client_for(application(records, api_capture)) as client:
        crossing = await client.get(url + "/result", headers=headers)
        late = await client.get(url + "/result", headers=headers)
        page = await client.get(url + "/artifacts", headers=headers)
        detail = await client.get(f"{BASE}/artifacts/art_{summary}", headers=headers)

    assert reads.count(case.artifacts[0].payload_digest) == 1
    assert reads.count(case.artifacts[1].payload_digest) == 1
    assert crossing.status_code == late.status_code == 404
    assert {
        row["output_name"]: row["payload_state"] for row in page.json()["items"]
    } == {
        "session": "expired",
        "summary": "present",
    }
    assert detail.json()["preview"] == case.result.summary
    assert database.units_in_flight() == 0

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.bootstrap import DEFAULT_POLICY, initialize
from kora.db.connection import Database
from kora.db.tables import fan_out_item, graph_state_entry, namespace
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.artifacts import ArtifactSummary
from kora.models.attempt_trace import AttemptTraceRawOutputResponse
from kora.standalone._startup import prepare_directory
from kora.standalone.personal_worker import PersonalWorker
from tests.api.personal_dag_support import api_capture, preparer, storage_dir
from tests.api.run_read_support import VIEWER_CREDENTIAL, token
from tests.api.support import lifespan
from tests.api.target_slots import TargetReplies
from tests.api.test_infra_graphs_e2e import start_run
from tests.api.test_personal_extensions import LocalService, worker
from tests.api.test_personal_publication import submission
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer", "storage_dir"]

SOURCE = """from pydantic import BaseModel
from kora.graph import (
    Export, Harness, Input, PARAMS, Runtime, graph, node, select, subgraph,
)


class Result(BaseModel):
    checked: str


@subgraph
def inspect() -> Export:
    check = node.agent(
        "check", harness=Harness.CODEX, prompt="Check the target.",
        inputs=[Input("target", select(PARAMS, "data"))], output_schema=Result,
    )
    return Export("result", check.summary)


@graph(namespace="default", runtime=Runtime.LOCAL)
def batch() -> None:
    fresh = node.state_filter(
        "fresh", items=select(PARAMS, "items"), state_key="seen",
    )
    collected = node.fan_out(
        "collected", items=select(fresh.output, "items"), body=inspect,
        max_items=2, state_key="seen", commit_on="run_success",
    )
"""


@pytest.fixture
def clock() -> AuthorityClock:
    return AuthorityClock()


@pytest_asyncio.fixture
async def clients(
    database: Database,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    clock: AuthorityClock,
) -> AsyncIterator[tuple[KoraClient, KoraClient]]:
    issued = await initialize(database, clock.now)
    assert issued.cli_credential
    retention = {"transcripts": "1d", "artifact_payloads": "30d"}
    async with database.transaction() as writer:
        namespace_id = (
            await writer.execute(
                update(namespace)
                .where(namespace.c.name == "default")
                .values(policy={**DEFAULT_POLICY, "retention": retention})
                .returning(namespace.c.id)
            )
        ).scalar_one()
    await token(database, namespace_id, transcripts=False)
    prepare_directory(storage_dir)
    replies = TargetReplies(storage_dir, slots=1)

    class RecordedWorker(PersonalWorker):
        turn = staticmethod(replies.turn)

    class Service(LocalService):
        worker_type = RecordedWorker

    service = Service(database, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
    origin = "http://127.0.0.1"
    async with (
        lifespan(app),
        worker(service),
        KoraClient(origin, issued.cli_credential, asgi_app=app) as client,
        KoraClient(origin, VIEWER_CREDENTIAL, asgi_app=app) as viewer,
    ):
        yield client, viewer


async def _outputs(client: KoraClient, run_id: str) -> dict[str, ArtifactSummary]:
    artifacts = (await client.list_run_artifacts("default", run_id)).response.items
    return {
        artifact.node_path: artifact
        for artifact in artifacts
        if artifact.node_path and artifact.type_name == "StructuredOutput"
    }


async def _assert_mark(
    database: Database,
    key: str,
    item: JsonObject,
    summary: ArtifactSummary,
    committed: datetime,
) -> None:
    state = graph_state_entry.c
    slot = fan_out_item.c
    async with database.read_snapshot() as reader:
        mark = (
            await reader.execute(
                select(graph_state_entry).where(
                    state.state_key == key, state.entry_key == item["id"]
                )
            )
        ).one()
        mapped = (
            await reader.execute(
                select(fan_out_item).where(
                    slot.state_key == key, slot.entry_key == item["id"]
                )
            )
        ).one()
    digest = sha256(canonical_bytes({"item": item})).hexdigest()
    assert mark.last_run_id == mapped.run_id == summary.run_id[4:]
    assert mark.created_at == mark.updated_at == committed
    assert mapped.status == "succeeded"
    assert mapped.item_digest == digest
    assert mapped.result_artifact_version_id == summary.id[4:]
    assert mark.value_json == {"digest": digest, "artifact_version_id": summary.id[4:]}


@pytest.mark.asyncio
async def test_redeploy_filters_changed_data_by_item_id_and_state_key(
    clients: tuple[KoraClient, KoraClient],
    database: Database,
    storage_dir: Path,
    clock: AuthorityClock,
) -> None:
    client, _ = clients
    path = storage_dir / "graph.py"
    revised = SOURCE.replace("Check the target.", "Review the target again.")
    separate = revised.replace('state_key="seen"', 'state_key="reviewed"')
    original: JsonObject = {"id": "a", "data": "original"}
    changed: JsonObject = {"id": "a", "data": "changed"}
    v1 = (await client.deploy("default", submission(path, SOURCE, "batch"))).response
    first = await start_run(client, "batch", "first", {"items": [original]})
    initial = (await client.get_run_result("default", first)).response
    old = (await _outputs(client, first))["collected__item0"]
    saved = await client.get_graph_state("default", "batch")
    committed = clock.now()

    clock.moment += timedelta(seconds=1)
    v2 = (await client.deploy("default", submission(path, revised, "batch"))).response
    skipped = await start_run(client, "batch", "same", {"items": [changed]})
    empty = (await client.get_run_result("default", skipped)).response
    unchanged = await client.get_graph_state("default", "batch")
    clock.moment += timedelta(seconds=1)
    v3 = (await client.deploy("default", submission(path, separate, "batch"))).response
    processed = await start_run(client, "batch", "distinct", {"items": [changed]})
    updated = (await client.get_run_result("default", processed)).response
    new = (await _outputs(client, processed))["collected__item0"]
    reread = (await client.get_run_result("default", first)).response

    assert len({v1.graph_version_id, v2.graph_version_id, v3.graph_version_id}) == 3
    assert initial.graph_version_id == v1.graph_version_id
    assert empty.graph_version_id == v2.graph_version_id
    assert updated.graph_version_id == v3.graph_version_id
    assert initial.output == {"items": [{"checked": "original"}]}
    assert empty.output == {"items": []}
    assert unchanged == saved
    assert updated.output == {"items": [{"checked": "changed"}]}
    assert reread == initial
    assert old.id != new.id
    await _assert_mark(database, "seen", original, old, committed)
    await _assert_mark(database, "reviewed", changed, new, clock.now())


@pytest.mark.asyncio
async def test_run_success_keeps_seen_item_and_lineage_after_transcripts_expire(
    clients: tuple[KoraClient, KoraClient],
    database: Database,
    storage_dir: Path,
    clock: AuthorityClock,
) -> None:
    client, viewer = clients
    item: JsonObject = {"id": "a", "data": "original"}
    fresh: JsonObject = {"id": "b", "data": "fresh"}
    await client.deploy(
        "default", submission(storage_dir / "graph.py", SOURCE, "batch")
    )
    first = await start_run(client, "batch", "first", {"items": [item]})
    committed = clock.now()
    result = (await client.get_run_result("default", first)).response
    outputs = await _outputs(client, first)
    summary = outputs["collected__item0"]
    collector = outputs["collected"]
    attempt = summary.attempt_id
    assert attempt is not None
    live = await client.attempt_trace("default", first, attempt, view="raw_output")

    clock.moment += timedelta(days=1)
    with pytest.raises(ApiError) as expired:
        await client.get_run_result("default", first)
    with pytest.raises(ApiError) as trace:
        await client.attempt_trace("default", first, attempt, view="raw_output")
    with pytest.raises(ApiError) as denied:
        await viewer.get_run_result("default", first)
    with pytest.raises(ApiError) as forbidden:
        await viewer.attempt_trace("default", first, attempt, view="raw_output")
    second = await start_run(client, "batch", "after-expiry", {"items": [item, fresh]})
    processed = (await client.get_run_result("default", second)).response
    current = (await _outputs(client, second))["collected__item0"]
    retained = await client.get_graph_state("default", "batch")
    artifacts = (await viewer.list_run_artifacts("default", first)).response.items
    lineage = await viewer.get_artifact_lineage(
        "default", collector.id, direction="upstream"
    )
    detail = (await client.get_artifact("default", summary.id)).response
    redacted = (await viewer.get_artifact("default", summary.id)).response

    assert result.output == {"items": [{"checked": "original"}]}
    assert isinstance(live.response, AttemptTraceRawOutputResponse)
    assert "original" in live.response.content_chunk
    for refusal in (expired.value, trace.value):
        assert (refusal.status, refusal.code) == (404, "API001")
    error = trace.value.body["error"]
    assert isinstance(error, dict)
    assert error["details"] == {"reason": "trace_expired"}
    for refusal in (denied.value, forbidden.value):
        assert (refusal.status, refusal.code) == (403, "API005")
    assert [
        (artifact.attempt_id, artifact.payload_state)
        for artifact in artifacts
        if artifact.type_name == "AgentSession"
    ] == [(attempt, "expired")]
    assert detail.payload_state == "present"
    assert detail.preview == {"checked": "original"}
    assert redacted.preview_redacted
    assert redacted.preview is None
    assert {edge.input_name: edge.artifact for edge in lineage.response.items} == {
        "batch": outputs["collected__batch"],
        "item0": summary,
    }
    assert processed.output == {"items": [{"checked": "fresh"}]}
    assert current.id != summary.id
    assert retained.document["entries"] == [
        {
            "state_key": "seen",
            "entry_key": data["id"],
            "last_run_id": run_id,
            "updated_at": timestamp.isoformat(),
        }
        for data, run_id, timestamp in (
            (fresh, second, clock.now()),
            (item, first, committed),
        )
    ]
    await _assert_mark(database, "seen", item, summary, committed)
    await _assert_mark(database, "seen", fresh, current, clock.now())

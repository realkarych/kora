import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_version, run
from kora.ir.graph_json import ObjectReader
from kora.models.eval_compare import EvalCase, EvalCompareRequest
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.storage.content_files import content_path
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from tests.api.deployment_cases import preparer
from tests.api.personal_mcp import running_worker
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.test_compile_command import compile_json

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_saved_feedback_wrong_label_and_corrupt_artifact_cannot_pass(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    database = Database(settings, observe_sqlite_serving=True)
    expected = OpaqueObject(
        {"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "billing"}
    )
    wrong = {**expected, "M1": "billing"}
    params = OpaqueObject(
        {"M1": "Late parcel", "M2": "Refund", "M3": "Lost box", "M4": "Fee"}
    )
    turns: list[str] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [json.dumps(expected), json.dumps(wrong)],
        turns,
        delivered,
    )
    app = service.application(preparer)
    source = Path("examples/feedback/graph.py").resolve()
    candidate = storage_dir / "graph.py"
    candidate.write_text(source.read_text().replace("Classify each", "Label each"))
    runs: list[AcceptedRun] = []
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            async with running_worker(service):
                for graph in (source, candidate):
                    compiled = await compile_json(graph)
                    assert compiled.code == 0
                    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True)
                    published = await client.deploy(
                        "default",
                        DeployRequest(
                            graph="feedback", ir=OpaqueObject(ir.object()), resources=()
                        ),
                    )
                    version = published.response.graph_version_id
                    started = await client.trigger(
                        "default",
                        "feedback",
                        TriggerRequest(params=params, graph_version=version),
                    )
                    assert isinstance(started.response, AcceptedRun)
                    runs.append(started.response)
                    claim = await asyncio.wait_for(delivered.get(), 40)
                    assert "run_" + claim.run_id == started.response.run_id
            before, after = runs
            comparison = EvalCompareRequest(
                baseline_version_id=before.graph_version_id,
                candidate_version_id=after.graph_version_id,
                cases=(
                    EvalCase(
                        id="late-parcel",
                        baseline_run_id=before.run_id,
                        candidate_run_id=after.run_id,
                        expected=expected,
                    ),
                ),
            )

            report = await client.compare_evals("default", "feedback", comparison)
            async with database.read_transaction() as reader:
                stored = await reader.scalar(
                    select(artifact_version.c.storage_ref).where(
                        artifact_version.c.attempt_id == claim.attempt_id,
                        artifact_version.c.output_name == "summary",
                    )
                )
            assert isinstance(stored, str)
            ref = ContentRef.model_validate_json(stored)
            path = (service.root / "artifacts").joinpath(*content_path(ref.address))
            path.write_bytes(json.dumps(expected).encode())
            damaged = await client.compare_evals("default", "feedback", comparison)
            async with database.read_transaction() as reader:
                retained = (await reader.scalars(select(run.c.id))).all()
    finally:
        await database.close_sqlite_serving()

    assert report.response.counts.regressed == 1
    assert report.response.cases[0].candidate == "fail"
    assert damaged.response.counts.incomplete == 1
    assert damaged.response.cases[0].baseline == "pass"
    assert damaged.response.cases[0].candidate == "unavailable"
    assert set(retained) == {before.run_id[4:], after.run_id[4:]}
    assert len(turns) == 2
    assert "Late parcel" not in str(api_capture.finish())

from dataclasses import replace
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.graph_json import ObjectReader
from kora.models.graphs import DeployResponse
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.scheduler_claim_support import (
    promote_and_admit_agent,
    scheduler_claim_setup,
)
from tests.api.support import api_capture, client_for
from tests.cli.test_compile_command import compile_json
from tests.db.closing import ConnectionLedger

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
async def test_worker_claims_bind_parameters_to_each_run_of_one_version(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    ledger = ConnectionLedger(database)
    setup = await scheduler_claim_setup(
        database, preparer, api_capture, harness="codex", namespace="default"
    )
    setup = replace(
        setup,
        processor=replace(
            setup.processor, initial_root_only=True, global_limit=2, runtime_limit=2
        ),
    )
    headers = {"Authorization": str(setup.user.request.authorization)}
    base = "/api/v1/namespaces/default/graphs/feedback"
    messages: dict[str, dict[str, str]] = {}
    claims: list[WorkerClaim] = []

    compiled = await compile_json(Path("examples/feedback/graph.py").resolve())
    assert compiled.code == 0
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    async with client_for(setup.app) as operator:
        publication = await operator.post(
            f"{base}/versions",
            json={"graph": "feedback", "ir": ir, "resources": []},
            headers=headers,
        )
        assert publication.status_code == 201
        deployed = DeployResponse.model_validate(publication.json())
        for index, text in enumerate(("Late delivery", "Duplicate invoice")):
            key = f"parameter-run-{index}"
            params = {
                "M1": text,
                "M2": "Billed twice",
                "M3": "Lost parcel",
                "M4": "No refund",
            }
            start = await operator.post(
                f"{base}/runs",
                json={"params": params},
                headers=headers | {"Idempotency-Key": key},
            )
            assert start.status_code == 201
            accepted = AcceptedRun.model_validate(start.json())
            promotion = await promote_and_admit_agent(
                setup, accepted, deployed, key=key, node_path="triage"
            )
            messages[promotion.run_id] = params
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as worker:
        registered = await worker.register_worker(
            setup.registration.model_copy(update={"capacity": 2})
        )
        for index in range(2):
            request = setup.request.model_copy(update={"claim_id": f"claim-{index}"})
            response = await worker.claim_worker(registered.worker_id, request)
            assert response.claim is not None
            claims.append(response.claim)
            assert await worker.claim_worker(registered.worker_id, request) == response

    assert {claim.run_id for claim in claims} == messages.keys()
    assert len({claim.attempt_id for claim in claims}) == len(messages) == 2
    for claim in claims:
        assert (
            claim.execution_context.graph_version_id
            == deployed.graph_version_id.removeprefix("gv_")
        )
        assert claim.node_path == "triage"
        assert claim.resolved_config["harness"] == "codex"
        assert claim.params == messages[claim.run_id]
        binding = {"source": "run_parameter", "run_id": claim.run_id}
        assert claim.input_bindings == {
            "data": binding | {"path": []},
        }
    assert ledger.outstanding == database.units_in_flight() == 0

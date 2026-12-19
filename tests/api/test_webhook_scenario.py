import asyncio
import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.graph_json import ObjectReader
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.worker_claims import WorkerClaim
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.console import InstalledConsole
from tests.api.deployment_cases import preparer
from tests.api.resume_comparison import ANSWERS, match_answer
from tests.api.run_read_support import authorization
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_compare_matches import PARAMS, deploy_request
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_report_scenario import recorded_service
from tests.api.test_webhooks import HOOK, MANAGE, install, signed
from tests.cli.test_compile_command import compile_json
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "preparer", "storage_dir"]


@pytest.mark.asyncio
async def test_personal_delivery_finishes_once_and_reopens_saved_result(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    compiled = await compile_json(Path("examples/feedback/graph.py").resolve())
    ir = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    deploy = DeployRequest(graph="feedback", ir=OpaqueObject(ir), resources=())
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    directory = storage_dir / "hooks"
    directory.mkdir(mode=0o700)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    output = {"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "billing"}
    payload = b'{"M1":"late","M2":"price","M3":"missing","M4":"refund"}'
    hook = HOOK.replace("report", "feedback")
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        [json.dumps(output)],
        turns,
        delivered,
    )
    app = service.application(preparer, console, webhook_secrets=directory)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as http,
        ):
            await service.recover()
            version = (
                await operator.deploy("default", deploy)
            ).response.graph_version_id
            configured = await http.put(
                MANAGE.replace("report", "feedback"),
                headers=authorization(issued.cli_credential),
            )
            assert configured.status_code == 200, configured.text
            path = install(directory, configured.json()["items"][0]["binding_id"])

            accepted = await http.post(
                hook, content=payload, headers=signed(clock, payload)
            )
            assert accepted.status_code == 201, accepted.text
            run_id = accepted.json()["run_id"]
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    claim = await asyncio.wait_for(delivered.get(), 40)
                finally:
                    service.stop()
            saved = await operator.get_run_result("default", run_id)
    finally:
        await database.close_sqlite_serving()

    clock.moment += timedelta(days=2)
    reopened = Database(settings, observe_sqlite_serving=True)
    restarted = recorded_service(
        storage_dir, reopened, clock, api_capture, [], turns, delivered
    )
    app = restarted.application(preparer, console, webhook_secrets=directory)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as http,
        ):
            await restarted.recover()
            repeated = await http.post(
                hook, content=payload, headers=signed(clock, payload)
            )
            protected = await http.get(
                f"/api/v1/namespaces/default/runs/{run_id}/result",
                headers=signed(clock, payload),
            )
            after = await operator.get_run_result("default", run_id)
            rows = await start_rows(reopened)
    finally:
        await reopened.close_sqlite_serving()

    assert claim.run_id == run_id[4:]
    assert repeated.status_code == 200
    assert repeated.json() == accepted.json()
    assert protected.status_code == 401
    assert saved.document == after.document
    assert saved.response.graph_version_id == version
    assert saved.response.output == output
    assert len(saved.response.usage) == 1
    assert len(turns) == len(rows["run"]) == len(rows["receipt"]) == 1
    assert path.read_text().strip() not in turns[0] + str(rows)


@pytest.mark.asyncio
async def test_signed_webhook_triggers_two_branch_join_and_replays_receipt(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = AuthorityClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await deploy_request()
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    directory = storage_dir / "hooks"
    directory.mkdir(mode=0o700)
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    payload = json.dumps(dict(PARAMS), separators=(",", ":")).encode()
    hook = HOOK.replace("report", deploy.graph)
    manage = MANAGE.replace("report", deploy.graph)
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        match_answer,
        turns,
        delivered,
        slots=2,
    )
    app = service.application(preparer, console, webhook_secrets=directory)

    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as http,
        ):
            await service.recover()
            version = (
                await operator.deploy("default", deploy)
            ).response.graph_version_id
            configured = await http.put(
                manage, headers=authorization(issued.cli_credential)
            )
            assert configured.status_code == 200, configured.text
            install(directory, configured.json()["items"][0]["binding_id"])
            accepted = await http.post(
                hook, content=payload, headers=signed(clock, payload)
            )
            assert accepted.status_code == 201, accepted.text
            run_id = accepted.json()["run_id"]
            async with asyncio.timeout(60), asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    claims = [await delivered.get() for _ in range(3)]
                finally:
                    service.stop()
            clock.moment += timedelta(minutes=10)
            replayed = await http.post(
                hook, content=payload, headers=signed(clock, payload)
            )
            saved = (await operator.get_run_result("default", run_id)).response
            rows = await start_rows(database)
    finally:
        await database.close_sqlite_serving()

    assert replayed.status_code == 200
    assert replayed.json() == accepted.json()
    assert all(claim.run_id == run_id[4:] for claim in claims)
    assert {claim.node_path for claim in claims[:2]} == ANSWERS.keys()
    assert claims[2].node_path == saved.node_path == "compare"
    assert saved.graph_version_id == version
    assert saved.output == {
        "both": ["B", "A"],
        "left_only": ["D"],
        "right_only": ["C"],
    }
    assert len(turns) == 2
    assert len(rows["run"]) == len(rows["receipt"]) == 1
    assert delivered.empty()

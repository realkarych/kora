import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import (
    artifact_version,
    attempt,
    attempt_dispatcher,
    event,
    node_instance,
)
from kora.engine.attempt_inputs import prepare_attempt_inputs, read_attempt_inputs
from kora.engine.heartbeat_evidence import HeartbeatRecovery
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject
from kora.models.graphs import DeployRequest, OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.models.worker_claims import WorkerClaim
from kora.plugins.storage.content_files import content_path
from kora.protocols.evidence import EvidenceScope
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import SystemClock
from kora.protocols.worker_claim_system import ClaimRequestDescriptor
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_service import PersonalService
from tests.api.deployment_cases import preparer
from tests.api.resume_comparison import ANSWERS, match_answer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.test_compile_command import compile_json
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.support.observability import run_python

__all__ = ["api_capture", "preparer", "storage_dir"]

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/compare-matches/graph.py"
PARAMS = OpaqueObject(
    {
        "request": "delayed",
        "items": [{"id": key} for key in ("B", "D", "A", "C")],
    }
)


async def deploy_request(
    example: Path = EXAMPLE, *, right_first: bool = False
) -> DeployRequest:
    compiled = await compile_json(example)
    assert compiled.code == 0
    raw = ObjectReader(compiled.stdout.decode(), allow_whitespace=True).object()
    if right_first:
        inputs = child(raw, "graph", "nodes", "compare", "inputs")
        inputs["left"] = inputs.pop("left")
    return DeployRequest(
        graph=example.parent.name.replace("-", "_"), ir=OpaqueObject(raw), resources=()
    )


async def no_result(client: KoraClient, run_id: str, status: int = 409) -> None:
    with pytest.raises(ApiError) as missing:
        await client.get_run_result("default", run_id)
    assert missing.value.status == status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"), [("cause", "symptom"), ("symptom", "cause")]
)
async def test_two_live_agents_feed_one_verified_report(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    first: str,
    second: str,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await deploy_request(right_first=first == "symptom")
    barriers = {key: storage_dir / key for key in ANSWERS}
    for folder in barriers.values():
        folder.mkdir()
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []

    def reply(prompt: str) -> tuple[str, tuple[str, int]]:
        name = next(key for key in ANSWERS if f"same {key}." in prompt)
        return ANSWERS[name], (str(barriers[name]), 2)

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir, database, clock, api_capture, reply, turns, delivered, slots=2
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            version = (await client.deploy("default", deploy)).response.graph_version_id
            request = TriggerRequest(params=PARAMS, graph_version=version)
            accepted = (
                await client.trigger("default", deploy.graph, request, "compare")
            ).response
            assert isinstance(accepted, AcceptedRun)
            run_id = accepted.run_id

            async with asyncio.timeout(60), asyncio.TaskGroup() as group:
                group.create_task(service.run())
                try:
                    while not all(any(path.iterdir()) for path in barriers.values()):
                        await asyncio.sleep(0.01)
                    pids = {
                        int(marker.name)
                        for path in barriers.values()
                        for marker in path.iterdir()
                    }
                    assert len(pids) == 2
                    assert delivered.empty()
                    await no_result(client, run_id)
                    (barriers[first] / "release").touch()
                    finished = await delivered.get()
                    assert finished.node_path == first
                    await no_result(client, run_id)
                    async with database.read_transaction() as reader:
                        attempts = await reader.scalar(
                            select(node_instance.c.attempt_count).where(
                                node_instance.c.run_id == run_id[4:],
                                node_instance.c.node_path == "compare",
                            )
                        )
                    assert attempts == 0
                    (barriers[second] / "release").touch()
                    other = await delivered.get()
                    command = await delivered.get()
                finally:
                    service.stop()
            topology = await client.get_graph_topology(
                "default", deploy.graph, graph_version=version
            )
            result = (await client.get_run_result("default", run_id)).response
            cost = (await client.get_run_cost("default", run_id)).response
    finally:
        await database.close_sqlite_serving()

    ports = {"cause": "left", "symptom": "right"}
    assert [(e.source, e.target, e.input) for e in topology.response.root.edges] == [
        (name, "compare", ports[name]) for name in (first, second)
    ]
    assert delivered.empty()
    assert len(turns) == 2
    assert (other.node_path, command.node_path) == (second, "compare")
    claims = {claim.node_path: claim for claim in (finished, other, command)}
    assert all(
        claim.run_id == run_id[4:] and claim.params == PARAMS
        for claim in claims.values()
    )
    assert result.node_path == command.node_path
    assert result.attempt_id == "att_" + command.attempt_id
    assert result.graph_version_id == version
    assert result.output == {
        "both": ["B", "A"],
        "left_only": ["D"],
        "right_only": ["C"],
    }
    assert len(result.usage) == 2
    assert all(item.billing_class == "subscription" for item in result.usage)
    assert result.usage_coverage.completeness == "partial"
    assert cost.cost.usd_estimate is None
    assert [
        (node.node_path, item.attempt_id)
        for node in cost.nodes
        for item in node.attempts
    ] == [(name, "att_" + claims[name].attempt_id) for name in sorted(claims)]
    totals = cost.token_totals
    assert (totals.input_tokens, totals.cached_input_tokens, totals.output_tokens) == (
        100,
        40,
        20,
    )

    database = Database(settings, observe_sqlite_serving=True)
    reopened = PersonalService(
        database,
        storage_dir / "unused",
        AuthorityClock(cost.cost.as_of),
        api_capture.diagnostics,
    )
    app = reopened.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await reopened.recover()
            replay = await client.trigger("default", deploy.graph, request, "compare")
            assert replay.response == accepted
            assert (await client.get_run_result("default", run_id)).response == result
            assert (await client.get_run_cost("default", run_id)).response == cost
            async with database.read_transaction() as reader:
                versions = {
                    row.attempt_id: (row.id, row.digest)
                    for row in await reader.execute(
                        select(
                            artifact_version.c.attempt_id,
                            artifact_version.c.id,
                            artifact_version.c.digest,
                        ).where(
                            artifact_version.c.run_id == run_id[4:],
                            artifact_version.c.output_name == "summary",
                        )
                    )
                }
                grants = (
                    await reader.execute(
                        select(
                            attempt.c.id,
                            attempt.c.lease_owner,
                            attempt_dispatcher.c.closed_at,
                        ).join(
                            attempt_dispatcher,
                            attempt_dispatcher.c.attempt_id == attempt.c.id,
                        )
                    )
                ).all()
                bindings, sealed = (
                    await reader.execute(
                        select(
                            attempt.c.input_bindings, attempt.c.execution_request
                        ).where(attempt.c.id == command.attempt_id)
                    )
                ).one()
            assert len(grants) == 3
            assert all(
                row.lease_owner is None and row.closed_at is not None for row in grants
            )
            assert set(command.input_bindings) == {"left", "right", "data"}
            descriptor = ClaimRequestDescriptor.model_validate(sealed)
            payload = (reopened.root / "artifacts").joinpath(
                *content_path(descriptor.storage_ref.address)
            )
            document = ObjectReader(payload.read_text()).object()
            assert document["format"] == "kora.feedback.join.v1"
            assert document["run_id"] == command.run_id
            assert (
                document["graph_version_id"]
                == command.execution_context.graph_version_id
            )
            assert document["attempt_id"] == command.attempt_id
            assert document["inputs"] == command.input_bindings
            producers = document["producers"]
            assert isinstance(producers, dict)
            assert producers.keys() == {"left", "right"}
            for key, name in (("left", "cause"), ("right", "symptom")):
                agent = claims[name]
                identity, digest = versions[agent.attempt_id]
                assert producers[key] == {
                    "node_path": name,
                    "agent_attempt_id": agent.attempt_id,
                    "artifact_version_id": identity,
                    "summary_digest": digest,
                }
                assert command.input_bindings[key] == {
                    "source": {
                        "kind": "artifact",
                        "artifact_version_id": identity,
                    },
                    "path": None,
                    "relation": "consumed",
                }
            declared: JsonObject = {
                name: {} for name in command.input_bindings if name != "data"
            }
            entries = {
                entry.name: entry
                for entry in read_attempt_inputs(bindings, declared).entries
            }
            swapped = prepare_attempt_inputs(
                declared,
                {
                    "left": entries["right"].artifact_version_id,
                    "right": entries["left"].artifact_version_id,
                },
            )
            async with database.transaction() as writer:
                await writer.execute(
                    update(attempt)
                    .where(attempt.c.id == command.attempt_id)
                    .values(input_bindings=swapped.storage)
                )
            await no_result(client, run_id, 503)
    finally:
        await database.close_sqlite_serving()


@pytest.mark.asyncio
async def test_single_slot_recovers_after_bad_agent_and_rejected_comparison(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await deploy_request()
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    held = storage_dir / "started"
    held.mkdir()
    started: list[str] = []
    runs: list[str] = []
    unknown_id = "Z-99"

    def reply(prompt: str) -> tuple[str, tuple[str, int] | None]:
        name = next(key for key in ANSWERS if f"same {key}." in prompt)
        started.append(name)
        if len(started) == 1:
            return '{"ids":[1]}', (str(held), 2)
        if len(started) == 4:
            return json.dumps({"ids": [unknown_id]}), None
        return ANSWERS[name], None

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir, database, clock, api_capture, reply, turns, delivered
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            version = (await client.deploy("default", deploy)).response.graph_version_id
            request = TriggerRequest(params=PARAMS, graph_version=version)
            for rejected in (
                OpaqueObject({"items": [{"id": "A"}, {"id": "A"}], "request": "a"}),
                OpaqueObject({**PARAMS, "request": "a" * 65536}),
            ):
                with pytest.raises(ApiError) as bad:
                    await client.trigger(
                        "default",
                        deploy.graph,
                        TriggerRequest(params=rejected, graph_version=version),
                        "bad-input",
                    )
                assert bad.value.status == 422

            async with asyncio.timeout(75), asyncio.TaskGroup() as group:
                group.create_task(service.run())
                try:
                    for index in range(3):
                        key = f"single-{index}"
                        accepted = (
                            await client.trigger("default", deploy.graph, request, key)
                        ).response
                        assert isinstance(accepted, AcceptedRun)
                        runs.append(accepted.run_id)
                        if not index:
                            while not any(held.iterdir()):
                                await asyncio.sleep(0.01)
                            assert service.capacity == len(started) == 1
                            async with database.read_transaction() as reader:
                                counts = list(
                                    await reader.scalars(
                                        select(node_instance.c.attempt_count)
                                    )
                                )
                            assert sorted(counts) == [0, 0, 1]
                            (held / "release").touch()
                        completed = [
                            await delivered.get() for _ in range(2 if index == 0 else 3)
                        ]
                        assert all(
                            item.run_id == accepted.run_id[4:] for item in completed
                        )
                        assert {
                            item.node_path for item in completed[:2]
                        } == ANSWERS.keys()
                        if index:
                            assert completed[-1].node_path == "compare"
                        replay = (
                            await client.trigger("default", deploy.graph, request, key)
                        ).response
                        assert replay == accepted
                finally:
                    service.stop()
            for run_id in runs[:2]:
                await no_result(client, run_id)
                cost = (await client.get_run_cost("default", run_id)).response
                assert cost.token_totals.input_tokens == 100
                assert cost.cost.usd_estimate is None
                assert all(len(node.attempts) == 1 for node in cost.nodes)
            history = (await client.list_run_events("default", runs[1])).response
            recovered = (await client.get_run_result("default", runs[2])).response
            async with database.read_transaction() as reader:
                states = {
                    (row.run_id, row.node_path): (row.status, row.attempt_count)
                    for row in await reader.execute(select(node_instance))
                }
                closed = list(
                    await reader.scalars(select(attempt_dispatcher.c.closed_at))
                )
    finally:
        await database.close_sqlite_serving()

    assert len(set(runs)) == 3
    assert delivered.empty()
    assert len(started) == len(turns) == 6
    assert states[runs[0][4:], started[0]] == ("failed", 1)
    assert states[runs[0][4:], started[1]] == ("succeeded", 1)
    assert states[runs[0][4:], "compare"] == ("upstream_failed", 0)
    assert states[runs[1][4:], "compare"] == ("failed", 1)
    assert [
        (item.kind, item.reason)
        for item in history.items
        if item.kind.endswith(".failed")
    ] == [
        ("run.failed", "unknown_candidate_id"),
        ("node.failed", "unknown_candidate_id"),
        ("attempt.failed", "unknown_candidate_id"),
    ]
    assert unknown_id not in history.model_dump_json()
    assert states[runs[2][4:], "compare"] == ("succeeded", 1)
    assert recovered.output == {
        "both": ["B", "A"],
        "left_only": ["D"],
        "right_only": ["C"],
    }
    assert len(closed) == 8
    assert all(value is not None for value in closed)


@pytest.mark.asyncio
@pytest.mark.parametrize("remove_summary", [False, True])
async def test_restart_after_first_publication_requires_both_saved_inputs(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    remove_summary: bool,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await deploy_request()
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []

    async def stop_after_one(claim: WorkerClaim) -> None:
        service.stop()

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        match_answer,
        turns,
        delivered,
        stop_after_one,
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            version = (await client.deploy("default", deploy)).response.graph_version_id
            request = TriggerRequest(params=PARAMS, graph_version=version)
            accepted = (
                await client.trigger("default", deploy.graph, request, "restart")
            ).response
            assert isinstance(accepted, AcceptedRun)

            await asyncio.wait_for(service.run(), 30)
            first = delivered.get_nowait()
            await no_result(client, accepted.run_id)
            async with database.read_transaction() as reader:
                stored = await reader.scalar(
                    select(artifact_version.c.storage_ref).where(
                        artifact_version.c.attempt_id == first.attempt_id,
                        artifact_version.c.output_name == "summary",
                    )
                )
    finally:
        await database.close_sqlite_serving()
    assert len(turns) == 1
    assert isinstance(stored, str)
    if remove_summary:
        ref = ContentRef.model_validate_json(stored)
        (service.root / "artifacts").joinpath(*content_path(ref.address)).unlink()

    restarted = await asyncio.to_thread(
        run_python,
        [
            "-m",
            "tests.api.resume_comparison",
            str(storage_dir),
            first.run_id,
            first.node_path,
        ],
        {},
    )
    assert restarted.code == 0, restarted.stderr
    database = Database(settings, observe_sqlite_serving=True)
    resumed = PersonalService(
        database, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = resumed.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            async with database.read_transaction() as reader:
                row = (
                    await reader.execute(
                        select(
                            attempt.c.id,
                            attempt.c.status,
                            attempt.c.execution_state,
                            attempt.c.recovery,
                            attempt.c.error_class,
                            attempt.c.lease_owner,
                        )
                        .join(
                            node_instance,
                            node_instance.c.id == attempt.c.node_instance_id,
                        )
                        .where(
                            node_instance.c.node_path == "compare",
                            node_instance.c.run_id == first.run_id,
                        )
                    )
                ).one()
            if remove_summary:
                await no_result(client, accepted.run_id)
                assert row.status == "failed"
                assert row.error_class == "artifact_invalid"
                recovery = HeartbeatRecovery.model_validate(row.recovery)
                assert recovery.worker is not None
                receipt = recovery.worker.termination
                assert receipt is not None
                assert receipt.attempt_id == row.id
                assert receipt.scope == EvidenceScope.NO_RUNNER_STARTED
            else:
                result = (
                    await client.get_run_result("default", accepted.run_id)
                ).response
                assert result.attempt_id == "att_" + row.id
                assert result.output["both"] == ["B", "A"]
                assert row.status == "succeeded"
    finally:
        await database.close_sqlite_serving()

    assert row.execution_state == "stopped"
    assert row.lease_owner is None
    assert delivered.empty()


@pytest.mark.asyncio
async def test_stopping_live_siblings_retires_both_without_a_command(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await deploy_request()
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []
    started = storage_dir / "started"
    started.mkdir()

    def reply(prompt: str) -> tuple[str, tuple[str, int]]:
        return match_answer(prompt)[0], (str(started), 2)

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        reply,
        turns,
        delivered,
        slots=2,
        interrupt=True,
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            version = (await client.deploy("default", deploy)).response.graph_version_id
            request = TriggerRequest(params=PARAMS, graph_version=version)
            accepted = (
                await client.trigger("default", deploy.graph, request, "interrupt")
            ).response
            assert isinstance(accepted, AcceptedRun)

            async with asyncio.timeout(60), asyncio.TaskGroup() as group:
                group.create_task(service.run())
                try:
                    while len(list(started.iterdir())) < 2:
                        await asyncio.sleep(0.01)
                finally:
                    service.stop()
            await no_result(client, accepted.run_id)
            page = (await client.list_run_events("default", accepted.run_id)).response
            async with database.read_transaction() as reader:
                failures = (
                    await reader.execute(
                        select(event.c.kind, event.c.payload).where(
                            event.c.run_id == accepted.run_id[4:],
                            event.c.kind.in_(
                                ("attempt.failed", "node.failed", "run.failed")
                            ),
                        )
                    )
                ).all()
                grants = (
                    await reader.execute(
                        select(
                            attempt.c.id,
                            attempt.c.status,
                            attempt.c.execution_state,
                            attempt.c.lease_owner,
                            attempt.c.lease_until,
                            attempt_dispatcher.c.closed_at,
                            attempt_dispatcher.c.evidence,
                        ).join(
                            attempt_dispatcher,
                            attempt_dispatcher.c.attempt_id == attempt.c.id,
                        )
                    )
                ).all()
                command = (
                    await reader.execute(
                        select(
                            node_instance.c.status,
                            node_instance.c.attempt_count,
                            node_instance.c.current_attempt_id,
                        ).where(
                            node_instance.c.run_id == accepted.run_id[4:],
                            node_instance.c.node_path == "compare",
                        )
                    )
                ).one()
    finally:
        await database.close_sqlite_serving()

    assert sorted(row.kind for row in failures) == [
        "attempt.failed",
        "attempt.failed",
        "node.failed",
        "node.failed",
        "run.failed",
    ]
    assert all(row.payload["reason"] == "worker_shutdown" for row in failures)
    history = [item for item in page.items if item.kind.endswith(".failed")]
    assert len(history) == 5
    assert all(item.reason == "worker_shutdown" for item in history)
    assert {item.node_path for item in history} == {None, "cause", "symptom"}
    assert command == ("upstream_failed", 0, None)
    assert len(turns) == len(grants) == delivered.qsize() == 2
    claims = [delivered.get_nowait() for _ in grants]
    assert {claim.node_path for claim in claims} == ANSWERS.keys()
    assert {claim.attempt_id for claim in claims} == {row.id for row in grants}
    for row in grants:
        assert row.status == "failed"
        assert row.execution_state == "stopped"
        assert row.lease_owner is row.lease_until is None
        assert row.closed_at is not None
        assert row.evidence is not None
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_both_agents_resume_after_another_graph_releases_the_only_slot(
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    single = await deploy_request(EXAMPLE.parents[1] / "support-topic/graph.py")
    deploy = await deploy_request()
    held = storage_dir / "occupied"
    held.mkdir()
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    turns: list[str] = []

    def reply(prompt: str) -> tuple[str, tuple[str, int] | None]:
        if "Classify the customer message" in prompt:
            return '{"topic":"delivery"}', (str(held), 2)
        return match_answer(prompt)

    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir, database, clock, api_capture, reply, turns, delivered
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as client,
        ):
            await service.recover()
            topic = (await client.deploy("default", single)).response.graph_version_id
            version = (await client.deploy("default", deploy)).response.graph_version_id
            request = TriggerRequest(params=PARAMS, graph_version=version)
            await client.trigger(
                "default",
                single.graph,
                TriggerRequest(
                    params=OpaqueObject({"message": "late"}), graph_version=topic
                ),
                "occupy",
            )

            async with asyncio.timeout(45), asyncio.TaskGroup() as group:
                group.create_task(service.run())
                try:
                    while not any(held.iterdir()):
                        await asyncio.sleep(0.01)
                    accepted = (
                        await client.trigger(
                            "default", deploy.graph, request, "waiting"
                        )
                    ).response
                    assert isinstance(accepted, AcceptedRun)
                    run_id = accepted.run_id
                    waiting = select(node_instance.c.node_path).where(
                        node_instance.c.run_id == run_id[4:],
                        node_instance.c.status == "waiting",
                    )
                    while True:
                        async with database.read_transaction() as reader:
                            if set(await reader.scalars(waiting)) == ANSWERS.keys():
                                break
                        await asyncio.sleep(0.05)
                    assert len(turns) == service.capacity == 1
                    await no_result(client, run_id)
                    (held / "release").touch()
                    completed = [await delivered.get() for _ in range(4)]
                finally:
                    service.stop()
            result = (await client.get_run_result("default", run_id)).response
    finally:
        await database.close_sqlite_serving()

    assert delivered.empty()
    assert len(turns) == 3
    assert completed[0].node_path == "classify"
    assert all(claim.run_id == run_id[4:] for claim in completed[1:])
    assert {claim.node_path for claim in completed[1:3]} == ANSWERS.keys()
    assert completed[3].node_path == result.node_path == "compare"
    assert result.output["both"] == ["B", "A"]

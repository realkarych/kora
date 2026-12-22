import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.exchange import CURRENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.routes import RouteName
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import attempt, attempt_dispatcher
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.personal import PersonalClosure
from kora.protocols.time import SystemClock
from kora.runner.identity import IdentityObservation
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_exchange import PersonalClient
from kora.standalone.personal_worker import PersonalWorker
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.target_slots import TargetReplies, TargetService, target_graph
from tests.api.test_worker_slots import submit_three
from tests.api.worker_cancellation import CancelAtHeartbeat

__all__ = ["api_capture", "preparer", "storage_dir"]

TARGET_HEARTBEAT: ContextVar[bool] = ContextVar("busy_first_heartbeat", default=False)


class BusyFirstHeartbeat(Database):
    remaining = 0
    first_request: str | None = None

    @asynccontextmanager
    async def _timed_writer(self, deadline: float) -> AsyncGenerator[AsyncConnection]:
        exchange = CURRENT.get()
        if (
            self.remaining
            and TARGET_HEARTBEAT.get()
            and exchange
            and exchange.route == RouteName.HEARTBEAT
        ):
            self.remaining -= 1
            if self.first_request is None:
                self.first_request = exchange.request_id
            async with self.transaction() as writer:
                sealed = await writer.scalar(
                    select(attempt.c.id).where(
                        attempt.c.execution_request.is_not(None),
                        attempt.c.last_heartbeat_at.is_(None),
                    )
                )
                assert sealed is not None
                async with super()._timed_writer(deadline) as connection:
                    yield connection
        else:
            async with super()._timed_writer(deadline) as connection:
                yield connection


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slots", "block_closure"), [(1, False), (2, False), (1, True)]
)
async def test_first_heartbeat_timeout_releases_only_with_delivered_closure(
    storage_dir: Path,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    slots: int,
    block_closure: bool,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await target_graph(storage_dir)
    replies = TargetReplies(storage_dir, slots)
    claims: list[WorkerClaim] = []
    peer_finished = asyncio.Event()
    completed: set[str] = set()

    async def finish_peer_before_closure() -> None:
        (replies.barrier / "release").touch()
        await peer_finished.wait()
        async with db.read_transaction() as reader:
            still_open = await reader.scalar(
                select(attempt.c.current_dispatcher_open).where(
                    attempt.c.id == claims[0].attempt_id
                )
            )
        assert still_open

    class Worker(PersonalWorker):
        capacity = slots
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            claims.append(claim)
            if len(claims) == 1:
                if slots == 2:
                    while not any(replies.barrier.iterdir()):
                        await asyncio.sleep(0.01)
                db.remaining = 2 if block_closure else 1
                token = TARGET_HEARTBEAT.set(True)
                try:
                    await super().execute(client, claim)
                except ApiError:
                    if slots == 2:
                        self.recovery.push_async_callback(finish_peer_before_closure)
                    raise
                finally:
                    TARGET_HEARTBEAT.reset(token)
            else:
                if slots == 2 and len(claims) == 2:
                    self.recovery.callback(peer_finished.set)
                await super().execute(client, claim)
                completed.add(claim.run_id)
                if len(completed) == 2:
                    service.stop()

        async def _close_unstarted(
            self,
            client: PersonalClient,
            claim: WorkerClaim,
            payload: bytes,
            closure: PersonalClosure,
            refusal: ApiError,
        ) -> None:
            token = TARGET_HEARTBEAT.set(True)
            try:
                await super()._close_unstarted(client, claim, payload, closure, refusal)
            finally:
                TARGET_HEARTBEAT.reset(token)

    class Service(TargetService):
        worker_type = Worker

    class Restarted(Service):
        def process_identity(self) -> IdentityObservation:
            observation = super().process_identity()
            process = observation.process
            assert process is not None
            identity = process.identity
            fresh = identity.model_copy(update={"pid": identity.pid + 1})
            return replace(observation, process=replace(process, identity=fresh))

    db = BusyFirstHeartbeat(settings, observe_sqlite_serving=True)
    service = Service(db, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            targets = await submit_three(operator, deploy)

            with pytest.RaisesGroup(ApiError, flatten_subgroups=True) as caught:
                async with asyncio.timeout(45):
                    await service.run()
            first = claims[0]
            async with db.read_transaction() as reader:
                failed = (
                    await reader.execute(
                        select(
                            attempt.c.status,
                            attempt.c.execution_state,
                            attempt.c.recovery_required,
                            attempt.c.recovery,
                            attempt.c.lease_owner,
                            attempt.c.lease_until,
                            attempt.c.current_dispatcher_open,
                            attempt.c.last_heartbeat_at,
                        ).where(attempt.c.id == first.attempt_id)
                    )
                ).one()
    finally:
        await db.close_sqlite_serving()

    error = caught.value.exceptions[0]
    while isinstance(error, ExceptionGroup):
        (error,) = error.exceptions
    assert error.status == 409
    assert error.code == "API002"
    detail = error.body["error"]
    assert isinstance(detail, dict)
    assert detail["retryable"] is True
    assert detail["details"] == {"reason": "lock_timeout"}
    assert detail["request_id"] == db.first_request
    assert db.remaining == db.units_in_flight() == 0
    assert len(claims) == slots
    assert replies.started == {targets[key] for key in completed}
    if block_closure:
        assert isinstance(error.__cause__, ApiError)
        assert error.__cause__.status == 409
        assert (failed.status, failed.execution_state) == ("claimed", "unknown")
        assert failed.current_dispatcher_open
        assert failed.lease_owner == first.current_grant.worker_id
        assert failed.lease_until == first.lease_until
        assert failed.last_heartbeat_at is None
        return

    assert error.__cause__ is None
    assert not failed.current_dispatcher_open
    assert failed.lease_owner is failed.lease_until is None
    assert (failed.status, failed.execution_state) == ("failed", "stopped")
    assert not failed.recovery_required
    assert failed.recovery["worker"]["termination"]["scope"] == "no_runner_started"

    reopened = Database(settings, observe_sqlite_serving=True)
    service = Restarted(
        reopened, storage_dir / "unused", clock, api_capture.diagnostics
    )
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
            asyncio.timeout(45),
        ):
            await service.recover()
            await service.run()
            with pytest.raises(ApiError) as missing:
                await operator.get_run_result("default", "run_" + first.run_id)
            served = {
                key: (await operator.get_run_result("default", "run_" + key)).document[
                    "output"
                ]
                for key in completed
            }
            async with reopened.read_transaction() as reader:
                grants = (
                    await reader.execute(
                        select(
                            attempt.c.id,
                            attempt.c.status,
                            attempt.c.lease_until,
                            attempt_dispatcher.c.evidence,
                        ).join(
                            attempt_dispatcher,
                            attempt_dispatcher.c.attempt_id == attempt.c.id,
                        )
                    )
                ).all()
    finally:
        await reopened.close_sqlite_serving()

    assert missing.value.status == 409
    assert missing.value.code == "API002"
    assert len(claims) == len(grants) == len(targets) == 3
    assert len({row.id for row in grants}) == 3
    assert completed == targets.keys() - {first.run_id}
    assert served == {key: {"checked": targets[key]} for key in completed}
    for row in grants:
        assert row.status == ("failed" if row.id == first.attempt_id else "succeeded")
        assert row.lease_until is None
        assert row.evidence is not None
    assert reopened.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("blocks", [1, 2])
async def test_completed_turn_retries_only_one_busy_closure(
    storage_dir: Path,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    blocks: int,
) -> None:
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    assert issued.cli_credential is not None
    deploy = await target_graph(storage_dir)
    replies = TargetReplies(storage_dir, 1)
    claims: list[WorkerClaim] = []

    class BusyClosure(Database):
        remaining = 0

        @asynccontextmanager
        async def _timed_writer(
            self, deadline: float
        ) -> AsyncGenerator[AsyncConnection]:
            exchange = CURRENT.get()
            if self.remaining and exchange and exchange.route == RouteName.HEARTBEAT:
                self.remaining -= 1
                async with (
                    self.transaction(),
                    super()._timed_writer(deadline) as writer,
                ):
                    yield writer
            else:
                async with super()._timed_writer(deadline) as writer:
                    yield writer

    async def hold_writer() -> None:
        db.remaining = blocks

    class Worker(PersonalWorker):
        turn = staticmethod(replies.turn)

        async def execute(self, client: PersonalClient, claim: WorkerClaim) -> None:
            claims.append(claim)
            busy = CancelAtHeartbeat(client, hold_writer, "before_closure")
            await super().execute(busy, claim)
            service.stop()

    class Service(TargetService):
        worker_type = Worker

    db = BusyClosure(settings, observe_sqlite_serving=True)
    service = Service(db, storage_dir / "unused", clock, api_capture.diagnostics)
    app = service.application(preparer)
    try:
        async with (
            lifespan(app),
            KoraClient(
                "http://127.0.0.1", issued.cli_credential, asgi_app=app
            ) as operator,
        ):
            await service.recover()
            targets = await submit_three(operator, deploy)

            async with asyncio.timeout(45):
                if blocks == 1:
                    await service.run()
                else:
                    with pytest.RaisesGroup(ApiError, flatten_subgroups=True):
                        await service.run()
            (claim,) = claims
            async with db.read_transaction() as reader:
                row = (
                    await reader.execute(
                        select(
                            attempt.c.status,
                            attempt.c.current_dispatcher_open,
                            attempt.c.lease_owner,
                            attempt_dispatcher.c.evidence,
                        )
                        .join(
                            attempt_dispatcher,
                            attempt_dispatcher.c.attempt_id == attempt.c.id,
                        )
                        .where(attempt.c.id == claim.attempt_id)
                    )
                ).one()
            if blocks == 1:
                result = await operator.get_run_result("default", "run_" + claim.run_id)
                assert result.document["output"] == {"checked": targets[claim.run_id]}
    finally:
        await db.close_sqlite_serving()

    assert replies.started == {targets[claim.run_id]}
    assert db.remaining == db.units_in_flight() == 0
    if blocks == 1:
        assert row.status == "succeeded"
        assert not row.current_dispatcher_open
        assert row.lease_owner is None
        assert row.evidence is not None
    else:
        assert row.status == "claimed"
        assert row.current_dispatcher_open
        assert row.lease_owner == claim.current_grant.worker_id
        assert row.evidence is None

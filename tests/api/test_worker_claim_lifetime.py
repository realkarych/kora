import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import cast

import pytest
import pytest_asyncio
from alembic import command
from sqlalchemy import func, select
from starlette.types import Message, Receive, Scope, Send

from kora.api.exchange import ApiExchange
from kora.api.installed_worker import installed_worker_profile
from kora.cel_eval.thread import Evaluator
from kora.client import ClientError, KoraClient
from kora.client.errors import ApiError, Failure, Outcome
from kora.conformance.capture import captured
from kora.db.connection import Database, DatabaseSettings, Dialect
from kora.db.first_claim_catalog import postgres_catalog_absent
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.migrations.environment import alembic_config, current_revision
from kora.db.run_event_page_v1 import RUN_EVENT_REVISION
from kora.db.tables import attempt_dispatcher, first_claim_catalog_tables
from kora.engine.locks import TransitionLocks
from kora.engine.namespace_policy import (
    NamespacePolicyConfiguration,
    namespace_policy_scopes,
    write_namespace_policy,
)
from kora.engine.worker_claim_poll import (
    ClaimReceiptLookupTiming,
    observe_claim_receipt_lookup,
)
from kora.ir.json import JsonObject
from kora.observability import LoggingSettings
from tests.api.claim_restart_process import claim_process, lose_claim_response
from tests.api.claim_support import (
    BEARER,
    LIMITS,
    authorize_claim_worker,
    claim_api,
    claim_application,
    request,
)
from tests.api.deployment_cases import evaluator, skeleton_ir
from tests.api.support import HttpCall, lifespan
from tests.db.closing import ConnectionLedger
from tests.db.conftest import (
    catalog_predecessor_db_upgrade as catalog_predecessor_db_upgrade,
)
from tests.db.conftest import (
    catalog_predecessor_installation as catalog_predecessor_installation,
)
from tests.db.predecessor import PredecessorDbUpgrade
from tests.db.seed import START
from tests.db.test_ordinary_sqlite_upgrade import expect_upgrade, prepare_revision
from tests.engine.claim_support import ClaimCase, another_run, claim_case, state
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["claim_api", "evaluator"]


@dataclass
class HeldClaimResponse(HttpCall):
    payload: bytes = b""
    lose_response: bool = False
    sending: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    async def receive(self) -> Message:
        self.receives += 1
        return {"type": "http.request", "body": self.payload, "more_body": False}

    async def send(self, message: Message) -> None:
        await super().send(message)
        if message["type"] == "http.response.start":
            self.sending.set()
            await self.release.wait()
            if self.lose_response:
                raise ConnectionResetError("claim response receiver disconnected")


def receipt_phase(phase: str, at: float, deadline: float) -> str:
    cutoff = "before_cutoff" if at < deadline else "at_or_after_cutoff"
    return f"{phase}={round((deadline - at) * 1000):+d}[{cutoff}]"


def claim_replay_timeout_note(
    phases: dict[str, float],
    receipt_lookup: ClaimReceiptLookupTiming | None,
    deadline: float,
) -> str:
    rendered = [
        (at, f"{phase}={round((deadline - at) * 1000):+d}")
        for phase, at in phases.items()
    ]
    if receipt_lookup is not None:
        if receipt_lookup.entered_at is not None:
            at = receipt_lookup.entered_at
            rendered.append((at, receipt_phase("receipt_lookup_entered", at, deadline)))
        if receipt_lookup.settled is not None:
            at, hit = receipt_lookup.settled
            phase = "receipt_hit" if hit else "receipt_miss"
            rendered.append((at, receipt_phase(phase, at, deadline)))
    rendered.sort(key=lambda sample: sample[0])
    marks = " ".join(mark for _, mark in rendered)
    return f"Claim replay remaining milliseconds: {marks}"[:1024]


class ClaimReplayTiming:
    def __init__(self, app: ApiExchange) -> None:
        self.app: ApiExchange = app
        self.loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        self.phases: dict[str, float] = {}
        self.receipt_lookup: ClaimReceiptLookupTiming | None = None

    def mark(self, phase: str) -> None:
        self.phases[phase] = self.loop.time()

    def exchange_done(self, _: asyncio.Future[object]) -> None:
        self.mark("exchange_done_observed")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.mark("asgi_entered")
        task = asyncio.current_task()
        if task is not None:
            task.add_done_callback(self.exchange_done)

        async def observed_send(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.start":
                self.mark("asgi_headers_sent")
            elif message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                self.mark("asgi_body_sent")

        with observe_claim_receipt_lookup() as lookup:
            self.receipt_lookup = lookup
            await self.app(scope, receive, observed_send)
        self.mark("asgi_returned")

    @asynccontextmanager
    async def watchdog(self) -> AsyncGenerator[None]:
        timer = asyncio.timeout(10)
        nested_timeout = False
        try:
            async with timer:
                try:
                    yield
                except TimeoutError:
                    nested_timeout = True
                    raise
        except TimeoutError as error:
            deadline = timer.when()
            if not nested_timeout and timer.expired() and deadline is not None:
                note = claim_replay_timeout_note(
                    self.phases, self.receipt_lookup, deadline
                )
                error.add_note(note)
            raise


def test_claim_replay_timeout_note_classifies_receipt_marks_before_rounding() -> None:
    deadline = 10.0
    phases = {"asgi_entered": 9.0, "exchange_done_observed": 11.0}
    prefix = "Claim replay remaining milliseconds: asgi_entered=+1000"
    suffix = "exchange_done_observed=-1000"
    hit = ClaimReceiptLookupTiming(entered_at=9.9999, settled=(10.0001, True))
    miss = ClaimReceiptLookupTiming(entered_at=9.9999, settled=(deadline, False))
    interrupted = ClaimReceiptLookupTiming(entered_at=9.9999)

    hit_note = claim_replay_timeout_note(phases, hit, deadline)
    miss_note = claim_replay_timeout_note(phases, miss, deadline)
    interrupted_note = claim_replay_timeout_note(phases, interrupted, deadline)
    absent_note = claim_replay_timeout_note(phases, None, deadline)

    assert hit_note == (
        f"{prefix} receipt_lookup_entered=+0[before_cutoff] "
        f"receipt_hit=+0[at_or_after_cutoff] {suffix}"
    )
    assert miss_note == (
        f"{prefix} receipt_lookup_entered=+0[before_cutoff] "
        f"receipt_miss=+0[at_or_after_cutoff] {suffix}"
    )
    assert (
        interrupted_note
        == f"{prefix} receipt_lookup_entered=+0[before_cutoff] {suffix}"
    )
    assert absent_note == f"{prefix} {suffix}"


@pytest_asyncio.fixture
async def claim_response_app(
    database: Database, evaluator: Evaluator, single_claim: bool
) -> AsyncGenerator[tuple[ClaimCase, ApiExchange]]:
    case = await claim_case(database, evaluator)
    await authorize_claim_worker(database, case)
    profile = installed_worker_profile("2000")
    assert profile is not None
    clock = AuthorityClock()
    with captured("api", LoggingSettings(), "claim-response", clock.now) as capture:
        yield (
            case,
            claim_application(
                database,
                capture,
                clock,
                limits=profile.limits if single_claim else LIMITS,
                single_claim=single_claim,
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receiver", "single_claim"),
    [
        pytest.param("slow", False, id="generic-slow"),
        pytest.param("lost", False, id="generic-lost"),
        pytest.param("cancelled", False, id="generic-cancelled"),
        pytest.param("lost", True, id="installed-slot-lost"),
        pytest.param("cancelled", True, id="installed-slot-cancelled"),
    ],
)
async def test_claim_settles_before_response_delivery_and_replays_after_loss(
    database: Database,
    claim_response_app: tuple[ClaimCase, ApiExchange],
    receiver: str,
    single_claim: bool,
) -> None:
    case, app = claim_response_app
    call = HeldClaimResponse(
        path="/api/v1/workers/claim-worker/claims",
        method="POST",
        headers=[
            (b"authorization", ("Bearer " + BEARER).encode()),
            (b"content-type", b"application/json"),
        ],
        payload=request(case).model_dump_json().encode(),
        lose_response=receiver == "lost",
    )
    ledger = ConnectionLedger(database)
    timing = ClaimReplayTiming(app)

    replayed = None
    pending = asyncio.create_task(call.run(app))
    try:
        async with timing.watchdog():
            await call.sending.wait()
            timing.mark("original_response_held")
            held_units = database.units_in_flight()
            held_connections = ledger.outstanding
            committed = await state(database)
            timing.mark("state_read")
            async with KoraClient("http://127.0.0.1", BEARER, asgi_app=app) as client:
                timing.mark("held_replay_started")
                if single_claim:
                    with pytest.raises(ApiError) as busy:
                        await client.claim_worker(case.query.worker_id, request(case))
                    assert busy.value.status == 503
                    assert busy.value.code == "API011"
                    assert await state(database) == committed
                else:
                    replayed = await client.claim_worker(
                        case.query.worker_id, request(case)
                    )
            timing.mark("held_replay_joined")
            if receiver == "cancelled":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            elif receiver == "lost":
                call.release.set()
                with pytest.raises(ConnectionResetError):
                    await pending
            else:
                call.release.set()
                await pending
            timing.mark("original_joined")
            lookup_before_final = timing.receipt_lookup
            async with KoraClient(
                "http://127.0.0.1", BEARER, asgi_app=timing
            ) as client:
                timing.mark("final_replay_started")
                after_delivery = await client.claim_worker(
                    case.query.worker_id, request(case)
                )
        after = await state(database)
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)

    assert lookup_before_final is None
    lookup = timing.receipt_lookup
    assert lookup is not None
    assert lookup.entered_at is not None
    assert lookup.settled is not None
    returned_at, hit = lookup.settled
    assert hit is True
    assert (
        timing.phases["asgi_entered"]
        <= lookup.entered_at
        <= returned_at
        <= timing.phases["asgi_headers_sent"]
    )

    assert call.status == 200
    assert held_units == held_connections == 0
    assert len(committed["attempt_dispatcher"]) == 1
    assert committed == after
    assert after_delivery.claim is not None
    assert after_delivery.claim.attempt_id == case.binding.attempt_id
    if not single_claim:
        assert replayed == after_delivery
    assert ledger.outstanding == database.units_in_flight() == 0
    assert database.writer_is_free()


@pytest.mark.asyncio
async def test_lost_http_claim_recovers_original_grant_after_api_process_restart(
    database: Database, evaluator: Evaluator
) -> None:
    ir = skeleton_ir()
    cast(JsonObject, ir["runtime"])["limits"] = {"timeout": "1h"}
    case = await claim_case(database, evaluator, ir, capacity=2)
    tail = await another_run(database, case)
    original_request = request(case)
    namespace_id = case.binding.run.namespace_id
    later = START + timedelta(seconds=20)
    original_stall = timedelta(microseconds=19)
    next_stall = timedelta(seconds=4, microseconds=23)
    await authorize_claim_worker(database, case)

    async with claim_process(database.settings, START, original_stall) as first_process:
        async with lose_claim_response(first_process.origin) as lost:
            async with KoraClient(lost.origin, BEARER) as client:
                with pytest.raises(ClientError) as lost_response:
                    await client.claim_worker(case.query.worker_id, original_request)
            original = lost.original.result()
    async with database.transaction() as writer:
        locks = TransitionLocks(writer)
        await locks.acquire_scopes(namespace_policy_scopes(namespace_id))
        await write_namespace_policy(
            writer,
            locks,
            NamespacePolicyConfiguration.prepare(
                namespace_id, 3, {"require_protected_execution": False}
            ),
            later,
        )
    before_replay = await state(database)
    async with claim_process(database.settings, later, next_stall) as second_process:
        async with KoraClient(second_process.origin, BEARER) as client:
            replay = await client.claim_worker(case.query.worker_id, original_request)
            after_replay = await state(database)
            fresh = await client.claim_worker(tail.query.worker_id, request(tail))
    after_fresh = await state(database)

    assert first_process.pid != second_process.pid
    assert lost_response.value.reason is Failure.STREAM
    assert lost_response.value.outcome is Outcome.UNKNOWN
    assert original.claim is not None
    assert replay.claim is not None
    assert fresh.claim is not None
    assert original.claim.mode == "execute"
    assert original.claim.permitted_actions == ("seal_request",)
    assert original.claim.attempt_id == case.binding.attempt_id
    assert original.claim.limits["stall_after_us"] == "19"
    original_deadline = original.claim.deadline.value
    assert original_deadline is not None
    assert original_deadline.deadline().at == START + timedelta(hours=1)
    assert original.claim.execution_policy["namespace_revision"] == 2
    assert replay.claim.execution_policy["namespace_revision"] == 3
    policy = cast(JsonObject, replay.claim.execution_policy["values"])
    assert cast(JsonObject, policy["namespace"])["require_protected_execution"] is False
    assert (
        replay.claim.model_copy(
            update={"execution_policy": original.claim.execution_policy}
        )
        == original.claim
    )
    assert before_replay == after_replay
    assert len(before_replay["attempt_dispatcher"]) == 1
    assert len(after_fresh["attempt_dispatcher"]) == 2
    (original_basis,) = before_replay["attempt_first_claim_basis"]
    assert original_basis["dispatcher_id"] == original.claim.dispatcher_id
    assert original_basis["configured_stall_us"] == "19"
    assert fresh.claim.attempt_id == tail.binding.attempt_id
    assert fresh.claim.dispatcher_id != original.claim.dispatcher_id
    assert fresh.claim.limits["stall_after_us"] == "4000023"
    assert {
        row["dispatcher_id"]: row["configured_stall_us"]
        for row in after_fresh["attempt_first_claim_basis"]
    } == {original.claim.dispatcher_id: "19", fresh.claim.dispatcher_id: "4000023"}


@pytest.mark.asyncio
async def test_lost_http_claim_survives_direct_catalog_upgrade(
    catalog_predecessor_db_upgrade: PredecessorDbUpgrade,
    empty_database_settings: DatabaseSettings,
    evaluator: Evaluator,
) -> None:
    settings = empty_database_settings
    await prepare_revision(settings, RUN_EVENT_REVISION)
    database = Database(settings)
    try:
        case = await claim_case(database, evaluator)
        await authorize_claim_worker(database, case)
        original_request = request(case)
        worker = case.query.worker_id
        async with claim_process(settings, START, timedelta(microseconds=19)) as first:
            async with lose_claim_response(first.origin) as lost:
                async with KoraClient(lost.origin, BEARER) as client:
                    with pytest.raises(ClientError) as failure:
                        await client.claim_worker(worker, original_request)
                original = lost.original.result()
        assert failure.value.reason is Failure.STREAM
        assert failure.value.outcome is Outcome.UNKNOWN
        assert original.claim is not None
        assert original.claim.attempt_id == case.binding.attempt_id
        assert original.claim.limits["stall_after_us"] == "19"
        committed = await state(database)
        [receipt] = committed["attempt_dispatcher"]
        [basis] = committed["attempt_first_claim_basis"]
        assert receipt["id"] == basis["dispatcher_id"] == original.claim.dispatcher_id
        assert basis["configured_stall_us"] == "19"
    finally:
        await database.close()

    await expect_upgrade(
        settings, RUN_EVENT_REVISION, 1, catalog_predecessor_db_upgrade
    )
    reopened = Database(settings)
    try:
        assert await state(reopened) == committed
        async with claim_process(
            settings, START + timedelta(seconds=20), timedelta(seconds=4)
        ) as second:
            assert second.pid != first.pid
            async with KoraClient(second.origin, BEARER) as client:
                assert await client.claim_worker(worker, original_request) == original
        assert await state(reopened) == committed
        async with reopened.read_snapshot() as reader:
            assert (
                await reader.run_sync(current_revision) == FIRST_CLAIM_CATALOG_REVISION
            )
            if reopened.dialect is Dialect.SQLITE:
                for table in first_claim_catalog_tables:
                    assert (
                        await reader.scalar(select(func.count()).select_from(table))
                        == 0
                    )
            else:
                assert await postgres_catalog_absent(reader)
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", ["0033", RUN_EVENT_REVISION])
async def test_predecessor_claim_route_keeps_legacy_replay_after_upgrade(
    empty_database_settings: DatabaseSettings,
    evaluator: Evaluator,
    successor: str,
) -> None:
    profile = installed_worker_profile("2000")
    assert profile is not None
    limits = profile.limits
    database = Database(empty_database_settings)
    try:
        async with database.migration_connection(target="0032") as migration:
            await migration.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), "0032")
            )
        await database.close()
        database = Database(empty_database_settings)
        case = await claim_case(database, evaluator)
        await authorize_claim_worker(database, case)
        clock = AuthorityClock()
        with captured("api", LoggingSettings(), "legacy-claim", clock.now) as capture:
            original_app = claim_application(database, capture, clock, limits=limits)

            async with (
                lifespan(original_app),
                KoraClient("http://127.0.0.1", BEARER, asgi_app=original_app) as client,
            ):
                original = await client.claim_worker(
                    case.query.worker_id, request(case)
                )
                replay_on_predecessor = await client.claim_worker(
                    case.query.worker_id, request(case)
                )
        async with database.read_transaction() as reader:
            legacy_receipts = tuple(
                await reader.scalars(select(attempt_dispatcher.c.id))
            )
    finally:
        await database.close()
    database = Database(empty_database_settings)
    try:
        async with database.migration_connection(target=successor) as migration:
            assert await migration.run_sync(current_revision) == "0032"
            await migration.commit()
            await migration.run_sync(
                lambda sync: command.upgrade(alembic_config(sync), successor)
            )
            head = await migration.run_sync(current_revision)
        await database.close()
        database = Database(empty_database_settings)
        clock.moment += timedelta(seconds=20)
        before_replay = await state(database)
        with captured("api", LoggingSettings(), "legacy-claim", clock.now) as capture:
            replacement = claim_application(
                database,
                capture,
                clock,
                default_stall=timedelta(microseconds=29),
                limits=limits,
            )
            async with (
                lifespan(replacement),
                KoraClient("http://127.0.0.1", BEARER, asgi_app=replacement) as client,
            ):
                replay_after_migration = await client.claim_worker(
                    case.query.worker_id, request(case)
                )
        after = await state(database)
    finally:
        await database.close()

    assert head == successor
    assert original.claim is not None
    assert replay_after_migration.claim is not None
    assert original.claim.limits["stall_after_us"] == "17"
    assert replay_on_predecessor == original
    assert replay_after_migration.claim.limits["stall_after_us"] == "29"
    assert (
        replay_after_migration.claim.model_copy(
            update={"limits": original.claim.limits}
        )
        == original.claim
    )
    assert legacy_receipts == (original.claim.dispatcher_id,)
    assert [row["id"] for row in after["attempt_dispatcher"]] == list(legacy_receipts)
    assert after["attempt_first_claim_basis"] == []
    assert before_replay == after

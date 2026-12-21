import asyncio
import sys
import threading
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from threading import Lock
from types import FrameType
from typing import Literal

import httpx
import pytest
from sqlalchemy import Connection, event
from sqlalchemy.util import await_

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database, DatabaseSettings
from kora.engine.start_acceptance import acquire_manual_start, select_manual_start
from kora.engine.start_facts import SelectedStartVersion
from kora.engine.start_records import prepare_manual_start_request
from kora.engine.start_replay import ManualStartCandidate, read_manual_start_candidate
from kora.ir.json import JsonObject
from kora.models.errors import EmptyDetails
from tests.api.deployment_cases import GRAPH, HARNESS, skeleton_ir
from tests.api.support import api_capture, application, client_for, deployment_services
from tests.api.test_graph_deployment import with_prompt
from tests.api.test_trigger_route import RUNS, VERSIONS, error_of, keyed, user
from tests.cel_eval.isolated import isolated_owner
from tests.cel_eval.pattern_validation_scenarios import assert_settled
from tests.db.closing import (
    CONDITION_DEADLINE_SECONDS,
    ConnectionLedger,
    WriterCutoffLoop,
    until,
)
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding

__all__ = ["api_capture"]

ExpiryStage = Literal["selection", "replay", "source"]
TRIGGER_KEY: str = "private-ordinary-deadline-request-key"


@asynccontextmanager
async def trigger_client(
    database: Database, capture: Capture, graph: JsonObject
) -> AsyncGenerator[tuple[httpx.AsyncClient, dict[str, str], DeploymentPreparer], None]:
    headers, _ = await user(database)
    with isolated_owner() as owner:
        async with DeploymentPreparer(
            AuthorityClock(),
            owner,
            binding=publication_binding(),
            parameter_binding=parameter_binding(),
        ) as preparer:
            app = application(
                database, capture, deployment_services(database, preparer, HARNESS)
            )
            async with client_for(app) as client:
                deployment = await client.post(
                    VERSIONS,
                    json={"graph": GRAPH, "ir": graph, "resources": []},
                    headers=headers,
                )
                assert deployment.status_code == 201
                yield client, headers, preparer
        assert_settled(owner)


def assert_retryable_unavailable(response: httpx.Response) -> None:
    error = error_of(response).error
    assert (response.status_code, error.code, error.retryable) == (503, "API011", True)
    assert error.details == EmptyDetails()


async def check_trigger_expiry(
    database: Database, capture: Capture, loop: WriterCutoffLoop, stage: ExpiryStage
) -> None:
    async with trigger_client(database, capture, skeleton_ir()) as (
        client,
        headers,
        preparer,
    ):
        ledger = ConnectionLedger(database)
        expired_reads: list[tuple[int, int]] = []
        request_headers = keyed(headers, TRIGGER_KEY)
        original = None
        if stage == "replay":
            original = await client.post(
                RUNS, json={"params": {}}, headers=request_headers
            )
            assert original.status_code == 201
        before = await start_rows(database)

        def advance_at_read(frame: FrameType, event: str, value: object) -> None:
            if expired_reads:
                return
            if stage == "selection":
                matched = (
                    event == "call" and frame.f_code is select_manual_start.__code__
                )
            elif stage == "replay":
                matched = (
                    event == "return"
                    and frame.f_code is read_manual_start_candidate.__code__
                    and isinstance(value, ManualStartCandidate)
                )
            else:
                matched = (
                    event == "return"
                    and frame.f_code.co_name == "_acquire"
                    and frame.f_globals.get("__name__")
                    == acquire_manual_start.__module__
                    and isinstance(value, SelectedStartVersion)
                )
            if not matched:
                return
            deadline_frame = frame if stage == "selection" else frame.f_back
            assert deadline_frame is not None
            deadline = deadline_frame.f_locals["deadline"]
            assert type(deadline) is float
            expired_reads.append((ledger.checkouts, ledger.outstanding))
            loop.advance_to(deadline)

        original_profile = sys.getprofile()
        sys.setprofile(advance_at_read)
        try:
            expired = await client.post(
                RUNS, json={"params": {}}, headers=request_headers
            )
        finally:
            sys.setprofile(original_profile)
        after_checkouts = ledger.checkouts
        released = (
            not preparer.busy and ledger.outstanding == database.units_in_flight() == 0
        )
        after = await start_rows(database)
        retry = await client.post(RUNS, json={"params": {}}, headers=request_headers)
        replay = await client.post(RUNS, json={"params": {}}, headers=request_headers)

    [(checkouts, outstanding)] = expired_reads
    assert checkouts == after_checkouts
    assert outstanding == (0 if stage == "selection" else 1)
    assert released
    assert before == after
    assert_retryable_unavailable(expired)
    assert (retry.status_code, replay.status_code, replay.json()) == (
        201 if original is None else 200,
        200,
        retry.json(),
    )
    if original is not None:
        assert replay.json() == original.json()
    records = capture.finish()
    assert any(
        record["event"] == "api.request.completed"
        and record["status"] == 503
        and record["code"] == "API011"
        for record in records
    )
    assert TRIGGER_KEY not in expired.text
    assert all(TRIGGER_KEY not in repr(record) for record in records)


async def expiry_on_database(
    settings: DatabaseSettings,
    capture: Capture,
    loop: WriterCutoffLoop,
    stage: ExpiryStage,
) -> None:
    database = Database(settings)
    try:
        await check_trigger_expiry(database, capture, loop, stage)
    finally:
        await database.close()


@pytest.mark.parametrize("stage", ["selection", "replay", "source"])
def test_trigger_snapshot_expiry_refuses_without_effect(
    database_settings: DatabaseSettings, api_capture: Capture, stage: ExpiryStage
) -> None:
    loop = WriterCutoffLoop()
    with asyncio.Runner(loop_factory=lambda: loop) as runner:
        runner.run(expiry_on_database(database_settings, api_capture, loop, stage))


@pytest.mark.asyncio
async def test_trigger_accepts_and_replays_large_published_graph(
    database: Database, api_capture: Capture
) -> None:
    async with trigger_client(database, api_capture, with_prompt("x" * 700_000)) as (
        client,
        headers,
        _,
    ):
        request_headers = keyed(headers, TRIGGER_KEY)
        first = await client.post(RUNS, json={"params": {}}, headers=request_headers)
        before = await start_rows(database)
        replay = await client.post(RUNS, json={"params": {}}, headers=request_headers)
        after = await start_rows(database)

    assert (first.status_code, replay.status_code, replay.json()) == (
        201,
        200,
        first.json(),
    )
    assert before == after
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_trigger_native_source_failure_keeps_internal_disposition(
    database: Database, api_capture: Capture
) -> None:
    async with trigger_client(database, api_capture, skeleton_ir()) as (
        client,
        headers,
        preparer,
    ):
        request_headers = keyed(headers, TRIGGER_KEY)
        before = await start_rows(database)
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                "ALTER TABLE graph_version_resource_owner "
                "RENAME TO private_trigger_owner_marker"
            )
        ledger = ConnectionLedger(database)

        refused = await client.post(RUNS, json={"params": {}}, headers=request_headers)
        released = (
            not preparer.busy and ledger.outstanding == database.units_in_flight() == 0
        )
        after = await start_rows(database)
        async with database.transaction() as writer:
            await writer.exec_driver_sql(
                "ALTER TABLE private_trigger_owner_marker "
                "RENAME TO graph_version_resource_owner"
            )
        retry = await client.post(RUNS, json={"params": {}}, headers=request_headers)

    error = error_of(refused).error
    assert (refused.status_code, error.code, error.retryable) == (500, "API010", False)
    assert error.details == EmptyDetails()
    assert released
    assert before == after
    assert retry.status_code == 201
    diagnostics = repr(api_capture.finish())
    for private in (
        TRIGGER_KEY,
        "graph_version_resource_owner",
        "private_trigger_owner_marker",
    ):
        assert private not in refused.text
        assert private not in diagnostics


class TriggerDigestBarrier:
    def __init__(self, loop: asyncio.AbstractEventLoop, size: int) -> None:
        self.loop: asyncio.AbstractEventLoop = loop
        self.permits: tuple[threading.Event, ...] = tuple(
            threading.Event() for _ in range(size)
        )
        self.armed: threading.Event = threading.Event()
        self.arrivals: asyncio.Queue[int] = asyncio.Queue()
        self._lock: Lock = Lock()
        self._next: int = 0

    def observe(self, frame: FrameType, event: str, _: object) -> None:
        if not (
            self.armed.is_set()
            and event == "call"
            and frame.f_code is prepare_manual_start_request.__code__
        ):
            return
        with self._lock:
            index = self._next
            self._next += 1
        self.loop.call_soon_threadsafe(self.arrivals.put_nowait, index)
        if not self.permits[index].wait(CONDITION_DEADLINE_SECONDS):
            raise TimeoutError("trigger digest remained blocked")

    async def wait_arrivals(self, count: int) -> None:
        for _ in range(count):
            await asyncio.wait_for(self.arrivals.get(), CONDITION_DEADLINE_SECONDS)

    def release_all(self) -> None:
        self.armed.clear()
        for permit in self.permits:
            permit.set()


async def check_selection_capacity(
    database: Database, capture: Capture, digests: TriggerDigestBarrier
) -> None:
    capacity = database.snapshot_capacity
    async with trigger_client(database, capture, skeleton_ir()) as (client, headers, _):
        saved_headers = keyed(headers, TRIGGER_KEY)
        fresh_headers = keyed(headers, "separate-fresh-trigger-key")
        saved = await client.post(RUNS, json={"params": {}}, headers=saved_headers)
        assert saved.status_code == 201
        before = await start_rows(database)
        ledger = ConnectionLedger(database)
        release_sql, rollback_started, finish_rollback = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        active: dict[object, Connection] = {}
        queued: set[object] = set()
        queue_full = asyncio.Event()
        requests: list[asyncio.Task[httpx.Response]] = []
        cancelled_connection: Connection | None = None

        def observe_waiter(frame: FrameType, profile_event: str, _: object) -> None:
            if (
                profile_event == "call"
                and frame.f_code.co_name == "_wait_for_capacity"
                and frame.f_globals.get("__name__") == "kora.db.connection"
            ):
                task = asyncio.current_task()
                assert task is not None
                queued.add(task)
                if len(queued) == capacity:
                    queue_full.set()

        def pause_receipt(
            connection: Connection, _: object, statement: str, *args: object
        ) -> None:
            if statement.startswith("SELECT inbound_event.start_outcome"):
                task = asyncio.current_task()
                assert task is not None
                active[task] = connection
                await_(release_sql.wait())

        def pause_cancelled_rollback(connection: Connection) -> None:
            if connection is cancelled_connection:
                rollback_started.set()
                await_(finish_rollback.wait())

        def request(request_headers: dict[str, str]) -> asyncio.Task[httpx.Response]:
            task = asyncio.create_task(
                client.post(RUNS, json={"params": {}}, headers=request_headers)
            )
            requests.append(task)
            return task

        engine = database.reader_engine.sync_engine
        event.listen(engine, "before_cursor_execute", pause_receipt)
        event.listen(engine, "rollback", pause_cancelled_rollback)
        try:
            digests.armed.set()
            blockers = [request(saved_headers) for _ in range(capacity)]
            await digests.wait_arrivals(capacity)
            overflow_fresh = request(fresh_headers)
            await digests.wait_arrivals(1)
            overflow_replay = request(saved_headers)
            await digests.wait_arrivals(1)

            async with AsyncExitStack() as pool_holders:
                for _ in range(capacity):
                    await pool_holders.enter_async_context(database.read_transaction())
                before_wait = ledger.checkouts
                original_profile = sys.getprofile()
                sys.setprofile(observe_waiter)
                observed_queue = asyncio.create_task(queue_full.wait())
                try:
                    for permit in digests.permits[:capacity]:
                        permit.set()
                    finished, _ = await asyncio.wait(
                        (observed_queue, *blockers),
                        timeout=CONDITION_DEADLINE_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    early_statuses = [
                        task.result().status_code
                        for task in blockers
                        if task in finished
                    ]
                    assert observed_queue in finished, (len(queued), early_statuses)
                finally:
                    observed_queue.cancel()
                    await asyncio.gather(observed_queue, return_exceptions=True)
                    sys.setprofile(original_profile)
                digests.permits[capacity].set()
                fresh_refusal = await asyncio.wait_for(
                    overflow_fresh, CONDITION_DEADLINE_SECONDS
                )
                refused_while_queued = not active and ledger.checkouts == before_wait

            await until(lambda: len(active) == capacity)
            checkouts = ledger.checkouts

            cancelled = blockers[0]
            cancelled_connection = active[cancelled]
            cancelled.cancel("ordinary trigger selection cancelled")
            await asyncio.wait_for(rollback_started.wait(), CONDITION_DEADLINE_SECONDS)
            outstanding_during_rollback = ledger.outstanding
            digests.permits[capacity + 1].set()
            replay_refusal = await asyncio.wait_for(
                overflow_replay, CONDITION_DEADLINE_SECONDS
            )
            refused_without_checkout = ledger.checkouts == checkouts
        finally:
            digests.release_all()
            release_sql.set()
            finish_rollback.set()
            settled = await asyncio.wait_for(
                asyncio.gather(*requests, return_exceptions=True),
                CONDITION_DEADLINE_SECONDS,
            )
            event.remove(engine, "before_cursor_execute", pause_receipt)
            event.remove(engine, "rollback", pause_cancelled_rollback)

        released = ledger.outstanding == database.units_in_flight() == 0
        after = await start_rows(database)
        replay = await client.post(RUNS, json={"params": {}}, headers=saved_headers)
        fresh_retry = await client.post(
            RUNS, json={"params": {}}, headers=fresh_headers
        )

    assert_retryable_unavailable(fresh_refusal)
    assert_retryable_unavailable(replay_refusal)
    assert isinstance(settled[0], asyncio.CancelledError)
    for response in settled[1:capacity]:
        assert isinstance(response, httpx.Response)
        assert (response.status_code, response.json()) == (200, saved.json())
    assert len(active) == outstanding_during_rollback == capacity
    assert queued == set(blockers)
    assert refused_while_queued
    assert refused_without_checkout
    assert released
    assert before == after
    assert (replay.status_code, replay.json(), fresh_retry.status_code) == (
        200,
        saved.json(),
        201,
    )


async def capacity_on_database(settings: DatabaseSettings, capture: Capture) -> None:
    database = Database(settings)
    loop = asyncio.get_running_loop()
    size = database.snapshot_capacity + 2
    digests = TriggerDigestBarrier(loop, size)
    previous = threading.getprofile()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=size + 1))
    threading.setprofile(digests.observe)
    try:
        await check_selection_capacity(database, capture, digests)
    finally:
        threading.setprofile(previous)
        await database.close()


def test_trigger_selection_capacity_refuses_new_start_and_saved_replay(
    database_settings: DatabaseSettings, api_capture: Capture
) -> None:
    asyncio.run(capacity_on_database(database_settings, api_capture))

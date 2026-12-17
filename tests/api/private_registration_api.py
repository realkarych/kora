import asyncio
import json
import math
import os
import select
import socket
import sys
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from contextvars import Context
from datetime import datetime, timedelta
from pathlib import Path
from threading import get_ident
from typing import Literal, Protocol, TypeVar, runtime_checkable

from sqlalchemy import delete, update
from sqlalchemy import event as sql_event
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.util.concurrency import await_
from starlette.types import Message, Receive, Scope, Send
from uvicorn.protocols.http.h11_impl import H11Protocol

from kora.api.application import create_application
from kora.api.exchange import COMPONENT
from kora.api.routes import RouteName
from kora.api.serving import (
    ApiServer,
    PrivateRegistrationListener,
    PrivateSettlementUnproven,
    own_server_logs,
    settle_serving,
    sqlite_schema_ready_for_serving,
)
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.db.connection import Database, DatabaseSnapshotRejected
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    api_token,
    worker,
    worker_execution_domain,
    worker_incarnation,
)
from kora.db.tokens import REVOKED
from kora.observability import Level, LoggingSettings, configure_process
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.protocols.identity_records import ProcessIdentity
from kora.runner.channels import ChannelError
from kora.runner.filesystem import FilesystemError
from kora.runner.native_io import NativeExecutor, NativeIOUnresolved
from kora.runner.peers import PeerRefused
from kora.standalone.private_registration import control_channel, registration_listener
from kora.standalone.private_worker_unix import CLOCK, STARTUP_NS

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.api.private_registration_support import (
    LAUNCHER_ENTRY,
    OWNER,
    ROLE,
    publish,
    record,
)
from tests.api.test_worker_registration import registry_state
from tests.client.private_worker_unix_child import receive_line
from tests.db.closing import (
    CONDITION_DEADLINE_SECONDS,
    ConnectionLedger,
    WriterCutoffLoop,
    until,
)
from tests.db.seed import START
from tests.plugins.authentication.support import AuthorityClock, seed_case
from tests.support.databases import sqlite_settings


class ContendedLock(asyncio.Lock):
    def __init__(self) -> None:
        super().__init__()
        self.contending = asyncio.Event()

    async def acquire(self) -> Literal[True]:
        if self.locked():
            self.contending.set()
        return await super().acquire()


def encode_value(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError("unexpected fixture row value")


class ServingDatabase(Database):
    def __init__(self, db_path: Path) -> None:
        super().__init__(sqlite_settings(db_path), observe_sqlite_serving=True)
        self._writer_lock = ContendedLock()
        self.ledger = ConnectionLedger(self)
        self.closing_checks: tuple[int, int] | None = None
        self.sql: Counter[str] = Counter()
        self.barrier_started = asyncio.Event()
        self.barrier_release = asyncio.Event()
        self.entry_statement: str | None = None
        self.entry_started = asyncio.Event()
        self.entry_release = asyncio.Event()
        self.registration_settled = asyncio.Event()
        for engine in {self.writer_engine, self.reader_engine}:
            sql_event.listen(
                engine.sync_engine, "before_cursor_execute", self.capture_sql
            )
        sql_event.listen(self.writer_engine.sync_engine, "begin", self.writer_began)
        sql_event.listen(self.writer_engine.sync_engine, "commit", self.commit)
        sql_event.listen(
            self.writer_engine.sync_engine, "checkout", self.writer_checked_out
        )
        sql_event.listen(
            self.reader_engine.sync_engine, "checkout", self.reader_checked_out
        )

    def writer_began(self, connection: object) -> None:
        self.park_entry("writer")

    def park_entry(self, name: str) -> None:
        if name != self.entry_statement:
            return
        self.entry_statement = None
        self.entry_started.set()
        await_(self.entry_release.wait())

    def commit(self, connection: object) -> None:
        self.sql["COMMIT"] += 1

    def writer_checked_out(self, *event: object) -> None:
        self.sql["WRITER_CHECKOUT"] += 1

    def reader_checked_out(self, connection: object, *record: object) -> None:
        from sqlalchemy.dialects.sqlite.aiosqlite import AsyncAdapt_aiosqlite_connection

        assert isinstance(connection, AsyncAdapt_aiosqlite_connection)
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA query_only")
            assert cursor.fetchone() == (1,)
        finally:
            cursor.close()
        self.sql["PROTECTED_READER"] += 1

    async def contending(self) -> None:
        assert isinstance(self._writer_lock, ContendedLock)
        await self._writer_lock.contending.wait()

    def capture_sql(
        self, connection: object, cursor: object, statement: str, *rest: object
    ) -> None:
        self.park_entry(statement)
        words = statement.split()
        if words:
            self.sql[words[0].upper()] += 1
        if statement == "PRAGMA query_only=ON":
            self.sql["QUERY_ONLY"] += 1

    async def reserve(self) -> None:
        async with self.transaction():
            self.barrier_started.set()
            await self.barrier_release.wait()

    def require_sqlite_checkout_settled(self, loan: AsyncConnection | None) -> None:
        super().require_sqlite_checkout_settled(loan)
        self.registration_settled.set()

    async def close_sqlite_serving(self, deadline_seconds: float = 5.0) -> None:
        self.closing_checks = self.ledger.outstanding, self.ledger.closed
        await super().close_sqlite_serving(deadline_seconds)

    def report(self) -> dict[str, object]:
        return {
            "opened": self.ledger.opened,
            "closed": self.ledger.closed,
            "checkout": self.ledger.checkouts,
            "outstanding": self.ledger.outstanding,
            "sql": dict(self.sql),
            "closing": self.closing_checks,
            "closed_while_checked_out": self.ledger.closed_while_checked_out,
        }


class FixtureDrainFailure(RuntimeError):
    pass


NativeResult = TypeVar("NativeResult")


class ObservedNativeExecutor(NativeExecutor):
    def __init__(self) -> None:
        super().__init__(1, 1)
        self.requests: int = 0

    async def run_nowait(
        self,
        function: Callable[[], NativeResult],
        on_cancel: Callable[[NativeResult], None] | None = None,
        *,
        after_uncertain_submission: Callable[[], None] | None = None,
    ) -> NativeResult:
        self.requests += 1
        return await super().run_nowait(
            function,
            on_cancel,
            after_uncertain_submission=after_uncertain_submission,
        )


class WitnessServer(ApiServer):
    fail_drain: bool
    drain_failed: asyncio.Event

    async def drain(self) -> None:
        if self.fail_drain and not self.drain_failed.is_set():
            self.should_exit = True
            self._publish_drain_start()
            await self.seal_connections()
            self.drain_failed.set()
            raise FixtureDrainFailure
        await super().drain()

    async def wait_for_drain(self, *, fail: bool) -> None:
        await self._drain_started.wait()
        if fail:
            await self.drain_failed.wait()


class Checkpoints:
    def __init__(self) -> None:
        self.holds: dict[str, asyncio.Event] = {}
        self.seen: Counter[str] = Counter()
        self.arrivals: dict[str, asyncio.Event] = {}

    async def __call__(self, name: str) -> None:
        self.seen[name] += 1
        if name in self.arrivals:
            self.arrivals.pop(name).set()
        if name in self.holds:
            await self.holds[name].wait()

    async def wait(self, name: str) -> None:
        if not self.seen[name]:
            await self.arrivals.setdefault(name, asyncio.Event()).wait()


class GateClock(AuthorityClock):
    def __init__(self) -> None:
        super().__init__()
        self._thread = get_ident()
        self._pending: tuple[asyncio.Task[object], Callable[[], bool]] | None = None

    def arm(self, fenced: Callable[[], bool]) -> None:
        owner = asyncio.current_task()
        assert owner is not None
        assert self._pending is None
        self._pending = owner, fenced

    def now(self) -> datetime:
        pending = self._pending
        if (
            pending is not None
            and get_ident() == self._thread
            and asyncio.current_task() is pending[0]
        ):
            self._pending = None
            fenced = pending[1]
            publish(kind="authority_checked", fenced=fenced())
            readable, _, _ = select.select([0], [], [], 5)
            assert readable == [0]
            assert os.read(0, 64) == b"release\n"
            publish(kind="authority_released", fenced=fenced())
        return super().now()


def observe_writer_authority(
    database: Database, clock: GateClock, fenced: Callable[[], bool]
) -> None:
    def observe(
        connection: object, cursor: object, statement: str, *arguments: object
    ) -> None:
        if statement.startswith("SELECT ") and "WHERE api_token.digest =" in statement:
            clock.arm(fenced)

    sql_event.listen(
        database.writer_engine.sync_engine, "after_cursor_execute", observe
    )


@runtime_checkable
class AbortableProtocol(Protocol):
    def abort(self) -> None: ...


class FragmentClock(WriterCutoffLoop):
    def __init__(self) -> None:
        super().__init__()
        self.origin: float | None = None
        self._held: float | None = None
        self._schedules: list[
            tuple[Callable[..., object], tuple[object, ...], asyncio.TimerHandle]
        ] = []

    def freeze(self) -> float:
        assert self._held is None
        origin = float(math.ceil(super().time()))
        self.origin = self._held = origin
        return origin

    def time(self) -> float:
        return super().time() if self._held is None else self._held

    def advance_to(self, deadline: float) -> None:
        if self._held is None:
            super().advance_to(deadline)
        else:
            self._held = max(self._held, deadline)

    def resume(self) -> None:
        held = self._held
        if held is not None:
            self._held = self.origin = None
            self._schedules.clear()
            super().advance_to(held)

    def call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: Context | None = None,
    ) -> asyncio.TimerHandle:
        handle = super().call_at(when, callback, *args, context=context)
        if self.origin is not None:
            self._schedules.append((callback, args, handle))
        return handle

    def scheduled(
        self, owner: Callable[..., object], *arguments: object
    ) -> tuple[float, ...]:
        return tuple(
            handle.when()
            for callback, args, handle in self._schedules
            if callback == owner and args == arguments and not handle.cancelled()
        )


async def observe_fragment(condition: Callable[[], bool]) -> None:
    bound = CLOCK.monotonic_ns() + int(CONDITION_DEADLINE_SECONDS * 1e9)
    await until(lambda: condition() or CLOCK.monotonic_ns() >= bound)
    assert condition()


async def timed_fragment(
    private: PrivateRegistrationListener,
    observed: Checkpoints,
    stage: str,
) -> float:
    await observe_fragment(
        lambda: private.exchange is not None and private.exchange.transport is not None
    )
    exchange = private.exchange
    assert exchange is not None
    transport = exchange.transport
    assert transport is not None
    protocol = transport.get_protocol()
    assert isinstance(protocol, H11Protocol)
    fragment = b"POST /api/v1/workers"
    if stage == "headers_later":
        fragment += b" HTTP/1.1"
    if stage.startswith("headers"):
        await observe_fragment(lambda: protocol.conn.trailing_data[0] == fragment)
    else:
        expected = 2 if stage == "body_first" else 3
        await observe_fragment(lambda: observed.seen["asgi_receive"] >= expected)
    assert private.exchange is exchange
    assert not transport.is_closing()
    loop = asyncio.get_running_loop()
    assert isinstance(loop, FragmentClock)
    origin = loop.origin
    assert origin is not None
    assert exchange.deadline == origin + 15
    assert loop.scheduled(private.expire_unparsed, protocol) == (origin + 5,)
    assert isinstance(protocol, AbortableProtocol)
    assert loop.scheduled(protocol.abort) == (origin + 15,)
    cutoff = origin + (5 if stage.startswith("headers") else 15)
    if stage.endswith("first"):
        loop.advance_to(cutoff - 2)
        return exchange.deadline
    marker = loop.create_future()
    ordered = math.nextafter(cutoff, math.inf)
    loop.call_at(ordered, marker.set_result, None)
    loop.advance_to(ordered)
    await marker
    assert transport.is_closing()
    loop.resume()
    return exchange.deadline


async def run(
    api_descriptor: int, root: Path, database_path: Path, variant: str
) -> None:
    os.set_blocking(0, False)
    database = ServingDatabase(database_path)
    clock = GateClock()
    diagnostics = configure_process(
        COMPONENT,
        LoggingSettings(level=Level.DEBUG, queue_records=128, queue_bytes=262_144),
        "private-registration-api",
        clock.now,
    )
    private_started = False
    with (
        closing(control_channel(socket.socket(fileno=api_descriptor))) as control,
        own_server_logs(),
    ):
        try:
            assert await sqlite_schema_ready_for_serving(database)
            before = await registry_state(database)
            assert all(
                not before[table.name]
                for table in (worker, worker_execution_domain, worker_incarnation)
            )
            enrolled = await seed_case(
                database,
                "original-registration",
                "service",
                START + timedelta(minutes=1),
            )
            alternate = await seed_case(
                database,
                "alternate-registration",
                "service",
                START + timedelta(minutes=1),
            )
            await seed_case(database, "personal-registration")
            async with database.transaction() as connection:
                await connection.execute(
                    update(api_token)
                    .where(api_token.c.id == alternate.principal.token_id)
                    .values(owner=OWNER)
                )
            publish(kind="seeded", token=enrolled.principal.token_id)
            startup = await record(0)
            launcher = ProcessIdentity.model_validate(startup["launcher"])
            inherited = startup["descriptor"]
            assert type(inherited) is int
            launcher_argv = (
                sys.executable,
                "-I",
                str(LAUNCHER_ENTRY),
                str(inherited),
                str(root / "worker"),
                variant,
            )
            phases = Checkpoints()
            native = ObservedNativeExecutor()
            log = diagnostics.logger(COMPONENT)
            cutoff = CLOCK.monotonic_ns() + STARTUP_NS
            async with registration_listener(
                root / "api",
                control,
                launcher,
                launcher_argv,
                ROLE.argv,
                cutoff,
                phases,
                native,
            ) as private:
                private_started = True
                if variant == "authority_kernel":
                    observe_writer_authority(
                        database, clock, lambda: private.registration.fenced
                    )
                app = create_application(
                    StaticTokenAuthenticator({}, database),
                    diagnostics,
                    clock,
                    IdentifierGenerator(clock.now).new,
                    worker_registration=WorkerRegistrationRoute(
                        database,
                        {
                            "local": LocalRuntimeConfiguration(
                                state_root=None
                            ).capabilities()
                        },
                        clock,
                        diagnostics,
                        private=private.registration,
                    ),
                )

                async def observed(scope: Scope, receive: Receive, send: Send) -> None:
                    if scope["type"] == "lifespan":
                        await app(scope, receive, send)
                        assert database.closing_checks is None
                        phases.seen["lifespan_shutdown"] += 1
                        return

                    async def read() -> Message:
                        if (
                            scope["type"] == "http"
                            and scope.get("path") == RouteName.WORKERS
                            and scope.get("method") == "POST"
                        ):
                            phases.seen["asgi_receive"] += 1
                        return await receive()

                    await app(scope, read, send)

                server = WitnessServer(observed, 0, log, private_registration=private)
                server.fail_drain = variant == "drain_error"
                server.drain_failed = asyncio.Event()
                server.config.load()
                server.lifespan = server.config.lifespan_class(server.config)
                shutdown: asyncio.Task[bool] | None = None
                barrier: asyncio.Task[None] | None = None
                try:
                    await server.startup()
                    assert server.started
                    serving = tuple(
                        item for tcp in server.servers for item in tcp.sockets
                    )
                    (listener,) = serving
                    address = listener.getsockname()
                    match address:
                        case ("127.0.0.1", int(port)):
                            publish(kind="listening", port=port)
                        case _:
                            raise AssertionError("unexpected serving address")
                    while True:
                        command = (await receive_line(0)).decode("ascii")
                        action, _, argument = command.partition(" ")
                        if action == "hold":
                            phases.holds[argument] = asyncio.Event()
                        elif action == "release":
                            phases.holds.pop(argument).set()
                        elif action == "wait":
                            await phases.wait(argument)
                        elif action == "contending":
                            await database.contending()
                        elif action == "wait_fenced":
                            await until(lambda: private.registration.fenced)
                        elif action == "park_entry":
                            database.entry_statement = argument
                        elif action == "wait_entry":
                            await database.entry_started.wait()
                        elif action == "release_entry":
                            job = private.job
                            assert job is not None
                            assert not job.done()
                            database.registration_settled.clear()
                            database.entry_release.set()
                            async with asyncio.timeout(CONDITION_DEADLINE_SECONDS):
                                await database.registration_settled.wait()
                            task_completed = job.done()
                            await private.join()
                            publish(
                                kind=action,
                                task_completed=task_completed,
                                occupied=private.job is not None,
                                exchange_present=private.exchange is not None,
                                database=database.report(),
                            )
                            continue
                        elif action == "freeze":
                            actual_loop = asyncio.get_running_loop()
                            assert isinstance(actual_loop, FragmentClock)
                            assert private.exchange is None
                            publish(kind=action, origin=actual_loop.freeze())
                            continue
                        elif action == "fragment":
                            deadline = await timed_fragment(private, phases, argument)
                            publish(kind=action, deadline=deadline)
                            continue
                        elif action == "exchange_deadline":
                            active = private.exchange
                            active_loop = asyncio.get_running_loop()
                            assert active is not None
                            assert isinstance(active_loop, WriterCutoffLoop)
                            active_loop.advance_to(active.deadline)
                            await until(lambda active=active: active.closed)
                        elif action == "reset":
                            phases.seen.clear()
                            database.sql.clear()
                        elif action == "abort":
                            assert private.exchange is not None
                            assert private.exchange.transport is not None
                            private.exchange.transport.abort()
                        elif action == "idle":
                            await private.join()
                        elif action == "fence":
                            private.fence()
                        elif action == "block_writer":
                            barrier = asyncio.create_task(database.reserve())
                            await database.barrier_started.wait()
                        elif action == "unblock_writer":
                            assert barrier is not None
                            database.barrier_release.set()
                            await barrier
                        elif action == "revoke":
                            async with database.transaction() as connection:
                                await connection.execute(
                                    update(api_token)
                                    .where(
                                        api_token.c.id == enrolled.principal.token_id
                                    )
                                    .values(expires_at=REVOKED)
                                )
                        elif action == "expire":
                            clock.moment += timedelta(minutes=2)
                        elif action == "retire":
                            async with database.transaction() as connection:
                                await connection.execute(
                                    update(worker).values(
                                        incarnation_id="retired-fixture-incarnation"
                                    )
                                )
                        elif action == "contradict_domain":
                            async with database.transaction() as connection:
                                await connection.execute(
                                    update(worker_execution_domain).values(
                                        worker_id="other-fixture-owner"
                                    )
                                )
                        elif action == "remove_domain":
                            async with database.transaction() as connection:
                                await connection.execute(
                                    delete(worker_execution_domain)
                                )
                        elif action == "delete_receipt":
                            async with database.transaction() as connection:
                                await connection.execute(delete(worker_incarnation))
                        elif action == "state":
                            stored = await registry_state(database)
                            publish(
                                kind=action,
                                encoded=json.dumps(stored, default=encode_value),
                            )
                            continue
                        elif action == "drain":
                            assert shutdown is None
                            shutdown = asyncio.create_task(
                                settle_serving(database, server, log, None)
                            )
                            await server.wait_for_drain(fail=variant == "drain_error")
                        elif action == "finish":
                            break
                        else:
                            assert action == "stats"
                        publish(
                            kind=action,
                            drain_failed=server.drain_failed.is_set(),
                            native_requests=native.requests,
                            phases=dict(phases.seen),
                            ordinal=private.ordinal,
                            deadline=private.exchange.deadline
                            if private.exchange is not None
                            else None,
                            occupied=private.job is not None,
                            yielded_checkout=private.exchange is not None
                            and private.exchange.checkout is not None,
                            fenced=private.registration.fenced,
                            database=database.report(),
                        )
                finally:
                    fixture_loop = asyncio.get_running_loop()
                    assert isinstance(fixture_loop, FragmentClock)
                    fixture_loop.resume()
                    database.barrier_release.set()
                    database.entry_release.set()
                    for held in phases.holds.values():
                        held.set()
                    if shutdown is None:
                        shutdown = asyncio.create_task(
                            settle_serving(database, server, log, None)
                        )
                    try:
                        if not await shutdown:
                            publish(kind="drain_unfinished")
                            raise AssertionError(
                                "Private registration shutdown did not finish"
                            )
                    except FixtureDrainFailure:
                        assert variant == "drain_error"
            publish(
                kind="settled",
                database=database.report(),
                drain_error=server.drain_failed.is_set(),
                lifespan_shutdown=phases.seen["lifespan_shutdown"],
            )
        finally:
            if not private_started:
                await database.close()
            assert diagnostics.shutdown()


if __name__ == "__main__":
    try:
        with asyncio.Runner(loop_factory=FragmentClock) as runner:
            runner.run(
                run(int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
            )
    except (
        ChannelError,
        DatabaseSnapshotRejected,
        FilesystemError,
        NativeIOUnresolved,
        OSError,
        PeerRefused,
        PrivateSettlementUnproven,
        TimeoutError,
    ):
        publish(kind="refused")
        raise SystemExit(1) from None

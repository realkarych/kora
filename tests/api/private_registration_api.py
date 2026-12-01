import asyncio
import json
import os
import socket
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from sqlalchemy import delete, update
from sqlalchemy import event as sql_event
from starlette.types import Message, Receive, Scope, Send

from kora.api.application import create_application
from kora.api.exchange import COMPONENT
from kora.api.routes import RouteName
from kora.api.serving import (
    ApiServer,
    PrivateSettlementUnproven,
    own_server_logs,
    settle_serving,
    sqlite_schema_ready_for_serving,
)
from kora.api.worker_registration_route import WorkerRegistrationRoute
from kora.db.connection import Database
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
from tests.db.closing import ConnectionLedger, until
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
        for engine in {self.writer_engine, self.reader_engine}:
            sql_event.listen(
                engine.sync_engine, "before_cursor_execute", self.capture_sql
            )
        sql_event.listen(self.writer_engine.sync_engine, "commit", self.commit)
        sql_event.listen(
            self.writer_engine.sync_engine, "checkout", self.writer_checked_out
        )
        sql_event.listen(
            self.reader_engine.sync_engine, "checkout", self.reader_checked_out
        )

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
        words = statement.split()
        if words:
            self.sql[words[0].upper()] += 1
        if statement == "PRAGMA query_only=ON":
            self.sql["QUERY_ONLY"] += 1

    async def reserve(self) -> None:
        async with self.transaction():
            self.barrier_started.set()
            await self.barrier_release.wait()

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


class WitnessServer(ApiServer):
    fail_drain: bool = False

    async def wait_for_drain(self) -> None:
        await self._drain_started.wait()

    async def drain(self) -> None:
        await super().drain()
        if self.fail_drain:
            raise FixtureDrainFailure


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


async def run(
    api_descriptor: int, root: Path, database_path: Path, variant: str
) -> None:
    os.set_blocking(0, False)
    database = ServingDatabase(database_path)
    clock = AuthorityClock()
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
                enrolled.principal.token_id,
                variant,
            )
            phases = Checkpoints()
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
            ) as private:
                private_started = True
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
                            await server.wait_for_drain()
                        elif action == "finish":
                            break
                        else:
                            assert action == "stats"
                        publish(
                            kind=action,
                            phases=dict(phases.seen),
                            ordinal=private.ordinal,
                            occupied=private.job is not None,
                            fenced=private.registration.fenced,
                            database=database.report(),
                        )
                finally:
                    database.barrier_release.set()
                    for held in phases.holds.values():
                        held.set()
                    if shutdown is None:
                        shutdown = asyncio.create_task(
                            settle_serving(database, server, log, None)
                        )
                    try:
                        assert await shutdown
                    except FixtureDrainFailure:
                        assert variant == "drain_error"
                        if server.started:
                            await server.shutdown()
                        publish(
                            kind="settled", database=database.report(), drain_error=True
                        )
                        return
                    if server.started:
                        await server.shutdown()
            publish(kind="settled", database=database.report())
        finally:
            if not private_started:
                await database.close()
            assert diagnostics.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(
            run(int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
        )
    except (ChannelError, OSError, PrivateSettlementUnproven, TimeoutError):
        publish(kind="refused")
        raise SystemExit(1) from None

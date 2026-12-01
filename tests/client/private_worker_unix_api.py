import asyncio
import errno
import json
import os
import socket
import sys
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from sqlalchemy import Table, insert, select, update
from uvicorn import Config, Server

from kora.api.application import create_application
from kora.api.exchange import COMPONENT
from kora.api.serving import own_server_logs
from kora.api.worker_history_route import WorkerHistoryRoute
from kora.db.connection import Database, DatabaseSettings, parse_database_url
from kora.db.grant_history import HistoryScope
from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import (
    api_token,
    attempt,
    attempt_claim_read_admission,
    attempt_dispatcher,
    attempt_first_claim_basis,
    event,
    idempotency_record,
    node_instance,
    run,
    worker,
    worker_execution_domain,
    worker_incarnation,
)
from kora.engine.grant_history import append_grant
from kora.engine.locks import TransitionLocks
from kora.engine.worker_registration import Registration, fingerprint
from kora.models.worker_history import WorkerHistoryQuery
from kora.observability import Level, LoggingSettings, configure_process
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.identity import GrantBinding, ProcessIdentity
from kora.runner.channels import BoundedChannel, ChannelError
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.identity import NativeIdentityReader, complete_identity
from kora.standalone.private_worker_unix import (
    CLOCK,
    SOCKET_NAME,
    ApiSite,
    socket_identity,
)

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.db.seed import Seeder, fixed_randomness
from tests.engine.test_grant_history import LIMITS
from tests.plugins.authentication.support import AuthorityClock

BEARER = "private-worker-fixture-token"
WORKER_ID = "private-worker"
INCARNATION = "private-incarnation"
DOMAIN = "private-domain"
LEASE_EPOCH = 1
WORKER_BYTES = 65_536
CONTROL_BYTES = 8_192
STOP = b"stop\n"
PROJECTIONS: tuple[Table, ...] = (
    api_token,
    worker,
    worker_incarnation,
    worker_execution_domain,
    run,
    node_instance,
    attempt,
    attempt_dispatcher,
    attempt_first_claim_basis,
    attempt_claim_read_admission,
    idempotency_record,
    event,
)


def publish(record: dict[str, object]) -> None:
    encoded = json.dumps(record, separators=(",", ":")).encode("ascii") + b"\n"
    assert len(encoded) <= CONTROL_BYTES
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


@contextmanager
def bind_listener(directory: Path) -> Generator[tuple[socket.socket, ApiSite]]:
    path = directory / SOCKET_NAME
    assert path.is_absolute()
    assert len(os.fsencode(path)) <= 100
    process = NativeIdentityReader().read(os.getpid()).process
    assert process is not None
    assert complete_identity(process.identity)
    with (
        closing(DirectoryAnchor.open_path(directory)) as anchor,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        listener.bind(str(path))
        os.chmod(SOCKET_NAME, 0o600, dir_fd=anchor.descriptor)
        listener.listen(1)
        listener.setblocking(False)
        site = ApiSite(
            generation=uuid4().hex,
            api=process.identity,
            path=str(path),
            directory=anchor.identity,
            socket=socket_identity(anchor),
        )
        try:
            yield listener, site
        finally:
            listener.close()
            if socket_identity(anchor) == site.socket:
                os.unlink(SOCKET_NAME, dir_fd=anchor.descriptor)


async def seed(
    database: Database, clock: AuthorityClock
) -> tuple[str, WorkerHistoryQuery]:
    now = clock.now()
    async with database.transaction() as writer:
        seeder = Seeder.at(writer, now)
        namespace_id = await seeder.namespace()
        graph_id = await seeder.graph(namespace_id)
        version_id = await seeder.graph_version(graph_id)
        run_id = await seeder.run(namespace_id, graph_id, version_id)
        node_id = await seeder.node(run_id, "task")
        attempt_id = await seeder.attempt(node_id)
        token_id = seeder.new_id()
        await writer.execute(
            insert(api_token).values(
                id=token_id,
                digest=sha256(BEARER.encode("ascii")).hexdigest(),
                kind="service",
                owner=WORKER_ID,
                namespaces=[{"namespace_id": namespace_id, "transcripts": False}],
                approve=False,
                platform=False,
                runtime="local",
                expires_at=now + timedelta(hours=1),
                **seeder.stamps(),
            )
        )
        await writer.execute(
            insert(worker).values(
                id=WORKER_ID,
                incarnation_id=INCARNATION,
                execution_domain_id=DOMAIN,
                runtime="local",
                version="1",
                capacity=1,
                last_seen_at=now,
                token_id=token_id,
                **seeder.stamps(),
            )
        )
        history_process = ProcessIdentity(
            host_id="fixture-host",
            boot_id="fixture-boot",
            pid_namespace=None,
            pid=123,
            start_time=456,
            leads_group=True,
        )
        registration = Registration(
            WORKER_ID, INCARNATION, "local", DOMAIN, "1", 1, history_process
        )
        await writer.execute(
            insert(worker_incarnation).values(
                worker_id=WORKER_ID,
                incarnation_id=INCARNATION,
                execution_domain_id=DOMAIN,
                process=history_process.model_dump(mode="json"),
                process_key=fingerprint(history_process.identity_key()),
                request_digest=registration.digest(),
                registered_at=now,
            )
        )
        await writer.execute(
            insert(worker_execution_domain).values(
                execution_domain_id=DOMAIN, runtime="local", worker_id=WORKER_ID
            )
        )
        await writer.execute(
            update(attempt)
            .where(attempt.c.id == attempt_id)
            .values(
                worker_id=WORKER_ID,
                execution_domain_id=DOMAIN,
                lease_owner=WORKER_ID,
                lease_epoch=LEASE_EPOCH,
                lease_until=now + timedelta(minutes=10),
            )
        )
        grant = GrantBinding(
            dispatcher_id=seeder.new_id(),
            worker_id=WORKER_ID,
            incarnation_id=INCARNATION,
            execution_domain_id=DOMAIN,
            lease_epoch=LEASE_EPOCH,
            process=None,
        )
        locks = TransitionLocks(writer)
        await locks.acquire_run(run_id)
        snapshot = await append_grant(
            writer,
            locks,
            HistoryScope(namespace_id, run_id, node_id, attempt_id, DOMAIN),
            grant,
            "execute",
            now,
            LIMITS,
        )
        assert snapshot is not None
        assert snapshot.count == 1
    return attempt_id, WorkerHistoryQuery(
        lease_epoch=grant.lease_epoch,
        dispatcher_id=grant.dispatcher_id,
        snapshot_version=1,
        snapshot_upper_epoch=snapshot.upper_epoch,
        snapshot_count=snapshot.count,
        snapshot_digest=snapshot.digest,
        received_count=0,
        prefix_digest=snapshot.seed(),
    )


async def durable_projection(
    database: Database,
) -> dict[str, tuple[tuple[object, ...], ...]]:
    projection: dict[str, tuple[tuple[object, ...], ...]] = {}
    async with database.read_transaction() as reader:
        for table in PROJECTIONS:
            rows = (await reader.execute(select(table).limit(2))).all()
            assert len(rows) <= 1
            projection[table.name] = tuple(tuple(row) for row in rows)
    return projection


class ReadyServer(Server):
    def __init__(
        self, config: Config, listener: socket.socket, ready: Callable[[], None]
    ) -> None:
        super().__init__(config)
        self.listener = listener
        self.ready = ready
        self.descriptor = listener.fileno()
        self.identity = os.fstat(self.descriptor)

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        assert sockets == [self.listener]
        assert self.config.backlog == 1
        await super().startup(sockets)
        assert self.started
        assert self.listener.fileno() == self.descriptor
        assert os.fstat(self.descriptor) == self.identity
        assert len(self.servers) == 1
        assert self.servers[0].is_serving()
        self.ready()


def descriptor_closed(endpoint: socket.socket, descriptor: int) -> bool:
    try:
        os.fstat(descriptor)
    except OSError as error:
        if error.errno == errno.EBADF:
            return endpoint.fileno() == -1
        raise
    return False


async def stop_server(server: Server) -> None:
    loop = asyncio.get_running_loop()
    readable = asyncio.Event()
    loop.add_reader(0, readable.set)
    try:
        await readable.wait()
    finally:
        loop.remove_reader(0)
    assert os.read(0, len(STOP) + 1) == STOP
    server.should_exit = True


async def serve_history(directory: Path, settings: DatabaseSettings) -> None:
    clock = AuthorityClock()
    database = Database(settings)
    diagnostics = configure_process(
        COMPONENT,
        LoggingSettings(level=Level.DEBUG, queue_records=16, queue_bytes=65_536),
        "private-worker-api",
        clock.now,
    )
    try:
        attempt_id, query = await seed(database, clock)
        before = await durable_projection(database)
        app = create_application(
            StaticTokenAuthenticator({}, database),
            diagnostics,
            clock,
            IdentifierGenerator(clock.now, fixed_randomness(2)).new,
            worker_history=WorkerHistoryRoute(
                database, LIMITS, clock, worker_bytes=WORKER_BYTES, read_timeout=10
            ),
        )
        with bind_listener(directory) as (listener, site), own_server_logs():
            server = ReadyServer(
                Config(
                    app,
                    backlog=1,
                    log_config=None,
                    access_log=False,
                    http="h11",
                    lifespan="on",
                    timeout_graceful_shutdown=5,
                ),
                listener,
                lambda: publish(
                    {
                        "site": site.model_dump(mode="json"),
                        "attempt_id": attempt_id,
                        "query": query.model_dump(mode="json"),
                    }
                ),
            )
            async with asyncio.TaskGroup() as tasks:
                stop = tasks.create_task(stop_server(server))
                try:
                    await server.serve(sockets=[listener])
                finally:
                    stop.cancel()
            assert not stop.cancelled()
            closed = descriptor_closed(listener, server.descriptor)
        unchanged = before == await durable_projection(database)
    finally:
        try:
            await database.close()
        finally:
            drained = diagnostics.shutdown()
            assert drained
    publish({"unchanged": unchanged, "descriptor_closed": closed})


async def receive_connection(directory: Path) -> None:
    loop = asyncio.get_running_loop()
    with bind_listener(directory) as (listener, site):
        listener_descriptor = listener.fileno()
        publish({"site": site.model_dump(mode="json")})
        connection, _ = await loop.sock_accept(listener)
        with connection:
            connection_descriptor = connection.fileno()
            received = 0
            while chunk := await loop.sock_recv(
                connection, CONTROL_BYTES - received + 1
            ):
                received += len(chunk)
                assert received <= CONTROL_BYTES
        connection_closed = descriptor_closed(connection, connection_descriptor)
    publish(
        {
            "received": received,
            "descriptor_closed": connection_closed
            and descriptor_closed(listener, listener_descriptor),
        }
    )


async def startup_settings(value: str) -> DatabaseSettings:
    if not (1 <= len(value) <= 10 and value.isascii() and value.isdecimal()):
        raise ValueError("private API startup descriptor refused")
    descriptor = int(value)
    if descriptor < 3:
        raise ValueError("private API startup descriptor refused")
    cutoff = CLOCK.monotonic_ns() + 5_000_000_000
    with socket.socket(fileno=descriptor) as startup:
        channel = BoundedChannel(startup, CLOCK, cutoff_ns=cutoff)
        data = await channel.read_frame(cutoff, CONTROL_BYTES)
        await channel.expect_eof(cutoff)
    return parse_database_url(data.decode("utf-8"))


async def main(arguments: list[str]) -> int:
    async with asyncio.timeout(60):
        match arguments:
            case ["history", directory, descriptor]:
                try:
                    settings = await startup_settings(descriptor)
                except (ValueError, OSError, ChannelError):
                    return 65
                await serve_history(Path(directory), settings)
            case ["wrong", directory]:
                await receive_connection(Path(directory))
            case _:
                return 65
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))

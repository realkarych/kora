import asyncio
import errno
import logging
import os
import signal
import socket
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import (
    AbstractContextManager,
    AsyncExitStack,
    ExitStack,
    contextmanager,
    nullcontext,
)
from csv import Error as CsvError
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from pathlib import Path
from ssl import PROTOCOL_TLS_SERVER, SSLContext
from types import FrameType
from typing import Protocol, cast

from sqlalchemy.exc import DBAPIError
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn import Config, Server
from uvicorn._types import ASGI3Application
from uvicorn.lifespan.on import LifespanOn
from uvicorn.protocols.http.h11_impl import H11Protocol, RequestResponseCycle
from uvicorn.server import ServerState

from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.live_response import (
    ORIGINAL_LIVE_RESPONSE,
    LiveResponseOwner,
    LiveResponseRefusal,
    StaleLiveResponse,
)
from kora.api.private_registration import (
    PRIVATE_EXCHANGE,
    PrivateRegistration,
    RegistrationExchange,
)
from kora.api.serving_buffers import ConnectionSendQueues
from kora.cel_eval.binding import BindingUnavailable
from kora.db.completion import complete
from kora.db.connection import (
    DEFAULT_CLOSE_DEADLINE_SECONDS,
    CustodyUnavailable,
    Database,
    DatabaseConfigurationError,
    DatabaseSettings,
)
from kora.db.migrations import database_is_at_head
from kora.db.run_event_page_v1 import sqlite_run_event_page_available
from kora.observability import CATALOG, ComponentLogger, EventSpec, FieldKind, Level
from kora.protocols.scheduler_lifecycle import SchedulerFailure

LOOPBACK: str = "127.0.0.1"
TLS_ORIGIN_VARIABLE: str = "KORA_API_HTTPS_ORIGIN"
TLS_CERT_VARIABLE: str = "KORA_API_TLS_CERT_FILE"
TLS_KEY_VARIABLE: str = "KORA_API_TLS_KEY_FILE"
ACCEPT_PRESSURE: frozenset[int] = frozenset(
    {errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM}
)
ACCEPT_RETRY_SECONDS: float = 1.0
SERVER_LOGGERS: tuple[str, ...] = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "uvicorn.asgi",
)
BOUND: EventSpec = CATALOG.register(
    EventSpec(
        "api.serving_bound",
        COMPONENT,
        Level.INFO,
        "the API listener is open",
        {"port": FieldKind.INTEGER},
    )
)
STOPPED: EventSpec = CATALOG.register(
    EventSpec("api.serving_stopped", COMPONENT, Level.INFO, "the API owner settled", {})
)
DRAINING: EventSpec = CATALOG.register(
    EventSpec(
        "api.serving_draining",
        COMPONENT,
        Level.INFO,
        "the API is draining its owned work",
        {},
    )
)
REFUSED: EventSpec = CATALOG.register(
    EventSpec(
        "api.serving_refused",
        COMPONENT,
        Level.ERROR,
        "the API owner refused",
        {"reason": FieldKind.STRING},
    )
)


class ServingRefusal(StrEnum):
    DATABASE_CONFIGURATION = "database_configuration"
    TLS_CONFIGURATION = "tls_configuration"
    CONSOLE_CONFIGURATION = "console_configuration"
    DOMAIN_CONFIGURATION = "domain_configuration"
    WORKER_CONFIGURATION = "worker_configuration"
    SCHEDULER_CONFIGURATION = "scheduler_configuration"
    SCHEDULER_FAILED = "scheduler_failed"
    SQLITE_UNPREPARED = "sqlite_unprepared"
    POSTGRESQL_PROFILE_UNAVAILABLE = "postgresql_profile_unavailable"
    POSTGRESQL_BARRIER_UNAVAILABLE = "postgresql_barrier_unavailable"
    POSTGRESQL_ACTIVATION_UNAVAILABLE = "postgresql_activation_unavailable"
    BIND_FAILED = "bind_failed"
    STARTUP_FAILED = "startup_failed"
    DRAIN_UNFINISHED = "drain_unfinished"


class ServingScheduler(Protocol):
    async def recover(self) -> None: ...

    async def run(self) -> None: ...

    def stop(self) -> None: ...


class ServingFailure(Exception):
    def __init__(self, reason: ServingRefusal) -> None:
        self.reason = reason
        super().__init__(reason.value)


def _refuse_encrypted_key() -> str:
    raise ServingFailure(ServingRefusal.TLS_CONFIGURATION)


def read_tls_context(
    environment: Mapping[str, str], port: int, *, ordinary_sqlite: bool
) -> SSLContext | None:
    origin = environment.get(TLS_ORIGIN_VARIABLE)
    certificate = environment.get(TLS_CERT_VARIABLE)
    key = environment.get(TLS_KEY_VARIABLE)
    if origin is None and certificate is None and key is None:
        return None
    default_origin = f"https://{LOOPBACK}"
    if (
        not ordinary_sqlite
        or not 1 <= port <= 65535
        or not certificate
        or not key
        or (
            origin != f"{default_origin}:{port}"
            and (port != 443 or origin != default_origin)
        )
    ):
        raise ServingFailure(ServingRefusal.TLS_CONFIGURATION)
    try:
        if not Path(certificate).is_file() or not Path(key).is_file():
            raise ServingFailure(ServingRefusal.TLS_CONFIGURATION)
        context = SSLContext(PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key, password=_refuse_encrypted_key)
    except (OSError, ValueError):
        raise ServingFailure(ServingRefusal.TLS_CONFIGURATION) from None
    return context


class ServingSignals:
    server: Server | None
    received: int | None

    def __init__(self) -> None:
        self.server = None
        self.received = None

    def stop(self, signum: int, frame: FrameType | None) -> None:
        if self.received is None or signum == signal.SIGINT:
            self.received = signum
        if self.server is not None:
            self.server.should_exit = True

    @contextmanager
    def own(self) -> Generator[None]:
        interrupt = signal.signal(signal.SIGINT, self.stop)
        try:
            terminate = signal.signal(signal.SIGTERM, self.stop)
            try:
                yield
            finally:
                signal.signal(signal.SIGTERM, terminate)
        finally:
            signal.signal(signal.SIGINT, interrupt)


@contextmanager
def own_signal_wakeup(loop: asyncio.AbstractEventLoop) -> Generator[None]:
    with ExitStack() as cleanup:
        receiver, sender = os.pipe()
        cleanup.callback(os.close, receiver)
        cleanup.callback(os.close, sender)
        os.set_blocking(receiver, False)
        os.set_blocking(sender, False)
        loop.add_reader(receiver, os.read, receiver, 4096)
        cleanup.callback(loop.remove_reader, receiver)
        previous = signal.set_wakeup_fd(sender, warn_on_full_buffer=False)
        cleanup.callback(signal.set_wakeup_fd, previous)
        yield


@contextmanager
def own_server_logs() -> Generator[None]:
    loggers = tuple(logging.getLogger(name) for name in SERVER_LOGGERS)
    disabled = tuple(logger.disabled for logger in loggers)
    try:
        for logger in loggers:
            logger.disabled = True
        yield
    finally:
        for logger, previous in zip(loggers, disabled, strict=True):
            logger.disabled = previous


class _ServingConfig(Config):
    drain_started: asyncio.Event


@dataclass(frozen=True)
class _RequestOutput:
    protocol: "_ServingHttpConnection"
    cycle: RequestResponseCycle
    scope: Scope
    transport: asyncio.Transport

    def refusal(self) -> LiveResponseRefusal | None:
        if (
            self.cycle is not self.protocol.cycle
            or self.cycle.scope is not self.scope
            or self.transport is not self.protocol.transport
            or self.transport is not self.cycle.transport
            or self.cycle.flow is not self.protocol.flow
            or self.cycle.response_complete
        ):
            return LiveResponseRefusal.STALE
        if self.cycle.disconnected or self.transport.is_closing():
            return LiveResponseRefusal.DISCONNECTED
        return None

    def can_write(self) -> bool:
        return self.cycle.response_started and not self.cycle.flow.write_paused

    def observe(self) -> ConnectionSendQueues:
        return ConnectionSendQueues(self.transport, self.protocol)


class _ServingHttpConnection(H11Protocol):
    _released: asyncio.Event
    connected: bool = False
    _live_response: LiveResponseOwner | None

    def __init__(
        self,
        config: Config,
        server_state: ServerState,
        app_state: dict[str, object],
        _loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        super().__init__(config, server_state, app_state, _loop)
        self._application = cast("ASGIApp", self.app)
        self.app = cast("ASGI3Application", self._run_request)
        self._live_response = None

    async def _run_request(self, scope: Scope, receive: Receive, send: Send) -> None:
        cycle = self.cycle
        if (
            not isinstance(self.config, _ServingConfig)
            or type(cycle) is not RequestResponseCycle
            or scope is not cycle.scope
            or scope.get("http_version") != "1.1"
            or getattr(send, "__self__", None) is not cycle
            or getattr(send, "__func__", None) is not RequestResponseCycle.send
        ):
            await self._application(scope, receive, send)
            return
        output = _RequestOutput(self, cycle, scope, self.transport)
        owner = LiveResponseOwner(scope, send, output, self.config.drain_started)
        self._live_response = owner
        previous = ORIGINAL_LIVE_RESPONSE.set(owner)
        try:
            await self._application(scope, receive, send)
        except* StaleLiveResponse as errors:
            foreign = errors.subgroup(
                lambda error: (
                    isinstance(error, StaleLiveResponse) and error.owner is not owner
                )
            )
            if foreign is not None or not cycle.response_complete:
                raise
        finally:
            self._retire_response(owner, LiveResponseRefusal.STALE, abort=True)
            ORIGINAL_LIVE_RESPONSE.reset(previous)

    def _retire_response(
        self,
        owner: LiveResponseOwner | None,
        reason: LiveResponseRefusal,
        *,
        abort: bool = False,
    ) -> None:
        if owner is not None:
            owner.retire(reason, abort=abort)
            if owner is self._live_response:
                self._live_response = None

    def start_drain(self) -> None:
        if self._live_response is not None:
            self._live_response.retire(LiveResponseRefusal.DRAINING, abort=True)

    def on_response_complete(self) -> None:
        self._retire_response(self._live_response, LiveResponseRefusal.STALE)
        super().on_response_complete()

    def resume_writing(self) -> None:
        super().resume_writing()
        if self._live_response is not None:
            self._live_response.wake()

    def connection_made(self, transport: asyncio.Transport) -> None:
        self._released = asyncio.Event()
        self.connected = True
        super().connection_made(transport)

    def connection_lost(self, exc: Exception | None) -> None:
        self._retire_response(self._live_response, LiveResponseRefusal.DISCONNECTED)
        super().connection_lost(exc)
        self._released.set()

    async def wait_released(self) -> None:
        await self._released.wait()


class _PrivateHttpConnection(_ServingHttpConnection):
    def __init__(
        self,
        config: Config,
        server_state: ServerState,
        app_state: dict[str, object],
        exchange: RegistrationExchange,
    ) -> None:
        super().__init__(config, server_state, app_state)
        self.exchange = exchange
        self.request: asyncio.Task[None] | None = None
        self._released = asyncio.Event()

    def connection_made(self, transport: asyncio.Transport) -> None:
        self.exchange.transport = transport
        transport.pause_reading()
        if not self.exchange.live():
            transport.abort()

    def adopt(self) -> None:
        transport = self.exchange.transport
        if transport is not None and self.exchange.live():
            super().connection_made(transport)
            transport.resume_reading()
        else:
            self.abort()

    def abort(self) -> None:
        self.exchange.fence()
        if self.exchange.transport is not None:
            self.exchange.transport.abort()

    async def _run_request(self, scope: Scope, receive: Receive, send: Send) -> None:
        cycle = self.cycle
        if (
            self.request is not None
            or type(cycle) is not RequestResponseCycle
            or cycle.scope is not scope
            or scope.get("http_version") != "1.1"
            or cycle.transport is not self.exchange.transport
            or not self.exchange.live()
            or asyncio.get_running_loop().time() >= self.exchange.deadline - 10
        ):
            self.abort()
            return
        cycle.keep_alive = False
        self.request = asyncio.current_task()
        context = PRIVATE_EXCHANGE.set(self.exchange)
        try:
            await self.exchange.owner.phase("parser")
            await self._application(scope, receive, send)
        finally:
            PRIVATE_EXCHANGE.reset(context)

    def on_response_complete(self) -> None:
        self.transport.close()

    def connection_lost(self, exc: Exception | None) -> None:
        self.exchange.fence()
        if self.connected:
            super().connection_lost(exc)
        else:
            self._released.set()


class PrivateSettlementUnproven(RuntimeError):
    pass


@dataclass(eq=False, repr=False)
class PrivateRegistrationListener:
    endpoint: socket.socket
    registration: PrivateRegistration
    stamp: Callable[[], int]
    attest: Callable[[socket.socket, int], Awaitable[bool]]
    check_site: Callable[[], None]
    listening: Callable[[], Awaitable[None]]
    loop: asyncio.AbstractEventLoop = field(
        init=False, default_factory=asyncio.get_running_loop
    )
    exchange: RegistrationExchange | None = field(init=False, default=None)
    job: asyncio.Task[None] | None = field(init=False, default=None)
    ordinal: int = field(init=False, default=0)

    async def start(
        self, make: Callable[[RegistrationExchange], _PrivateHttpConnection]
    ) -> None:
        if not self.registration.fenced:
            self.check_site()
            self.endpoint.listen(1)
            self.endpoint.setblocking(False)
            self.loop.add_reader(self.endpoint.fileno(), self.accept, make)
            await self.listening()

    def fence(self) -> None:
        self.registration.fenced = True
        if self.endpoint.fileno() >= 0:
            self.loop.remove_reader(self.endpoint.fileno())
            self.endpoint.close()
        if self.exchange is not None:
            self.exchange.fence()
            if self.exchange.transport is not None:
                self.exchange.transport.abort()

    def accept(
        self, make: Callable[[RegistrationExchange], _PrivateHttpConnection]
    ) -> None:
        accepted = self.loop.time()
        try:
            stamp = self.stamp() if self.job is None else 0
            endpoint, _ = self.endpoint.accept()
        except (BlockingIOError, InterruptedError, ConnectionAbortedError):
            return
        except OSError:
            self.fence()
            return
        if self.job is not None or self.registration.fenced:
            endpoint.close()
            return
        with ExitStack() as cleanup:
            cleanup.callback(endpoint.close)
            self.ordinal += 1
            exchange = RegistrationExchange(
                self.registration, self.ordinal, accepted + 15
            )
            self.exchange = exchange
            self.job = self.loop.create_task(
                self.serve_and_release(endpoint, stamp, make(exchange))
            )
            self.job.add_done_callback(self.fence_on_failure)
            cleanup.pop_all()

    def fence_on_failure(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() or task.exception() is not None:
            self.fence()

    async def serve_and_release(
        self, endpoint: socket.socket, stamp: int, protocol: _PrivateHttpConnection
    ) -> None:
        await self.serve(endpoint, stamp, protocol)
        self.exchange = None
        self.job = None

    async def serve(
        self, endpoint: socket.socket, stamp: int, protocol: _PrivateHttpConnection
    ) -> None:
        exchange = protocol.exchange
        unresolved = False
        try:
            try:
                async with asyncio.timeout_at(exchange.deadline - 10):
                    if (
                        not await self.attest(endpoint, stamp)
                        or not await self.registration.observe(
                            exchange.ordinal, "peer", exchange.deadline - 10
                        )
                        or not exchange.live()
                    ):
                        await self.registration.phase("peer_refused")
                        return
                    await complete(
                        self.loop.connect_accepted_socket(lambda: protocol, endpoint)
                    )
            except (OSError, TimeoutError):
                protocol.abort()
            else:
                protocol.adopt()
            if exchange.transport is None:
                return
            timeout = self.loop.call_at(exchange.deadline, protocol.abort)
            pre_header = self.loop.call_at(
                exchange.deadline - 10, self.expire_unparsed, protocol
            )
            try:
                await protocol.wait_released()
                if protocol.request is not None:
                    await complete(protocol.request)
            finally:
                timeout.cancel()
                pre_header.cancel()
        except PrivateSettlementUnproven:
            unresolved = True
            raise
        finally:
            if not unresolved:
                endpoint.close()
        if exchange.database is not None:
            exchange.database.require_sqlite_checkout_settled(exchange.checkout)

    @staticmethod
    def expire_unparsed(protocol: _PrivateHttpConnection) -> None:
        if protocol.request is None:
            protocol.abort()

    async def join(self) -> None:
        if self.job is not None:
            await complete(self.job)


class _TlsListener:
    failed: bool
    _listener: socket.socket | None
    _accept_retry: asyncio.TimerHandle | None
    _handshakes: dict[asyncio.Task[None], tuple[socket.socket, _ServingHttpConnection]]

    def __init__(
        self,
        context: SSLContext,
        make_protocol: Callable[[], _ServingHttpConnection],
        stop: Callable[[], None],
    ) -> None:
        self._loop = asyncio.get_running_loop()
        self._context = context
        self._make_protocol = make_protocol
        self._stop = stop
        self._listener = None
        self._accept_retry = None
        self._handshakes = {}
        self.failed = False

    def bind(self, port: int, backlog: int) -> object:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener = listener
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((LOOPBACK, port))
        listener.listen(backlog)
        listener.setblocking(False)
        self._loop.add_reader(listener.fileno(), self._accept, listener)
        return listener.getsockname()

    def _retry_accept(self, listener: socket.socket) -> None:
        self._accept_retry = None
        try:
            self._loop.add_reader(listener.fileno(), self._accept, listener)
        except OSError:
            self._fail()

    def _close_listener(self) -> None:
        if self._accept_retry is not None:
            self._accept_retry.cancel()
            self._accept_retry = None
        if self._listener is not None:
            self._loop.remove_reader(self._listener.fileno())
            self._listener.close()
            self._listener = None

    def _fail(self) -> None:
        self.failed = True
        self._close_listener()
        self._stop()

    def _accept(self, listener: socket.socket) -> None:
        try:
            connection, _ = listener.accept()
        except (BlockingIOError, InterruptedError, ConnectionAbortedError):
            return
        except OSError as error:
            if error.errno in ACCEPT_PRESSURE:
                self._loop.remove_reader(listener.fileno())
                self._accept_retry = self._loop.call_later(
                    ACCEPT_RETRY_SECONDS, self._retry_accept, listener
                )
            else:
                self._fail()
            return
        with ExitStack() as cleanup:
            cleanup.callback(connection.close)
            protocol = self._make_protocol()
            task = self._loop.create_task(self._negotiate(connection, protocol))
            self._handshakes[task] = (connection, protocol)
            task.add_done_callback(self._finish_handshake)
            cleanup.pop_all()

    async def _negotiate(
        self, connection: socket.socket, protocol: _ServingHttpConnection
    ) -> None:
        try:
            await self._loop.connect_accepted_socket(
                lambda: protocol,
                connection,
                ssl=self._context,
                ssl_shutdown_timeout=DEFAULT_CLOSE_DEADLINE_SECONDS,
            )
        except OSError:
            return

    def _finish_handshake(self, task: asyncio.Task[None]) -> None:
        connection, protocol = self._handshakes.pop(task)
        if not protocol.connected:
            connection.close()
        if not task.cancelled() and task.exception() is not None:
            self._fail()

    async def seal(self) -> None:
        self._close_listener()
        handshakes = tuple(self._handshakes)
        for task, (_, protocol) in self._handshakes.items():
            if not protocol.connected:
                task.cancel()
        if handshakes:
            await asyncio.wait(handshakes)


class _StoppedBeforeBind(Exception):
    pass


class _WorkerLifespan(LifespanOn):
    def __init__(
        self,
        config: Config,
        *,
        stopped: Callable[[], bool],
        recover: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(config)
        self._stopped = stopped
        self._recover = recover

    async def startup(self) -> None:
        await super().startup()
        if not self.should_exit:
            try:
                await self._recover()
            except (SchedulerFailure, TimeoutError):
                await self.shutdown()
                raise ServingFailure(ServingRefusal.STARTUP_FAILED) from None
        stopped = self._stopped()
        if stopped and not self.should_exit:
            raise _StoppedBeforeBind()


class _WorkerConfig(_ServingConfig):
    startup_stopped: Callable[[], bool]
    startup_recovery: Callable[[], Awaitable[None]]

    def load(self) -> None:
        super().load()
        self.lifespan_class = partial(
            _WorkerLifespan, stopped=self.startup_stopped, recover=self.startup_recovery
        )


class _PrivateLifespan(LifespanOn):
    def __init__(self, config: Config) -> None:
        super().__init__(config)
        self._finished = asyncio.Event()

    async def main(self) -> None:
        try:
            await super().main()
        finally:
            self._finished.set()

    async def shutdown(self) -> None:
        await super().shutdown()
        await self._finished.wait()


class _PrivateConfig(_ServingConfig):
    def load(self) -> None:
        super().load()
        self.lifespan_class = _PrivateLifespan


class _PrivateListenerSocket(socket.socket):
    def __init__(self, admit: Callable[[], AbstractContextManager[None]]) -> None:
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self._admit = admit

    def listen(self, backlog: int = socket.SOMAXCONN) -> None:
        with self._admit():
            super().listen(backlog)


class ApiServer(Server):
    log: ComponentLogger
    drain_deadline: float | None
    _loop: asyncio.AbstractEventLoop
    _force_requested: asyncio.Event
    _lifespan_shutdown: asyncio.Task[None] | None
    _startup_pending: bool
    _startup_timeout: asyncio.TimerHandle | None
    _drain_unfinished: bool
    _scheduler_task: asyncio.Task[None] | None
    _tls_listener: _TlsListener | None
    _drain_started: asyncio.Event

    def __init__(
        self,
        app: ASGIApp,
        port: int,
        log: ComponentLogger,
        *,
        worker_startup: bool = False,
        scheduler: ServingScheduler | None = None,
        tls_context: SSLContext | None = None,
        require_live: Callable[[], None] | None = None,
        bound: Callable[[int], None] | None = None,
        private_registration: PrivateRegistrationListener | None = None,
    ) -> None:
        if require_live is not None and private_registration is not None:
            raise ValueError(
                "private OpenAPI and Worker registration require separate servers"
            )
        self._require_live = require_live
        self._bound = bound
        self.private_registration = private_registration
        config_type: type[_ServingConfig] = _ServingConfig
        if require_live is not None:
            config_type = _PrivateConfig
        elif worker_startup:
            config_type = _WorkerConfig
        self._drain_started = asyncio.Event()
        config = config_type(
            app,
            host=LOOPBACK,
            port=port,
            workers=1,
            reload=False,
            lifespan="on",
            interface="asgi3",
            http=_ServingHttpConnection,
            ws="none",
            proxy_headers=False,
            forwarded_allow_ips=[],
            access_log=False,
            log_config=None,
            use_colors=False,
        )
        config.drain_started = self._drain_started
        if isinstance(config, _WorkerConfig):
            config.startup_stopped = self._startup_stopped
            config.startup_recovery = self._recover_scheduler
        super().__init__(config)
        self.log = log
        self.servers = []
        self._loop = asyncio.get_running_loop()
        self._force_requested = asyncio.Event()
        self.drain_deadline = None
        self._lifespan_shutdown = None
        self._startup_pending = worker_startup or require_live is not None
        self._private_lifespan_started = False
        self._private_opening = False
        self._private_stop_received = False
        self._startup_timeout = None
        self._drain_unfinished = False
        self._scheduler = scheduler
        self._scheduler_task = None
        self._tls_listener = (
            None
            if tls_context is None
            else _TlsListener(tls_context, self._make_protocol, self._stop_listening)
        )

    def _make_protocol(self) -> _ServingHttpConnection:
        return _ServingHttpConnection(
            config=self.config,
            server_state=self.server_state,
            app_state=self.lifespan.state,
            _loop=self._loop,
        )

    def _stop_listening(self) -> None:
        self.should_exit = True

    @property
    def listener_failed(self) -> bool:
        return self._tls_listener is not None and self._tls_listener.failed

    async def _recover_scheduler(self) -> None:
        if self._scheduler is not None and not self.should_exit:
            await self._scheduler.recover()

    async def _run_scheduler(self, scheduler: ServingScheduler) -> None:
        if self.should_exit:
            return
        try:
            await scheduler.run()
        finally:
            self.should_exit = True

    def _startup_stopped(self) -> bool:
        self._startup_pending = False
        return self.should_exit

    def _watch_startup_drain(self, deadline: float) -> None:
        self.log.emit(DRAINING)
        self._startup_timeout = self._loop.call_at(deadline, self.report_unfinished)

    def report_unfinished(self) -> None:
        if not self._drain_unfinished:
            self._drain_unfinished = True
            self.log.emit(REFUSED, reason=ServingRefusal.DRAIN_UNFINISHED.value)

    def finish_startup_watch(self) -> None:
        if self._startup_timeout is not None:
            self._startup_timeout.cancel()

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        received_at = self._loop.time()
        startup_pending = self._startup_pending
        if self._require_live is not None:
            first_stop = not self._private_stop_received
            self._private_stop_received = True
            self._loop.call_soon_threadsafe(
                self._handle_exit, sig, frame, received_at, startup_pending
            )
            if first_stop and self._private_opening:
                raise _StoppedBeforeBind()
        else:
            self._handle_exit(sig, frame, received_at, startup_pending)

    def _handle_exit(
        self,
        sig: int,
        frame: FrameType | None,
        received_at: float,
        startup_pending: bool,
    ) -> None:
        super().handle_exit(sig, frame)
        if self._scheduler is not None:
            self._loop.call_soon_threadsafe(self._scheduler.stop)
        if startup_pending and self.drain_deadline is None:
            deadline = received_at + DEFAULT_CLOSE_DEADLINE_SECONDS
            self.drain_deadline = deadline
            self._loop.call_soon_threadsafe(self._watch_startup_drain, deadline)
        if self.force_exit:
            self._loop.call_soon_threadsafe(self._force_requested.set)

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        if sockets is not None:
            raise ServingFailure(ServingRefusal.STARTUP_FAILED)
        if self.should_exit:
            return
        if self._require_live is not None:
            try:
                address = await self._start_private_http(self._require_live)
            finally:
                self._startup_pending = False
        elif self._tls_listener is None:
            address = await self._start_http()
        else:
            address = await self._start_tls(self._tls_listener)
        if address is None or self._private_stop_received:
            return
        match address:
            case ("127.0.0.1", int(port)) if 1 <= port <= 65535:
                if self._tls_listener is not None and port != self.config.port:
                    raise ServingFailure(ServingRefusal.BIND_FAILED)
                self.log.emit(BOUND, port=port)
                if self.private_registration is not None:
                    await self.private_registration.start(
                        lambda exchange: _PrivateHttpConnection(
                            self.config,
                            self.server_state,
                            self.lifespan.state,
                            exchange,
                        )
                    )
                if self._bound is not None:
                    self._bound(port)
                if self._scheduler is not None and not self.should_exit:
                    self._scheduler_task = asyncio.create_task(
                        self._run_scheduler(self._scheduler)
                    )
            case _:
                raise ServingFailure(ServingRefusal.BIND_FAILED)

    async def _start_http(self) -> object:
        try:
            await super().startup()
        except _StoppedBeforeBind:
            self._lifespan_shutdown = asyncio.create_task(self.lifespan.shutdown())
            return None
        except SystemExit as error:
            reason = (
                ServingRefusal.STARTUP_FAILED
                if self.lifespan.should_exit
                else ServingRefusal.BIND_FAILED
            )
            raise ServingFailure(reason) from error
        listeners = tuple(
            listener for server in self.servers for listener in server.sockets
        )
        if len(listeners) != 1:
            raise ServingFailure(ServingRefusal.BIND_FAILED)
        return listeners[0].getsockname()

    async def _start_private_http(self, require_live: Callable[[], None]) -> object:
        self._private_lifespan_started = True
        await complete(self.lifespan.startup())
        if self.lifespan.should_exit:
            raise ServingFailure(ServingRefusal.STARTUP_FAILED)
        admit = partial(self._admit_private_socket, require_live)
        try:
            with ExitStack() as unbound:
                listener = unbound.enter_context(_PrivateListenerSocket(admit))
                with admit():
                    listener.bind((LOOPBACK, self.config.port))
                address = listener.getsockname()
                server = await self._loop.create_server(
                    self._make_protocol,
                    sock=listener,
                    backlog=self.config.backlog,
                    start_serving=False,
                )
                unbound.pop_all()
            self.servers = [server]
            await asyncio.sleep(0)
            await server.start_serving()
        except _StoppedBeforeBind:
            return None
        except OSError:
            raise ServingFailure(ServingRefusal.BIND_FAILED) from None
        self.started = True
        return None if self.should_exit else address

    @contextmanager
    def _admit_private_socket(
        self, require_live: Callable[[], None]
    ) -> Generator[None]:
        if self._private_stop_received or self.should_exit:
            raise _StoppedBeforeBind()
        try:
            require_live()
        except (CustodyUnavailable, OSError):
            raise ServingFailure(ServingRefusal.STARTUP_FAILED) from None
        try:
            self._private_opening = True
            if self._private_stop_received or self.should_exit:
                raise _StoppedBeforeBind()
            yield
        finally:
            self._private_opening = False

    async def _start_tls(self, listener: _TlsListener) -> object:
        await self.lifespan.startup()
        if self.lifespan.should_exit:
            raise ServingFailure(ServingRefusal.STARTUP_FAILED)
        if self.should_exit:
            self._lifespan_shutdown = asyncio.create_task(self.lifespan.shutdown())
            return None
        try:
            address = listener.bind(self.config.port, self.config.backlog)
        except OSError:
            await listener.seal()
            await self.lifespan.shutdown()
            raise ServingFailure(ServingRefusal.BIND_FAILED) from None
        self.started = True
        return address

    def disarm_listeners(self) -> None:
        for listener in self.servers:
            for bound_socket in listener.sockets:
                self._loop.remove_reader(bound_socket.fileno())

    async def _seal_http_listeners(self) -> None:
        self.disarm_listeners()
        accepted: asyncio.Future[None] = self._loop.create_future()

        def enrolled() -> None:
            self.disarm_listeners()
            accepted.set_result(None)

        self._loop.call_soon(enrolled)
        await accepted
        for listener in self.servers:
            listener.close()

    async def seal_connections(self) -> tuple[_ServingHttpConnection, ...]:
        if self._tls_listener is None:
            await self._seal_http_listeners()
        else:
            await self._tls_listener.seal()
        connections: list[_ServingHttpConnection] = []
        for connection in self.server_state.connections:
            if not isinstance(connection, _ServingHttpConnection):
                raise ServingFailure(ServingRefusal.STARTUP_FAILED)
            connections.append(connection)
        return tuple(connections)

    async def wait_for_requests(
        self,
        connections: tuple[_ServingHttpConnection, ...],
        requests: tuple[asyncio.Task[None], ...],
    ) -> None:
        if requests:
            await asyncio.wait(requests)
        for connection in connections:
            await connection.wait_released()

    def _publish_drain_start(self) -> None:
        if self.private_registration is not None:
            self.private_registration.fence()
        if not self._drain_started.is_set():
            self._drain_started.set()
            for connection in cast("set[object]", self.server_state.connections):
                if isinstance(connection, _ServingHttpConnection):
                    connection.start_drain()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        loop = asyncio.get_running_loop()
        deadline = self.drain_deadline
        if self._require_live is None or deadline is None:
            deadline = loop.time() + DEFAULT_CLOSE_DEADLINE_SECONDS
        self.drain_deadline = deadline
        self._publish_drain_start()
        connections = await self.seal_connections()
        self.log.emit(DRAINING)
        for connection in connections:
            connection.shutdown()
        requests = tuple(self.server_state.tasks)
        completed = not connections and not requests
        if not completed:
            settled = asyncio.create_task(self.wait_for_requests(connections, requests))
            forced = asyncio.create_task(self._force_requested.wait())
            try:
                done, _ = await asyncio.wait(
                    (settled, forced),
                    timeout=max(0.0, deadline - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                completed = settled in done
            finally:
                settled.cancel()
                forced.cancel()
        if completed and not self.force_exit:
            self._lifespan_shutdown = asyncio.create_task(self.lifespan.shutdown())
            await asyncio.wait(
                (self._lifespan_shutdown,), timeout=max(0.0, deadline - loop.time())
            )

    async def drain(self) -> None:
        if self._scheduler is not None:
            self._scheduler.stop()
        try:
            await self._drain_http()
        finally:
            if self._scheduler_task is not None:
                await self._scheduler_task

    async def _drain_http(self) -> None:
        self.should_exit = True
        self._publish_drain_start()
        connections = await self.seal_connections()
        for connection in connections:
            connection.transport.abort()
        await self.wait_for_requests(connections, tuple(self.server_state.tasks))
        for listener in self.servers:
            await listener.wait_closed()
        if (
            self._private_lifespan_started
            or (
                self.started
                and (
                    self._tls_listener is not None
                    or self.private_registration is not None
                )
            )
        ) and self._lifespan_shutdown is None:
            self._lifespan_shutdown = asyncio.create_task(self.lifespan.shutdown())
        if self._lifespan_shutdown is not None:
            await self._lifespan_shutdown


def refuse(log: ComponentLogger, reason: ServingRefusal, code: int) -> int:
    log.emit(REFUSED, reason=reason.value)
    return code


async def settle_domain(
    database: Database,
    server: ApiServer | None,
    resources: AsyncExitStack,
    deadline: float,
) -> None:
    private = None if server is None else server.private_registration
    if private is not None:
        private.fence()
    drained = False
    try:
        async with resources:
            if server is not None:
                await server.drain()
                drained = True
    finally:
        if private is not None:
            await private.join()
            if server is not None and not drained:
                await server.drain()
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        await database.close_sqlite_serving(remaining)


async def settle_serving(
    database: Database,
    server: ApiServer | None,
    log: ComponentLogger,
    domain: AsyncExitStack | None,
) -> bool:
    loop = asyncio.get_running_loop()
    observed_deadline = None if server is None else server.drain_deadline
    deadline = (
        loop.time() + DEFAULT_CLOSE_DEADLINE_SECONDS
        if observed_deadline is None
        else observed_deadline
    )
    if server is not None and server.private_registration is not None:
        domain = domain or AsyncExitStack()
    if domain is None:
        owners = {
            asyncio.create_task(
                database.close_sqlite_serving(max(0.0, deadline - loop.time()))
            )
        }
        if server is not None:
            owners.add(asyncio.create_task(server.drain()))
    else:
        owners = {
            asyncio.create_task(settle_domain(database, server, domain, deadline))
        }
    _, pending = await asyncio.wait(owners, timeout=max(0.0, deadline - loop.time()))
    unfinished = bool(pending) or loop.time() >= deadline
    if unfinished:
        if server is None:
            log.emit(REFUSED, reason=ServingRefusal.DRAIN_UNFINISHED.value)
        else:
            server.report_unfinished()
    if pending:
        await asyncio.wait(pending)
    for owner in owners:
        owner.result()
    if server is not None:
        server.finish_startup_watch()
    return not unfinished


async def sqlite_schema_ready_for_serving(database: Database) -> bool:
    return await database_is_at_head(database) and await database.read(
        sqlite_run_event_page_available
    )


async def serve_on_loop(
    settings: DatabaseSettings | Database,
    port: int,
    log: ComponentLogger,
    signals: ServingSignals,
    make_application: Callable[[Database], ASGIApp],
    preparer: DeploymentPreparer | None = None,
    worker_startup: bool = False,
    make_scheduler: Callable[[Database], ServingScheduler] | None = None,
    tls_context: SSLContext | None = None,
    *,
    prepare_private: Callable[[], Awaitable[bool]] | None = None,
    require_live: Callable[[], None] | None = None,
    bound: Callable[[int], None] | None = None,
) -> int:
    private = isinstance(settings, Database) and settings.private_operations is not None
    if (
        private != (prepare_private is not None)
        or private != (require_live is not None)
        or (not private and (isinstance(settings, Database) or bound is not None))
        or (
            private
            and (
                preparer is not None
                or worker_startup
                or make_scheduler is not None
                or tls_context is not None
            )
        )
    ):
        raise CustodyUnavailable
    try:
        database = (
            settings
            if isinstance(settings, Database)
            else Database(settings, observe_sqlite_serving=True)
        )
    except DatabaseConfigurationError:
        return refuse(log, ServingRefusal.SQLITE_UNPREPARED, 78)
    domain = AsyncExitStack() if private else None
    server: ApiServer | None = None
    failure: ServingRefusal | None = None
    try:
        try:
            ready = (
                await sqlite_schema_ready_for_serving(database)
                if prepare_private is None
                else await prepare_private()
            )
        except (DBAPIError, CustodyUnavailable):
            ready = False
        if not ready:
            failure = ServingRefusal.SQLITE_UNPREPARED
        elif signals.received is None:
            if preparer is not None:
                domain = AsyncExitStack()
                try:
                    await domain.enter_async_context(preparer)
                except (
                    BindingUnavailable,
                    CsvError,
                    OSError,
                    UnicodeDecodeError,
                ) as error:
                    raise ServingFailure(ServingRefusal.DOMAIN_CONFIGURATION) from error
            if signals.received is None:
                if make_scheduler is not None and domain is None:
                    domain = AsyncExitStack()
                scheduler = (
                    make_scheduler(database) if make_scheduler is not None else None
                )
                server = ApiServer(
                    make_application(database),
                    port,
                    log,
                    worker_startup=worker_startup,
                    scheduler=scheduler,
                    tls_context=tls_context,
                    require_live=require_live,
                    bound=bound,
                )
                signals.server = server
                if signals.received is None:
                    await server.serve()
                    if server.listener_failed:
                        failure = ServingRefusal.STARTUP_FAILED
    except ServingFailure as error:
        failure = error.reason
    except SystemExit:
        failure = ServingRefusal.STARTUP_FAILED
    finally:
        try:
            settlement = settle_serving(database, server, log, domain)
            in_time = await complete(settlement) if private else await settlement
        except SchedulerFailure:
            failure = ServingRefusal.SCHEDULER_FAILED
            in_time = True
    if not in_time:
        return 70
    if failure is not None:
        return refuse(
            log,
            failure,
            78
            if failure
            in {
                ServingRefusal.SQLITE_UNPREPARED,
                ServingRefusal.DOMAIN_CONFIGURATION,
            }
            else 70,
        )
    log.emit(STOPPED)
    return 130 if signals.received == signal.SIGINT else 0


def serve_sqlite(
    settings: DatabaseSettings,
    port: int,
    log: ComponentLogger,
    make_application: Callable[[Database], ASGIApp],
    *,
    preparer: DeploymentPreparer | None = None,
    worker_startup: bool = False,
    make_scheduler: Callable[[Database], ServingScheduler] | None = None,
    tls_context: SSLContext | None = None,
) -> int:
    if not settings.sqlite_path.is_file():
        return refuse(log, ServingRefusal.SQLITE_UNPREPARED, 78)
    if make_scheduler is not None and not worker_startup:
        raise ValueError("scheduler serving requires Worker startup ownership")
    signals = ServingSignals()
    with (
        own_server_logs(),
        signals.own(),
        asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner,
        own_signal_wakeup(runner.get_loop()) if worker_startup else nullcontext(),
    ):
        return runner.run(
            serve_on_loop(
                settings,
                port,
                log,
                signals,
                make_application,
                preparer,
                worker_startup,
                make_scheduler,
                tls_context,
            )
        )

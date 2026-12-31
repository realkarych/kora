import asyncio
import errno
import json
import os
import signal
import socket
import stat
import sys
import threading
import uuid
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import ExitStack, nullcontext, redirect_stdout
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import FrameType, TracebackType
from typing import TYPE_CHECKING, Annotated, TypeVar, cast

import typer
import typer.main

from kora.cli import (
    CLI_COMPONENT,
    PROCESS_FAILED,
    PROCESS_STARTED,
    PROCESS_STOPPED,
    THREAD_FAILED,
    build_app,
)
from kora.cli.app import (
    STDERR_DESCRIPTOR,
    credential_output_available,
    enforce_single_values,
    write_stderr,
)
from kora.observability import (
    CATALOG,
    ComponentLogger,
    Level,
    LoggingConfigurationError,
    ProcessDiagnostics,
    configure_process,
    read_logging_settings,
)
from kora.observability.policy import escape_controls, truncate
from kora.observability.settings import LEVEL_VARIABLE
from kora.protocols.time import Clock, SystemClock

if TYPE_CHECKING:
    from ssl import SSLContext

    from kora.api.graph_deployment_worker import DeploymentPreparer
    from kora.cli.doctor import CheckResult, DoctorReport
    from kora.cli.plugins import PluginDiscovery, PluginListing
    from kora.client.personal import PersonalSecurity
    from kora.db.connection import Database, DatabaseSettings
    from kora.ir.json import JsonObject
    from kora.protocols.identity_records import ProcessIdentity
    from kora.runner.channels import BoundedChannel
    from kora.runner.filesystem import DirectoryAnchor
    from kora.runner.processes import GatedProcess

EXIT_SUCCESS: int = 0
EXIT_FAILURE: int = 1
EXIT_USAGE: int = 2
EXIT_SOFTWARE: int = 70
EXIT_CONFIGURATION: int = 78
EXIT_INTERRUPT: int = 130
EXIT_STATUS_MASK: int = 0xFF
STDOUT_DESCRIPTOR: int = 1
PROGRAM: str = "kora"
CONFIGURATION_PREFIX: str = "kora: invalid logging configuration"
DATABASE_CONFIGURATION_PREFIX: str = "kora: invalid database configuration"
DATABASE_GROUP: str = "db"
GRAPH_VERSION_HELP = "Graph version ID (gv_... from deploy or launchable-graphs)."
PATCH_HELP = (
    " For a Git step, find the successful attempt in kora events. "
    "For att_ID, look for kora-ID.patch beside the worktree on the worker. "
    "Personal uses KORA_WORKTREES_DIR or the worktrees folder in the state directory."
)
START_KEY_HELP = (
    "Optional. Omit for a new run. For retries, reuse the same key and inputs "
    "with the same graph version."
)
StateDir = Annotated[
    str | None,
    typer.Option(
        "--state-dir", help="Private personal service directory (KORA_STATE_DIR)."
    ),
]
Wait = Annotated[bool, typer.Option("--wait", help="Wait for the saved result.")]
WaitTimeout = Annotated[
    str | None,
    typer.Option(
        "--timeout", metavar="SECONDS", help="Wait 1 to 600 seconds (default 120)."
    ),
]
CURSOR_HELP = "Continue with the same --limit and filters used on the first page."
WEBHOOK_HTTPS_HELP = (
    "Local webhooks require the personal HTTPS console with a fixed, nonzero "
    "--port matching KORA_API_HTTPS_ORIGIN."
)
INBOX_HELP = " Requires a team installation (kora serve-team)."
BOUND_HELP = " Requires commit-bound review routes, unavailable in personal mode."
MISSING_COMMAND: str = "a command or --version is required"
CLIENT_CONFIGURATION_PREFIX: str = "kora: invalid client configuration"
MCP_EXTRA_REQUIRED: str = "kora: the stdio MCP server requires the kora[mcp] extra"
MCP_DISTRIBUTIONS: frozenset[str] = frozenset({"mcp", "mcp_types"})
API_HARNESS_VARIABLE: str = "KORA_API_HARNESS"
API_WORKER_UNCERTAINTY_VARIABLE: str = "KORA_API_WORKER_CLOCK_UNCERTAINTY_US"
POSTGRES_SERVING_OVERRIDES: frozenset[str] = frozenset(
    {
        "PGDATABASE",
        "PGGSSLIB",
        "PGHOST",
        "PGKRBSRVNAME",
        "PGPASSFILE",
        "PGPASSWORD",
        "PGPORT",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGSSLCERT",
        "PGSSLCRL",
        "PGSSLKEY",
        "PGSSLMAXPROTOCOLVERSION",
        "PGSSLMINPROTOCOLVERSION",
        "PGSSLMODE",
        "PGSSLNEGOTIATION",
        "PGSSLROOTCERT",
        "PGTARGETSESSIONATTRS",
        "PGUSER",
        "SSLKEYLOGFILE",
    }
)


class McpServerName(StrEnum):
    AUTHORING = "authoring"
    OPERATING = "operating"


class LineageDirectionOption(StrEnum):
    UPSTREAM = "upstream"
    DOWNSTREAM = "downstream"


DOCTOR_DATABASE_DEADLINE_SECONDS: float = 5.0
Outcome = TypeVar("Outcome")


@dataclass(frozen=True)
class DoctorSettings:
    database_deadline_seconds: float = DOCTOR_DATABASE_DEADLINE_SECONDS
    home: Callable[[], Path] = Path.home
    personal: bool = False
    codex: str | None = None
    pi: bool = False
    claude: bool = False


def write_usage(usage: str, message: str) -> None:
    lines = [usage] if usage else []
    lines.append(f"Try '{PROGRAM} --help' for help.")
    lines.append("")
    lines.append(f"Error: {truncate(escape_controls(message))}")
    write_stderr("\n".join(lines) + "\n")


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_instance_id() -> str:
    return uuid.uuid4().hex


def build_database_app(environment: Mapping[str, str]) -> typer.Typer:
    database_app = typer.Typer(
        name=DATABASE_GROUP,
        help="Metadata database operations.",
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )

    @database_app.callback(invoke_without_command=True)
    def database_root(context: typer.Context) -> None:
        if context.invoked_subcommand is None:
            write_usage(context.get_usage(), MISSING_COMMAND)
            raise typer.Exit(EXIT_USAGE)

    @database_app.command(help="Apply every pending migration.")
    def upgrade() -> None:
        from kora.db.connection import (
            DatabaseConfigurationError,
            read_database_settings,
        )
        from kora.db.migrations import upgrade_database

        try:
            settings = read_database_settings(environment)
        except DatabaseConfigurationError as error:
            write_stderr(
                f"{DATABASE_CONFIGURATION_PREFIX}: {error.variable}: {error.reason}\n"
            )
            raise typer.Exit(EXIT_CONFIGURATION) from None
        from kora.cli.output import safe_text

        report = asyncio.run(upgrade_database(settings))
        url = settings.url
        target = (
            f"SQLite {settings.sqlite_path.absolute()}"
            if url.host is None
            else f"PostgreSQL {url.host}:{url.port}/{url.database}"
        )
        typer.echo(f"Upgraded {safe_text(target)}", err=True)
        typer.echo(report.to_revision)

    @database_app.command(
        name="bootstrap-team",
        help="Initialize the first team namespace and admin identity.",
    )
    def bootstrap_team_command(
        namespace: str = typer.Option(..., "--namespace"),
        issuer: str = typer.Option(..., "--issuer"),
        subject: str = typer.Option(..., "--subject"),
    ) -> None:
        from kora.db.connection import (
            Database,
            DatabaseConfigurationError,
            read_database_settings,
        )
        from kora.db.team_bootstrap import (
            TeamBootstrapInputError,
            TeamBootstrapOutcome,
            bootstrap_team,
        )

        try:
            settings = read_database_settings(environment)
        except DatabaseConfigurationError as error:
            write_stderr(
                f"{DATABASE_CONFIGURATION_PREFIX}: {error.variable}: {error.reason}\n"
            )
            raise typer.Exit(EXIT_CONFIGURATION) from None

        async def run() -> TeamBootstrapOutcome:
            database = Database(settings)
            try:
                return await bootstrap_team(
                    database, namespace, issuer, subject, utc_now
                )
            finally:
                await database.close()

        try:
            outcome = asyncio.run(run())
        except TeamBootstrapInputError:
            write_stderr("kora: invalid team bootstrap arguments\n")
            raise typer.Exit(EXIT_USAGE) from None
        if outcome is TeamBootstrapOutcome.REFUSED:
            write_stderr("kora: team bootstrap was refused\n")
            raise typer.Exit(EXIT_FAILURE)
        typer.echo(outcome.value)

    @database_app.command(
        name="issue-worker-token",
        help=(
            "Issue or rotate a single namespace-scoped worker token. "
            "Protect stdout because the token is printed only once."
        ),
    )
    def issue_worker_token_command(
        worker_id: str = typer.Option(..., "--worker-id"),
        namespace: str = typer.Option(..., "--namespace"),
        runtime: str = typer.Option(..., "--runtime"),
        rotate: bool = typer.Option(False, "--rotate"),
    ) -> None:
        from kora.db.connection import (
            Database,
            DatabaseConfigurationError,
            read_database_settings,
        )
        from kora.db.team_bootstrap import (
            TeamBootstrapInputError,
            WorkerTokenIssuance,
            WorkerTokenRefused,
            issue_worker_token,
        )

        try:
            settings = read_database_settings(environment)
        except DatabaseConfigurationError as error:
            write_stderr(
                f"{DATABASE_CONFIGURATION_PREFIX}: {error.variable}: {error.reason}\n"
            )
            raise typer.Exit(EXIT_CONFIGURATION) from None

        if not credential_output_available(sys.stdout):
            write_stderr(
                "kora: redirect stdout to a private file for the worker token.\n"
            )
            raise typer.Exit(EXIT_CONFIGURATION)

        async def run() -> WorkerTokenIssuance:
            database = Database(settings)
            try:
                return await issue_worker_token(
                    database,
                    worker_id,
                    namespace,
                    runtime,
                    utc_now,
                    rotate=rotate,
                )
            finally:
                await database.close()

        try:
            issuance = asyncio.run(run())
        except TeamBootstrapInputError:
            write_stderr("kora: invalid worker token arguments\n")
            raise typer.Exit(EXIT_USAGE) from None
        except WorkerTokenRefused:
            write_stderr("kora: worker token issuance was refused\n")
            raise typer.Exit(EXIT_FAILURE) from None
        typer.echo(issuance.token)

    return database_app


class InstalledPluginDiscovery:
    def __init__(
        self, diagnostics: ProcessDiagnostics, clock: Clock | None = None
    ) -> None:
        self._diagnostics = diagnostics
        self._lifecycle = diagnostics.logger(CLI_COMPONENT)
        self._clock = clock if clock is not None else SystemClock()
        self._process: GatedProcess | None = None

    @property
    def process(self) -> "GatedProcess | None":
        return self._process

    async def discover(self) -> "PluginListing":
        import tempfile

        from kora.cli.plugins import ListingError
        from kora.runner.filesystem import (
            DirectoryAnchor,
            FilesystemError,
            create_directory,
        )

        if self._process is not None:
            raise ListingError("previous_discovery_unsettled")
        root_path = Path(tempfile.mkdtemp(prefix="kora-list-", dir="/tmp")).resolve()
        try:
            with ExitStack() as resources:
                root = DirectoryAnchor.open_path(root_path)
                resources.callback(root.close)
                cwd = create_directory(root, "cwd")
                resources.callback(cwd.close)
                listeners: list[socket.socket] = []
                identities: list[os.stat_result] = []
                for name in ("r", "e"):
                    endpoint = self._listener(root_path / name)
                    resources.callback(endpoint.close)
                    listeners.append(endpoint)
                    identities.append(
                        os.stat(name, dir_fd=root.descriptor, follow_symlinks=False)
                    )
                return await self._invoke(root_path, root, cwd, listeners, identities)
        except (OSError, FilesystemError) as error:
            raise ListingError(f"state_retained:{root_path}") from error

    async def _invoke(
        self,
        root_path: Path,
        root: "DirectoryAnchor",
        cwd: "DirectoryAnchor",
        listeners: list[socket.socket],
        identities: list[os.stat_result],
    ) -> "PluginListing":
        from pydantic import ValidationError

        from kora.cli.plugins import LISTING_FINISHED, LISTING_RETAINED, ListingError
        from kora.protocols.lifetime import (
            EnvironmentVariable,
            ProcessDomain,
            ProcessLaunch,
            ProcessOutput,
        )
        from kora.runner.channels import BoundedChannel, ChannelError, wait_future
        from kora.runner.processes import ProcessError, start_gated

        loop = asyncio.get_running_loop()
        accepts = tuple(
            asyncio.create_task(loop.sock_accept(listener)) for listener in listeners
        )
        channels: list[BoundedChannel] = []
        readers: list[asyncio.Task[object]] = []
        combined: asyncio.Future[tuple[PluginListing, int]] | None = None
        deadline = self._clock.monotonic_ns() + 30_000_000_000
        environment = {
            "HOME": str(root_path / "cwd"),
            "TMPDIR": str(root_path / "cwd"),
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        launch = ProcessLaunch(
            executable=os.path.abspath(sys.executable),
            argv=(
                os.path.abspath(sys.executable),
                "-I",
                "-m",
                "kora.cli.plugin_child",
                str(root_path / "r"),
                str(root_path / "e"),
            ),
            environment=tuple(
                EnvironmentVariable(name=name, value=value)
                for name, value in environment.items()
            ),
            working_directory_resource_id=uuid.uuid4().hex,
            stdin=None,
            stdout=ProcessOutput.CAPTURE,
            stderr=ProcessOutput.CAPTURE,
            domain=ProcessDomain.INVOCATION,
        )
        owner = start_gated(
            launch, uuid.uuid4().hex, cwd.descriptor, deadline, self._clock
        )
        self._process = owner
        completed = False
        try:
            await owner.prepare()
            await owner.acknowledge()
            endpoints: list[socket.socket] = []
            for accepted in accepts:
                await wait_future(accepted, deadline, self._clock)
                endpoint, _ = accepted.result()
                endpoints.append(endpoint)
            channels.append(BoundedChannel(endpoints[0], self._clock))
            result_task = asyncio.create_task(self.read_result(channels[0], deadline))
            event_task = asyncio.create_task(self.read_events(endpoints[1], deadline))
            readers.extend((result_task, event_task))
            combined = asyncio.gather(result_task, event_task)
            await wait_future(combined, deadline, self._clock)
            listing = result_task.result()
            if event_task.result() != len(listing.providers) + len(listing.failures):
                raise ListingError("diagnostic_count")
            completed = True
        except (
            ChannelError,
            ProcessError,
            ValidationError,
            OSError,
            ValueError,
        ) as error:
            raise ListingError("invalid_discovery") from error
        finally:
            original = None if completed else sys.exception()
            close_started = self._clock.monotonic_ns()
            cleanup = asyncio.create_task(
                self._finish(
                    owner,
                    accepts,
                    readers,
                    combined,
                    channels,
                    listeners,
                    root_path,
                    root,
                    cwd,
                    identities,
                    close_started,
                )
            )
            cancelled = False
            try:
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
            except ListingError as cleanup_error:
                self._lifecycle.emit(
                    LISTING_RETAINED,
                    reason=cleanup_error.reason.partition(":")[0],
                    reference=root_path.name,
                )
                if original is not None:
                    raise original from cleanup_error
                if cancelled:
                    raise asyncio.CancelledError from cleanup_error
                raise
            finally:
                self._lifecycle.emit(
                    LISTING_FINISHED,
                    state="closed" if owner.closed else "unknown",
                    discarded_bytes=owner.capture_bytes,
                )
                if owner.closed:
                    self._process = None
            if cancelled:
                raise asyncio.CancelledError
        if owner.returncode != 0:
            raise ListingError("child_exit")
        return listing

    async def _finish(
        self,
        owner: "GatedProcess",
        accepts: tuple[asyncio.Task[tuple[socket.socket, object]], ...],
        readers: list[asyncio.Task[object]],
        combined: "asyncio.Future[tuple[PluginListing, int]] | None",
        channels: list["BoundedChannel"],
        listeners: list[socket.socket],
        root_path: Path,
        root: "DirectoryAnchor",
        cwd: "DirectoryAnchor",
        identities: list[os.stat_result],
        close_started: int,
    ) -> None:
        from kora.cli.plugins import ListingError
        from kora.runner.channels import ChannelError
        from kora.runner.filesystem import FilesystemError
        from kora.runner.processes import ProcessError

        for accepted in accepts:
            accepted.cancel()
        for reader in readers:
            reader.cancel()
        if combined is not None:
            combined.cancel()
            await asyncio.gather(combined, return_exceptions=True)
        await asyncio.gather(*accepts, *readers, return_exceptions=True)
        for channel in channels:
            channel.close()
        for accepted in accepts:
            if not accepted.cancelled() and accepted.exception() is None:
                accepted.result()[0].close()
        for listener in listeners:
            listener.close()
        try:
            await self._close(owner, close_started)
        except (ChannelError, ProcessError, OSError) as error:
            evidence = json.dumps(
                {
                    "process": None
                    if owner.registration is None
                    else owner.registration.model_dump(mode="json"),
                    "state": "closure_unknown",
                }
            ).encode()
            try:
                descriptor = os.open(
                    "closure.json",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=root.descriptor,
                )
                with os.fdopen(descriptor, "wb") as output:
                    output.write(evidence)
                    output.flush()
                    os.fsync(output.fileno())
                os.fsync(root.descriptor)
            except OSError as storage_error:
                raise ListingError(
                    f"closure_unknown_evidence_failed:{root_path}"
                ) from storage_error
            raise ListingError(f"closure_unknown:{root_path}") from error
        try:
            self._remove_root(root_path, root, cwd, identities)
        except (OSError, FilesystemError) as error:
            raise ListingError(f"state_retained:{root_path}") from error

    @staticmethod
    def _listener(path: Path) -> socket.socket:
        endpoint = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            endpoint.bind(str(path))
            os.chmod(path, 0o600)
            endpoint.listen(1)
            endpoint.setblocking(False)
            return endpoint
        except OSError:
            endpoint.close()
            raise

    @staticmethod
    def _remove_root(
        path: Path,
        root: "DirectoryAnchor",
        cwd: "DirectoryAnchor",
        identities: list[os.stat_result],
    ) -> None:
        root.verify()
        cwd.verify()
        for name, expected in zip(("r", "e"), identities, strict=True):
            metadata = os.stat(name, dir_fd=root.descriptor, follow_symlinks=False)
            if (
                not stat.S_ISSOCK(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or (metadata.st_dev, metadata.st_ino)
                != (expected.st_dev, expected.st_ino)
            ):
                raise OSError("socket_identity")
        actual_cwd = os.stat("cwd", dir_fd=root.descriptor, follow_symlinks=False)
        if (actual_cwd.st_dev, actual_cwd.st_ino) != (
            cwd.identity.device,
            cwd.identity.inode,
        ):
            raise OSError("directory_identity")
        actual_root = path.lstat()
        if (actual_root.st_dev, actual_root.st_ino) != (
            root.identity.device,
            root.identity.inode,
        ):
            raise OSError("root_identity")
        for name in ("r", "e"):
            os.unlink(name, dir_fd=root.descriptor)
        os.rmdir("cwd", dir_fd=root.descriptor)
        path.rmdir()

    async def read_result(
        self, channel: "BoundedChannel", deadline: int
    ) -> "PluginListing":
        from pydantic import TypeAdapter

        from kora.cli.plugins import (
            DiscoveryComplete,
            FailureView,
            ListingError,
            PluginListing,
            ProviderHeader,
            ProviderView,
        )
        from kora.protocols.metadata import parse_config_schema

        providers: list[ProviderView] = []
        failures: list[FailureView] = []
        adapter = TypeAdapter(ProviderHeader | FailureView | DiscoveryComplete)
        schema_adapter = TypeAdapter(object)
        while True:
            record = adapter.validate_json(await channel.read_record(deadline, 4096))
            if isinstance(record, ProviderHeader):
                schema = parse_config_schema(
                    schema_adapter.validate_json(
                        await channel.read_record(deadline, 1048576)
                    )
                )
                providers.append(
                    ProviderView.model_validate(
                        {**record.model_dump(exclude={"kind"}), "config_schema": schema}
                    )
                )
            elif isinstance(record, FailureView):
                failures.append(record)
            else:
                if (
                    record.providers != len(providers)
                    or record.failures != len(failures)
                    or not record.diagnostics_ok
                ):
                    raise ListingError("incomplete_discovery")
                await channel.expect_eof(deadline)
                return PluginListing(tuple(providers), tuple(failures))

    async def read_events(self, endpoint: socket.socket, deadline: int) -> int:
        from pydantic import TypeAdapter

        from kora.cli.plugins import ListingError, LoadedRecord, UnavailableRecord
        from kora.protocols.loading import (
            LOADING_COMPONENT,
            PROVIDER_LOADED,
            PROVIDER_UNAVAILABLE,
        )
        from kora.runner.channels import wait_future

        log = self._diagnostics.logger(LOADING_COMPONENT)
        count = 0
        pending = b""
        adapter = TypeAdapter(LoadedRecord | UnavailableRecord)
        while True:
            received = asyncio.create_task(
                asyncio.get_running_loop().sock_recv(endpoint, 16384)
            )
            try:
                await wait_future(received, deadline, self._clock)
                chunk = received.result()
            finally:
                received.cancel()
                await asyncio.gather(received, return_exceptions=True)
            if not chunk:
                if pending:
                    raise ListingError("truncated_diagnostic")
                return count
            pending += chunk
            while b"\n" in pending:
                line, _, remainder = pending.partition(b"\n")
                if len(line) > 16384:
                    raise ListingError("diagnostic_capacity")
                record = adapter.validate_json(line)
                spec = (
                    PROVIDER_LOADED
                    if isinstance(record, LoadedRecord)
                    else PROVIDER_UNAVAILABLE
                )
                fields = record.model_dump(
                    mode="json", include=set(spec.fields), exclude_none=True
                )
                log.emit(spec, **fields)
                count += 1
                pending = remainder
            if len(pending) > 16384:
                raise ListingError("diagnostic_capacity")

    async def _close(self, owner: "GatedProcess", started: int) -> None:
        from kora.runner.channels import ChannelError
        from kora.runner.processes import ProcessError

        owner.close_gate()
        for instant, requested in (
            (started + 5_000_000_000, None),
            (started + 7_000_000_000, signal.SIGTERM),
            (started + 12_000_000_000, signal.SIGKILL),
        ):
            if requested is not None:
                owner.signal(requested, instant)
            try:
                await owner.settle(instant)
            except (ChannelError, ProcessError):
                if requested is signal.SIGKILL:
                    raise
            else:
                break
        await owner.drain(started + 14_000_000_000)
        owner.release(started + 14_000_000_000)


async def run_interruptible(
    work: Coroutine[object, object, Outcome],
) -> tuple[Outcome | None, bool]:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(work)
    interrupted = asyncio.Event()

    def interrupt(number: int, frame: FrameType | None) -> None:
        interrupted.set()
        loop.call_soon_threadsafe(task.cancel)

    previous = {
        value: signal.signal(value, interrupt)
        for value in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        try:
            return await task, interrupted.is_set()
        except asyncio.CancelledError:
            return None, True
    finally:
        for value, handler in previous.items():
            signal.signal(value, handler)


def conformance(
    diagnostics: ProcessDiagnostics,
    protocol: str,
    name: str,
    config: str | None,
    fixtures: str | None,
    fixture_data: str | None,
    harness_output_profile: str | None,
) -> None:
    from pydantic import ValidationError

    from kora.cli.conformance import CONFORMANCE_FINISHED, CommandResult
    from kora.protocols.lifetime import OriginalOutcome

    async def invoke() -> CommandResult:
        try:
            from kora.conformance.command import ConformanceCommand, cleanup_command
            from kora.conformance.result import ChildInput, InputFiles
        except ImportError:
            write_stderr("kora: install kora[conformance] to run conformance checks.\n")
            return CommandResult(outcome=OriginalOutcome.FAILED, reason="refused")
        if protocol == "cleanup":
            if any(
                value is not None
                for value in (config, fixtures, fixture_data, harness_output_profile)
            ):
                write_stderr("kora: conformance cleanup takes only an invocation ID.\n")
                return CommandResult(outcome=OriginalOutcome.FAILED, reason="refused")
            return await cleanup_command(name)
        try:
            request = ChildInput.model_validate(
                {
                    "protocol": protocol,
                    "name": name,
                    "fixtures": fixtures,
                    "harness_output_profile": harness_output_profile,
                    "files": InputFiles(
                        configuration=None
                        if config is None
                        else os.path.abspath(config),
                        fixture_data=None
                        if fixture_data is None
                        else os.path.abspath(fixture_data),
                    ),
                }
            )
        except ValidationError as error:
            if any(
                issue["loc"] == ("fixtures",)
                for issue in error.errors(include_input=False, include_context=False)
            ):
                write_stderr(
                    "kora: supply --fixtures with a valid Python module name.\n"
                )
            else:
                write_stderr(
                    "kora: invalid conformance arguments. Check the protocol, "
                    "provider, file paths and harness output profile.\n"
                )
            return CommandResult(outcome=OriginalOutcome.FAILED, reason="refused")
        return await ConformanceCommand(diagnostics).run(request)

    async def interrupted() -> CommandResult:
        completed, _ = await run_interruptible(invoke())
        if completed is None:
            return CommandResult(outcome=OriginalOutcome.CANCELLED, reason="cancelled")
        return completed

    result = asyncio.run(interrupted())
    diagnostics.logger(CLI_COMPONENT).emit(
        CONFORMANCE_FINISHED,
        **result.model_dump(exclude={"cleanup"}, exclude_none=True, mode="json"),
    )
    typer.echo(result.model_dump_json())
    raise typer.Exit(result.exit_code)


def serve_mcp(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    server: McpServerName,
    url: str | None,
) -> None:
    from kora.client.settings import (
        MCP_CREDENTIAL_VARIABLE,
        ClientConfigurationError,
        read_client_settings,
    )

    try:
        from kora.mcp.stdio import serve_stdio
    except ModuleNotFoundError as error:
        if (error.name or "").partition(".")[0] not in MCP_DISTRIBUTIONS:
            raise
        write_stderr(f"{MCP_EXTRA_REQUIRED}\n")
        raise typer.Exit(EXIT_CONFIGURATION) from None
    try:
        settings = read_client_settings(environment, MCP_CREDENTIAL_VARIABLE, url)
        asyncio.run(serve_stdio(server.value, settings, diagnostics))
    except ClientConfigurationError as error:
        write_stderr(
            f"{CLIENT_CONFIGURATION_PREFIX}: {error.variable}: {error.problem.value}\n"
        )
        raise typer.Exit(EXIT_CONFIGURATION) from None


def installed_versions(expected: Mapping[str, str]) -> bool:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return all(version(name) == required for name, required in expected.items())
    except PackageNotFoundError:
        return False


def postgres_serving_candidate(
    settings: "DatabaseSettings", environment: Mapping[str, str]
) -> bool:
    query = settings.url.query
    certificate = query.get("sslrootcert")
    port = settings.url.port
    return (
        installed_versions({"asyncpg": "0.32.0", "SQLAlchemy": "2.1.9"})
        and settings.url.host == "127.0.0.1"
        and port is not None
        and 1 <= port <= 65535
        and query.keys() <= {"sslmode", "sslrootcert", "target_session_attrs"}
        and query.get("sslmode") == "verify-full"
        and query.get("target_session_attrs", "any") == "any"
        and isinstance(certificate, str)
        and Path(certificate).is_absolute()
        and Path(certificate).is_file()
        and POSTGRES_SERVING_OVERRIDES.isdisjoint(environment)
    )


def serving_deployment_preparer(clock: Clock) -> "DeploymentPreparer":
    from kora.api.graph_deployment_worker import DeploymentPreparer
    from kora.api.serving import ServingFailure, ServingRefusal
    from kora.engine.graph_output_policy import OutputPublicationBinding
    from kora.engine.graph_parameter_evaluation import ParameterPublicationBinding
    from kora.ir.data import detach_ir_data
    from kora.ir.schema_catalogue import builtin_schema_definition
    from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
    from kora.ir.structured_output import structured_output_revision_descriptor
    from kora.plugins.artifact_type.structured_output import (
        StructuredOutputArtifactType,
    )
    from kora.plugins.artifact_type.structured_output_bindings import (
        effective_behavior_bindings,
    )
    from kora.protocols.artifact_type import BuiltinArtifactTypeBinding

    try:
        definition = builtin_schema_definition("StructuredOutput", "1")
    except (OSError, ValueError) as error:
        raise ServingFailure(ServingRefusal.DOMAIN_CONFIGURATION) from error
    descriptor = structured_output_revision_descriptor()
    if definition is None or definition.file_digest != descriptor.get("schema_sha256"):
        raise ServingFailure(ServingRefusal.DOMAIN_CONFIGURATION)
    provider = StructuredOutputArtifactType(
        {},
        BuiltinArtifactTypeBinding(
            "StructuredOutput",
            cast("JsonObject", detach_ir_data(definition.schema)),
            None,
            descriptor,
        ),
    )
    return DeploymentPreparer(
        clock,
        binding=OutputPublicationBinding(
            {
                "policy": SchemaDomain.OUTPUT.value,
                "parameters": domain_limits(SchemaDomain.OUTPUT),
            },
            effective_behavior_bindings(provider),
        ),
        parameter_binding=ParameterPublicationBinding(
            {
                "profile": SchemaDomain.PARAMETERS.value,
                "limits": domain_limits(SchemaDomain.PARAMETERS),
            }
        ),
    )


def api_dependency_refusal() -> int:
    write_stderr("kora: API startup refused (dependency_unavailable)\n")
    return EXIT_CONFIGURATION


def serve_api(
    environment: Mapping[str, str], diagnostics: ProcessDiagnostics, port: int
) -> int:
    harness = environment.get(API_HARNESS_VARIABLE)
    cel_requirement = {"common-expression-language": "0.10.0"}
    if not installed_versions({"uvicorn": "0.57.0"}) or (
        harness is None and not installed_versions(cel_requirement)
    ):
        return api_dependency_refusal()

    from kora.api.exchange import COMPONENT
    from kora.api.installed_scheduler import FIRST_CLAIM, SCHEDULER_VARIABLE
    from kora.api.serving import (
        TLS_ORIGIN_VARIABLE,
        ServingFailure,
        ServingRefusal,
        read_tls_context,
        refuse,
    )
    from kora.cli.first_use import service_harness
    from kora.db.connection import (
        DATABASE_URL_VARIABLE,
        DatabaseConfigurationError,
        Dialect,
        read_database_settings,
    )

    log = diagnostics.logger(COMPONENT)
    selected = service_harness(environment)
    if selected is None:
        return refuse(log, ServingRefusal.WORKER_CONFIGURATION, EXIT_CONFIGURATION)
    personal = selected.explicit
    hook_directory = environment.get("KORA_API_WEBHOOK_SECRETS")
    if hook_directory is not None and personal is None:
        return refuse(log, ServingRefusal.CONSOLE_CONFIGURATION, EXIT_CONFIGURATION)
    if personal is not None:
        from kora.standalone.personal_service import personal_console, serve_personal

        try:
            console_settings = personal_console(environment, port)
        except ServingFailure as error:
            return refuse(log, error.reason, EXIT_CONFIGURATION)
        from kora.cli.personal_service import managed_service
        from kora.client.personal import (
            MANAGED,
            MANAGED_BINDING,
            repository_settings,
        )

        clock = SystemClock()
        managed = environment.get(MANAGED)
        expected = environment.get(MANAGED_BINDING, "")
        with (
            managed_service(Path(managed), expected)
            if managed is not None
            else nullcontext()
        ):
            return serve_personal(
                Path(personal),
                port,
                clock,
                diagnostics,
                log,
                serving_deployment_preparer(clock),
                console_settings=console_settings,
                harness=selected.name,
                webhook_secrets=Path(hook_directory) if hook_directory else None,
                managed_binding=expected if managed is not None else None,
                repository_settings=repository_settings(environment),
                environment=environment,
                search_path=environment.get("PATH", os.defpath),
            )

    try:
        settings = read_database_settings(environment)
    except DatabaseConfigurationError:
        if DATABASE_URL_VARIABLE not in environment:
            write_stderr(
                "kora: Set KORA_PERSONAL_CODEX=/real/path/to/codex for personal mode "
                "or KORA_DATABASE_URL for a configured database.\n"
            )
        return refuse(log, ServingRefusal.DATABASE_CONFIGURATION, EXIT_CONFIGURATION)
    scheduler = environment.get(SCHEDULER_VARIABLE)
    worker_uncertainty = environment.get(API_WORKER_UNCERTAINTY_VARIABLE)
    try:
        tls_context = read_tls_context(
            environment,
            port,
            ordinary_sqlite=(
                settings.dialect is Dialect.SQLITE
                and harness is None
                and worker_uncertainty is None
                and scheduler is None
            ),
        )
    except ServingFailure as error:
        return refuse(log, error.reason, EXIT_CONFIGURATION)
    if scheduler is not None and (
        scheduler != FIRST_CLAIM
        or settings.dialect is not Dialect.SQLITE
        or harness != "claude"
    ):
        return refuse(log, ServingRefusal.SCHEDULER_CONFIGURATION, EXIT_CONFIGURATION)
    if settings.dialect is Dialect.POSTGRESQL:
        if harness is not None and not installed_versions(cel_requirement):
            return api_dependency_refusal()
        from kora.api._linux_serving_barrier import (
            LinuxServingBarrierError,
            LinuxServingBarrierRefusal,
            install_linux_serving_barrier,
        )

        if not postgres_serving_candidate(settings, environment):
            return refuse(
                log, ServingRefusal.POSTGRESQL_PROFILE_UNAVAILABLE, EXIT_CONFIGURATION
            )
        try:
            install_linux_serving_barrier()
        except LinuxServingBarrierError as error:
            reason = (
                ServingRefusal.POSTGRESQL_PROFILE_UNAVAILABLE
                if error.reason is LinuxServingBarrierRefusal.UNSUPPORTED_PROFILE
                else ServingRefusal.POSTGRESQL_BARRIER_UNAVAILABLE
            )
            return refuse(log, reason, EXIT_CONFIGURATION)
        return refuse(
            log, ServingRefusal.POSTGRESQL_ACTIVATION_UNAVAILABLE, EXIT_CONFIGURATION
        )

    console_setting = environment.get("KORA_API_CONSOLE")
    origin = environment.get(TLS_ORIGIN_VARIABLE)
    if console_setting is not None and (console_setting != "1" or tls_context is None):
        return refuse(log, ServingRefusal.CONSOLE_CONFIGURATION, EXIT_CONFIGURATION)
    return serve_sqlite_api(
        settings,
        harness,
        worker_uncertainty,
        scheduler is not None,
        port,
        diagnostics,
        log,
        tls_context=tls_context,
        console_origin=origin if console_setting == "1" else None,
    )


def serve_sqlite_api(
    settings: "DatabaseSettings",
    harness: str | None,
    worker_uncertainty: str | None,
    scheduler_enabled: bool,
    port: int,
    diagnostics: ProcessDiagnostics,
    log: ComponentLogger,
    *,
    tls_context: "SSLContext | None",
    console_origin: str | None,
) -> int:
    from kora.api.application import create_application
    from kora.api.exchange import ApiExchange
    from kora.api.graph_services import GraphServices, deployment_selection
    from kora.api.installed_scheduler import installed_root_admission
    from kora.api.installed_worker import installed_worker_profile
    from kora.api.run_cost_route import RunCostRoute
    from kora.api.run_event_route import RunEventRoute
    from kora.api.run_inputs_route import RunInputsRoute
    from kora.api.run_list_route import RunListRoute
    from kora.api.serving import (
        ServingFailure,
        ServingRefusal,
        ServingScheduler,
        refuse,
        serve_sqlite,
    )
    from kora.api.weekly import WeeklyRunner
    from kora.api.worker_claims_route import WorkerClaimsRoute
    from kora.api.worker_registration_route import WorkerRegistrationRoute
    from kora.db.graph_value_json import GraphValueRejected
    from kora.db.identifiers import IdentifierGenerator
    from kora.engine.admission_initialization import AdmissionInitialization
    from kora.engine.start_acceptance import StartReads
    from kora.engine.worker_claim_poll import WorkerClaimPoll
    from kora.plugins.authentication.static_token import StaticTokenAuthenticator
    from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
    from kora.protocols.errors import KoraProtocolError
    from kora.protocols.loading import load_provider
    from kora.protocols.metadata import ProtocolName
    from kora.scheduler.loop import first_claim_scheduler
    from kora.standalone.console import InstalledConsole

    try:
        console = (
            InstalledConsole.load(console_origin)
            if console_origin is not None
            else None
        )
    except ServingFailure as error:
        return refuse(log, error.reason, EXIT_CONFIGURATION)
    clock = SystemClock()
    worker = None
    if worker_uncertainty is not None:
        worker = installed_worker_profile(worker_uncertainty)
        if worker is None or harness != "claude":
            reason = (
                ServingRefusal.SCHEDULER_CONFIGURATION
                if scheduler_enabled
                else ServingRefusal.WORKER_CONFIGURATION
            )
            return refuse(log, reason, EXIT_CONFIGURATION)
    if scheduler_enabled and worker is None:
        return refuse(log, ServingRefusal.SCHEDULER_CONFIGURATION, EXIT_CONFIGURATION)
    preparer = None
    selection = None
    capabilities = LocalRuntimeConfiguration(state_root=None).capabilities()
    if harness is not None:
        if harness != "claude":
            return refuse(log, ServingRefusal.DOMAIN_CONFIGURATION, EXIT_CONFIGURATION)
        try:
            load_provider(ProtocolName.HARNESS, harness, diagnostics)
            preparer = serving_deployment_preparer(clock)
        except (
            GraphValueRejected,
            KoraProtocolError,
            OSError,
            ServingFailure,
            UnicodeDecodeError,
        ):
            return refuse(log, ServingRefusal.DOMAIN_CONFIGURATION, EXIT_CONFIGURATION)
        selection = deployment_selection(harness, capabilities)

    reads = StartReads()
    identifiers = IdentifierGenerator(clock.now)

    def application(database: "Database") -> ApiExchange:
        provider = load_provider(
            ProtocolName.AUTHENTICATION, "static_token", diagnostics
        )
        factory = cast(
            "Callable[[JsonObject, Database], StaticTokenAuthenticator]",
            provider.implementation,
        )
        deployment = (
            None
            if preparer is None or selection is None
            else GraphServices(database, preparer, selection, identifiers, reads=reads)
        )
        registration = claims = initialization = None
        if worker is not None:
            runtimes = {"local": capabilities}
            registration = WorkerRegistrationRoute(
                database, runtimes, clock, diagnostics
            )
            claims = WorkerClaimsRoute(
                WorkerClaimPoll(
                    database,
                    runtimes,
                    clock,
                    worker.limits,
                    worker.uncertainty,
                    identifiers=identifiers,
                )
            )
            initialization = AdmissionInitialization(database, clock, identifiers.new)
        authentication = factory({}, database)
        return create_application(
            authentication,
            diagnostics,
            clock,
            new_instance_id,
            deployment,
            run_list=RunListRoute(database, clock),
            run_cost=RunCostRoute(database, clock),
            run_inputs=RunInputsRoute(database),
            run_events=RunEventRoute(database, clock),
            console=console.routes(database, clock, authentication)
            if console
            else None,
            worker_registration=registration,
            worker_claims=claims,
            admission_initialization=initialization,
            single_claim=worker is not None,
        )

    def scheduler(database: "Database") -> ServingScheduler:
        if worker is None or selection is None:
            raise ServingFailure(ServingRefusal.SCHEDULER_CONFIGURATION)
        admission = installed_root_admission(
            database,
            worker.limits,
            clock.now,
            identifiers,
            selection,
            capabilities,
        )
        scheduler = first_claim_scheduler(
            admission, read_seconds=worker.limits.read_seconds
        )
        if preparer is not None:
            deployment = GraphServices(
                database, preparer, selection, admission.identifiers, reads=reads
            )
            scheduler.triggers = WeeklyRunner(deployment, clock).tick
        return scheduler

    return serve_sqlite(
        settings,
        port,
        log,
        application,
        preparer=preparer,
        worker_startup=worker is not None,
        make_scheduler=scheduler if scheduler_enabled else None,
        tls_context=tls_context,
    )


def cel_check() -> "CheckResult":
    from kora.cel_eval.binding import BindingUnavailable, load_binding
    from kora.cli.doctor import CheckName, CheckResult

    try:
        binding = load_binding()
    except BindingUnavailable as refused:
        return CheckResult.failed(CheckName.CEL, refused.refusal.value)
    return CheckResult.passed(CheckName.CEL, binding.version)


async def database_check(
    environment: Mapping[str, str], settings: DoctorSettings
) -> "CheckResult":
    from kora.cli.doctor import CheckName, CheckResult
    from kora.db.probe import DatabaseProbeFailure, probe_database

    probe = await probe_database(environment, settings.database_deadline_seconds)
    if isinstance(probe, DatabaseProbeFailure):
        return CheckResult.failed(CheckName.DATABASE, probe.value)
    return CheckResult.passed(CheckName.DATABASE, probe.value)


def installation_refused(reason: str) -> "tuple[CheckResult, CheckResult]":
    from kora.cli.doctor import CheckName, CheckResult

    return (
        CheckResult.failed(CheckName.INSTALLATION, reason),
        CheckResult.failed(CheckName.HARNESS, "installation_refused"),
    )


def installation_checks(
    environment: Mapping[str, str],
    settings: DoctorSettings,
    diagnostics: ProcessDiagnostics,
    state_root: str | None,
) -> "tuple[CheckResult, ...]":
    from kora.cli.doctor import CheckName, CheckResult
    from kora.plugins.runtime.local.harness_probe import (
        HarnessPassed,
        probe_harnesses,
        probe_installation,
    )
    from kora.plugins.runtime.local.state_probe import (
        StateRootFailure,
        probe_state_root,
    )

    probe = probe_state_root(state_root, environment, settings.home)
    if isinstance(probe, StateRootFailure):
        return (
            CheckResult.failed(CheckName.STATE_ROOT, probe.value),
            *installation_refused(StateRootFailure.UNSAFE.value),
        )
    try:
        checks = [
            CheckResult.passed(CheckName.STATE_ROOT, str(probe.path))
            if probe.failure is None
            else CheckResult.failed(CheckName.STATE_ROOT, probe.failure.value)
        ]
        installation = probe_installation(probe.anchor, probe.path, diagnostics)
        if isinstance(installation, str):
            return (*checks, *installation_refused(installation))
        checks.append(CheckResult.passed(CheckName.INSTALLATION, installation.detail))
        if not installation.configuration.harness:
            checks.append(CheckResult.failed(CheckName.HARNESS, "not_configured"))
        checks.extend(
            CheckResult.passed(CheckName.HARNESS, harness.version, harness.name)
            if isinstance(harness, HarnessPassed)
            else CheckResult.failed(CheckName.HARNESS, harness.reason, harness.name)
            for harness in probe_harnesses(diagnostics, installation.configuration)
        )
        return tuple(checks)
    finally:
        probe.anchor.close()


def personal_installation_check() -> "CheckResult":
    from kora.cli.doctor import CheckName, CheckResult

    if not installed_versions({"uvicorn": "0.57.0"}):
        return CheckResult.failed(
            CheckName.INSTALLATION,
            "dependency_unavailable",
            detail="Install kora[serve].",
        )
    return CheckResult.passed(CheckName.INSTALLATION, "service dependencies installed")


async def doctor_checks(
    environment: Mapping[str, str],
    settings: DoctorSettings,
    log: ComponentLogger,
    diagnostics: ProcessDiagnostics,
    state_root: str | None,
) -> "DoctorReport":
    from kora.cli.app import UNINSTALLED_VERSION, kora_version
    from kora.cli.doctor import (
        DOCTOR_CHECK_FINISHED,
        CheckName,
        CheckResult,
        DoctorReport,
    )

    checks: list[CheckResult] = []

    def record(check: CheckResult) -> None:
        checks.append(check)
        log.emit(
            DOCTOR_CHECK_FINISHED,
            check=check.name.value,
            status=check.status.value,
            **({} if check.reason is None else {"reason": check.reason}),
            **({} if check.subject is None else {"harness": check.subject}),
        )

    installed_version = kora_version()
    record(
        CheckResult.failed(CheckName.VERSION, UNINSTALLED_VERSION)
        if installed_version == UNINSTALLED_VERSION
        else CheckResult.passed(CheckName.VERSION, installed_version)
    )
    record(cel_check())
    if settings.personal:
        from kora.cli.first_use import PLATFORM_HINT
        from kora.cli.personal import personal_checks
        from kora.client.personal import supported_platform
        from kora.plugins.harness.codex.probes import probe_capabilities

        if supported_platform():
            record(CheckResult.passed(CheckName.PLATFORM, sys.platform))
            record(await asyncio.to_thread(personal_installation_check))
        else:
            record(
                CheckResult.failed(
                    CheckName.PLATFORM, "unsupported_platform", detail=PLATFORM_HINT
                )
            )
        for check in await personal_checks(
            environment,
            settings.codex,
            settings.pi,
            settings.claude,
            probe=probe_capabilities,
        ):
            record(check)
        return DoctorReport(tuple(checks))
    record(await database_check(environment, settings))
    for check in await asyncio.to_thread(
        installation_checks, environment, settings, diagnostics, state_root
    ):
        record(check)
    return DoctorReport(tuple(checks))


def doctor(
    diagnostics: ProcessDiagnostics,
    environment: Mapping[str, str],
    settings: DoctorSettings,
    as_json: bool,
    state_root: str | None = None,
) -> None:
    from kora.cli.doctor import DOCTOR_FINISHED

    log = diagnostics.logger(CLI_COMPONENT)
    try:
        saved_stdout = os.dup(STDOUT_DESCRIPTOR)
    except OSError as error:
        if error.errno != errno.EBADF:
            raise
        saved_stdout = None
    original_stdout = sys.stdout
    redirected = False
    try:
        os.dup2(STDERR_DESCRIPTOR, STDOUT_DESCRIPTOR)
        redirected = True
        with redirect_stdout(sys.stderr):
            try:
                report, interrupted = asyncio.run(
                    run_interruptible(
                        doctor_checks(
                            environment, settings, log, diagnostics, state_root
                        )
                    )
                )
            finally:
                if sys.stdout is not None:
                    sys.stdout.flush()
                if original_stdout is not None:
                    original_stdout.flush()
    finally:
        if saved_stdout is not None:
            try:
                if redirected:
                    os.dup2(saved_stdout, STDOUT_DESCRIPTOR)
            finally:
                os.close(saved_stdout)
        elif redirected:
            os.close(STDOUT_DESCRIPTOR)
    if report is None or interrupted:
        raise typer.Exit(EXIT_INTERRUPT)
    log.emit(
        DOCTOR_FINISHED,
        passed=report.passed,
        failed=report.failed,
        exit_code=report.exit_code,
    )
    typer.echo(report.render(as_json=as_json))
    raise typer.Exit(report.exit_code)


def build_plugins_app(invocation: "PluginDiscovery") -> typer.Typer:
    app = typer.Typer(
        help="Inspect installed providers.",
        add_completion=False,
        pretty_exceptions_enable=False,
        rich_markup_mode=None,
    )

    @app.command(
        "list",
        help="List installed provider metadata. Use kora up --pi for Pi.",
    )
    def list_plugins(
        as_json: Annotated[bool, typer.Option("--json")] = False,
        schema: Annotated[bool, typer.Option("--schema")] = False,
    ) -> None:
        from kora.cli.plugins import ListingError

        try:
            result = asyncio.run(invocation.discover())
        except ListingError as error:
            typer.echo(f"kora: provider discovery failed: {error.reason}", err=True)
            raise typer.Exit(1) from None
        typer.echo(result.render(as_json=as_json, schema=schema))
        if result.failures:
            raise typer.Exit(1)

    return app


def personal_identity(pid: int) -> "ProcessIdentity | None":
    from kora.runner.identity import (
        IdentityState,
        NativeIdentityReader,
        complete_identity,
    )

    observation = NativeIdentityReader().read(pid)
    process = observation.process
    if observation.state is IdentityState.ABSENT or (process and process.dead):
        return None
    if (
        observation.state is not IdentityState.PRESENT
        or process is None
        or process.process_group_id != pid
        or process.session_id != pid
        or not complete_identity(process.identity)
    ):
        raise ValueError("Unverified personal service identity")
    return process.identity


def personal_access() -> "PersonalSecurity":
    from kora.client.personal import PersonalSecurity

    def check_storage(fd: int) -> None:
        from kora.runner.filesystem import (
            FilesystemError,
            require_private_acl,
            require_volume_ownership,
        )

        try:
            require_private_acl(fd)
            require_volume_ownership(fd)
        except FilesystemError:
            raise ValueError("Unsafe personal storage") from None

    def attest(endpoint: socket.socket) -> "ProcessIdentity":
        from kora.runner.identity import NativeIdentityReader
        from kora.runner.peers import PeerRefused, kernel_source

        try:
            return kernel_source(NativeIdentityReader()).attest(endpoint, None)
        except PeerRefused:
            raise ValueError("Unverified personal service") from None

    return PersonalSecurity(check_storage, personal_identity, attest)


def compose_application(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    doctor_settings: DoctorSettings | None = None,
) -> typer.Typer:
    from kora.cli.admin import build_admin_app

    app = build_app()
    app.add_typer(build_database_app(environment), name=DATABASE_GROUP)
    app.add_typer(build_admin_app(environment, diagnostics), name="admin")
    app.add_typer(
        build_plugins_app(InstalledPluginDiscovery(diagnostics)), name="plugins"
    )

    def profile(state_dir: str | None) -> Mapping[str, str]:
        if state_dir is None:
            return environment
        return {**environment, "KORA_STATE_DIR": state_dir}

    def agent_profile(
        state_dir: str | None, claude: bool, pi: bool, path: str | None, as_json: bool
    ) -> Mapping[str, str]:
        from kora.cli.first_use import CLAUDE, PI
        from kora.cli.output import invalid_argument

        if path is None:
            return profile(state_dir)
        if claude == pi:
            invalid_argument("An executable path requires --claude or --pi.", as_json)
        return {**profile(state_dir), CLAUDE if claude else PI: path}

    def operator_profile(state_dir: str | None) -> Mapping[str, str]:
        from kora.cli.first_use import default_profile

        return default_profile(profile(state_dir))

    @app.command(
        name="install-agent",
        short_help="Install a verified agent on Apple silicon.",
        help="Install a pinned version of Claude Code, Codex or Pi.",
    )
    def install_agent(
        agent: Annotated[str, typer.Argument(help="claude, codex or pi")],
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.install_agent import install_agent_command

        install_agent_command(environment, agent, as_json)

    @app.command(
        name="update",
        help="Check the latest release and get upgrade advice.",
    )
    def update(as_json: bool = typer.Option(False, "--json")) -> None:
        from kora.cli.install_agent import update_command

        update_command(environment, as_json)

    @app.command(
        short_help="Set up a personal service on macOS or Linux.",
        help="Start or reuse a private service. Search PATH for Codex, Claude Code "
        "or Pi in order. No downloads, sign-in or agent runs.",
    )
    def setup(
        port: Annotated[int, typer.Option("--port", min=0, max=65535)] = 0,
        state_dir: StateDir = None,
        path: str | None = typer.Argument(
            None, help="Executable path with --claude or --pi."
        ),
        codex: str | None = typer.Option(
            None, "--codex", help="Codex executable path (KORA_PERSONAL_CODEX)."
        ),
        pi: bool = typer.Option(False, "--pi", help="Use Pi (KORA_PERSONAL_PI)."),
        claude: bool = typer.Option(
            False, "--claude", help="Use Claude Code (KORA_PERSONAL_CLAUDE)."
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal import personal_command

        personal_command(
            agent_profile(state_dir, claude, pi, path, as_json),
            as_json,
            port=port,
            codex=codex,
            pi=pi,
            claude=claude,
            setup=True,
        )

    @app.command(
        name="demo",
        short_help="Preview or run the bundled feedback graph.",
        help="Preview four sample messages offline. With --run, start or reuse the "
        "personal service, deploy feedback and wait for a real agent. New versions "
        "become the default. "
        "Repeating the command recovers the same run by default.",
    )
    def demo(
        run: bool = typer.Option(
            False, "--run", help="Send samples and use your personal subscription."
        ),
        path: str | None = typer.Argument(
            None, help="Executable path with --claude or --pi."
        ),
        codex: str | None = typer.Option(
            None, "--codex", help="Codex executable path with --run."
        ),
        pi: bool = typer.Option(False, "--pi", help="Select Pi with --run."),
        claude: bool = typer.Option(
            False, "--claude", help="Select Claude Code with --run."
        ),
        state_dir: StateDir = None,
        idempotency_key: str | None = typer.Option(
            None, "--idempotency-key", help="Optional. Use a new key for a fresh demo."
        ),
        timeout: WaitTimeout = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.demo import demo_command

        demo_command(
            agent_profile(state_dir, claude, pi, path, as_json),
            diagnostics,
            run,
            idempotency_key,
            timeout,
            as_json,
            codex=codex,
            pi=pi,
            claude=claude,
        )

    @app.command(
        help="Start or reuse a private local personal service. Agents can run shell "
        "commands and access the web. Set KORA_REPOSITORIES to trusted Git paths or "
        "a JSON map of project names to path, rev and optional mcp before startup. "
        "For a folder with spaces, use a JSON key without spaces as the project name. "
        "Run kora down before changing projects or permissions."
    )
    def up(
        port: Annotated[int, typer.Option("--port", min=0, max=65535)] = 8000,
        state_dir: StateDir = None,
        path: str | None = typer.Argument(
            None, help="Executable path with --claude or --pi."
        ),
        codex: str | None = typer.Option(
            None, "--codex", help="Codex executable path."
        ),
        pi: bool = typer.Option(
            False,
            "--pi",
            help="Use Pi with a personal openai-codex login (KORA_PERSONAL_PI).",
        ),
        claude: bool = typer.Option(
            False,
            "--claude",
            help="Use Claude Code with a personal login (KORA_PERSONAL_CLAUDE).",
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal import personal_command

        personal_command(
            agent_profile(state_dir, claude, pi, path, as_json),
            as_json,
            port=port,
            codex=codex,
            pi=pi,
            claude=claude,
        )

    @app.command(help="Stop the personal service and preserve its state.")
    def down(
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal import personal_command

        personal_command(profile(state_dir), as_json)

    @app.command(
        name="api",
        help=(
            "Serve the local SQLite API. For personal runs, set "
            "KORA_PERSONAL_CLAUDE, KORA_PERSONAL_CODEX "
            "or KORA_PERSONAL_PI to the executable path. Set "
            "KORA_REPOSITORIES only for trusted local Git projects. The personal "
            "service must be the process group leader (PID = PGID). Start in a private "
            "working directory and reuse it for .kora-data. Protect stdout on first "
            "startup because it contains credentials. " + WEBHOOK_HTTPS_HELP
        ),
    )
    def serve_api_command(
        port: Annotated[int, typer.Option("--port", min=0, max=65535)] = 8000,
    ) -> None:
        raise typer.Exit(serve_api(environment, diagnostics, port))

    @app.command(
        name="serve-team",
        short_help="Serve the team API over HTTPS.",
        help="Serve the TLS-protected team API and server-side storage.",
    )
    def serve_team_command(
        host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
        port: Annotated[int, typer.Option("--port", min=0, max=65535)] = 8443,
        worker_port: Annotated[
            int | None, typer.Option("--worker-port", min=0, max=65535)
        ] = None,
        namespace: Annotated[str | None, typer.Option("--namespace")] = None,
    ) -> None:
        if not installed_versions(
            {"uvicorn": "0.57.0", "common-expression-language": "0.10.0"}
        ):
            raise typer.Exit(api_dependency_refusal())
        from kora.api.serving import ServingFailure
        from kora.standalone.team_server import serve_team

        clock = SystemClock()
        try:
            preparer = serving_deployment_preparer(clock)
        except ServingFailure as error:
            write_stderr(f"kora: team server startup refused ({error.reason.value})\n")
            raise typer.Exit(EXIT_CONFIGURATION) from None
        raise typer.Exit(
            serve_team(
                environment,
                clock,
                diagnostics,
                preparer,
                write_stderr,
                host=host,
                port=port,
                worker_port=worker_port,
                namespace=namespace,
            )
        )

    @app.command(
        name="worker",
        help=(
            "Run a Team worker over verified HTTPS. Invalid settings exit with code 78."
        ),
    )
    def worker_command(
        url: Annotated[str | None, typer.Option("--url")] = None,
        worker_id: Annotated[str | None, typer.Option("--worker-id")] = None,
        incarnation_id: Annotated[str | None, typer.Option("--incarnation-id")] = None,
        execution_domain_id: Annotated[
            str | None, typer.Option("--execution-domain-id")
        ] = None,
        runtime: Annotated[str | None, typer.Option("--runtime")] = None,
        claude: Annotated[
            bool,
            typer.Option(
                "--claude",
                help="Select Claude Code locally or require it in Docker.",
            ),
        ] = False,
        docker_config: Annotated[
            str | None,
            typer.Option(
                "--docker-config",
                help="Opt in with a JSON file and --runtime docker.",
            ),
        ] = None,
        ca_bundle: Annotated[str | None, typer.Option("--ca-bundle")] = None,
        once: Annotated[bool, typer.Option("--once")] = False,
    ) -> None:
        from kora.standalone.team_http_worker_loop import run_worker_command

        raise typer.Exit(
            run_worker_command(
                environment,
                diagnostics,
                write_stderr,
                url=url,
                worker_id=worker_id,
                incarnation_id=incarnation_id,
                execution_domain_id=execution_domain_id,
                runtime=runtime,
                claude=claude,
                docker_config=docker_config,
                ca_bundle=ca_bundle,
                once=once,
            )
        )

    @app.command(name="compile", help="Compile a local Python graph to JSON IR.")
    def compile_source(
        path: Annotated[str, typer.Argument(help="Local Python graph source.")],
        output_format: str | None = typer.Option(
            None, "--format", help="Required output format: json."
        ),
    ) -> None:
        from kora.cli.compile import compile_command

        compile_command(diagnostics, path, output_format)

    @app.command(
        name="preflight",
        short_help="Check a graph before deployment.",
        help="Check a Python, JSON or YAML graph against this installation "
        "without publishing it or starting a run. Exit 1 if unsupported.",
    )
    def preflight(
        path: Path,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import preflight_command

        preflight_command(operator_profile(state_dir), diagnostics, path, as_json)

    @app.command(
        name="deploy",
        short_help="Deploy a Python, JSON or YAML graph.",
        help="Deploy a Python, JSON or YAML graph without external command files. "
        "Python graphs are compiled statically.",
    )
    def deploy(
        path: Path,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import deploy_command

        deploy_command(operator_profile(state_dir), diagnostics, path, as_json)

    @app.command(
        name="stage-candidate", help="Stage a trial prompt on a protected team graph."
    )
    def stage_candidate(
        path: Path,
        expected_revision: Annotated[
            int,
            typer.Option(
                "--expected-revision",
                min=1,
                max=2147483647,
                help="Protection revision from candidates.",
            ),
        ],
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import stage_candidate_command

        stage_candidate_command(
            environment, diagnostics, path, expected_revision, as_json
        )

    @app.command(
        name="candidates",
        help="Inspect a team graph's protection and trial candidates.",
    )
    def candidates(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import candidates_command

        candidates_command(environment, diagnostics, namespace, graph, as_json)

    @app.command(
        name="set-default",
        help="Select the default graph version for future starts.",
    )
    def set_default(
        graph: str,
        graph_version: Annotated[
            str,
            typer.Option(
                "--graph-version", help=GRAPH_VERSION_HELP + " Select this version."
            ),
        ],
        expected_graph_version: Annotated[
            str,
            typer.Option(
                "--expected-graph-version",
                help=GRAPH_VERSION_HELP + " Current default version.",
            ),
        ],
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import set_default_command

        set_default_command(
            profile(state_dir),
            diagnostics,
            namespace,
            graph,
            graph_version,
            expected_graph_version,
            as_json,
        )

    @app.command(
        name="personal-inbox",
        help="List Personal Inbox items or mark one read.",
    )
    def personal_inbox(
        operation: Annotated[
            str | None, typer.Argument(help="Use ack to mark an item read.")
        ] = None,
        item: Annotated[
            str | None, typer.Argument(help="Personal Inbox item ID.")
        ] = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        status: str = typer.Option("all", "--status"),
        limit: int = typer.Option(50, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import personal_inbox_command

        personal_inbox_command(
            environment,
            diagnostics,
            namespace,
            operation,
            item,
            status,
            limit,
            cursor,
            as_json,
        )

    @app.command(
        name="inbox",
        help="List pending questions or inspect a result." + INBOX_HELP,
    )
    def inbox(
        item: Annotated[str | None, typer.Argument(help="Question ID.")] = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        cursor: str | None = typer.Option(
            None,
            "--cursor",
            help="Keep the same filters as the first page. The page size is fixed.",
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import inbox_command

        inbox_command(environment, diagnostics, namespace, item, cursor, as_json)

    @app.command(
        name="respond", help="Approve or reject an exact Inbox revision." + INBOX_HELP
    )
    def respond(
        item: str,
        revision: str = typer.Option(..., "--revision"),
        decision: str = typer.Option(..., "--decision", help="approve or reject"),
        comments: str = typer.Option("", "--comments"),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import inbox_command

        inbox_command(
            environment,
            diagnostics,
            namespace,
            item,
            None,
            as_json,
            (revision, decision, comments),
        )

    @app.command(
        name="bound-inbox",
        help="List or inspect commit-bound approvals." + BOUND_HELP,
    )
    def bound_inbox(
        item: Annotated[str | None, typer.Argument(help="Approval ID.")] = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        cursor: str | None = typer.Option(
            None,
            "--cursor",
            help="Keep the same filters as the first page. The page size is fixed.",
        ),
        status: str | None = typer.Option(None, "--status"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import bound_inbox_command

        bound_inbox_command(
            environment, diagnostics, namespace, item, cursor, status, as_json
        )

    @app.command(
        name="bound-respond",
        help="Decide a commit-bound approval revision." + BOUND_HELP,
    )
    def bound_respond(
        item: str,
        revision: str = typer.Option(..., "--revision"),
        decision: str = typer.Option(..., "--decision", help="approve or reject"),
        comments: str = typer.Option("", "--comments"),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.inbox import bound_inbox_command

        bound_inbox_command(
            environment,
            diagnostics,
            namespace,
            item,
            None,
            None,
            as_json,
            (revision, decision, comments),
        )

    @app.command(
        name="launchable-graphs",
        help="List active graphs or inspect inputs and topology.",
    )
    def launchable_graphs(
        graph: Annotated[str | None, typer.Argument(help="Graph to inspect.")] = None,
        state_dir: StateDir = None,
        graph_version: str | None = typer.Option(
            None,
            "--graph-version",
            help=GRAPH_VERSION_HELP + " Inspect without changing the default.",
        ),
        topology: bool = typer.Option(
            False, "--topology", help="Show nodes and edges for --graph-version."
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(
            None, "--limit", help="Registry names per page (1-100)."
        ),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.launchable_graphs import launchable_command

        launchable_command(
            profile(state_dir),
            diagnostics,
            graph,
            graph_version,
            namespace,
            limit,
            cursor,
            as_json,
            topology,
        )

    rotation_app = typer.Typer(no_args_is_help=True)
    app.add_typer(
        rotation_app, name="rotation", help="Inspect Personal graph rotation."
    )

    @rotation_app.command(name="show")
    def rotation_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.graphs import graph_state_command

        graph_state_command(
            profile(state_dir), diagnostics, namespace, graph, as_json, rotation=True
        )

    state_app = typer.Typer(no_args_is_help=True)
    app.add_typer(state_app, name="state", help="Inspect Personal graph state.")

    @state_app.command(name="show")
    def state_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.graphs import graph_state_command

        graph_state_command(
            profile(state_dir), diagnostics, namespace, graph, as_json, rotation=False
        )

    @app.command(
        name="run",
        short_help="Deploy a graph, start it and wait for the saved result.",
        help="Statically compile Python or read JSON or YAML, deploy the graph, "
        "start that exact version and wait for the saved result. A new deployment "
        "changes the graph default. Use kora up for a local service." + PATCH_HELP,
    )
    def run_graph(
        path: Path,
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        idempotency_key: str | None = typer.Option(
            None, "--idempotency-key", help=START_KEY_HELP
        ),
        param: Annotated[
            list[str] | None,
            typer.Option("--param", metavar="KEY=JSON", help="Repeat for each input."),
        ] = None,
        timeout: WaitTimeout = None,
        rotation_target: str | None = typer.Option(None, "--rotation-target"),
        allow_unenforced_secrets: bool = typer.Option(
            False, "--allow-unenforced-secrets"
        ),
        as_json: bool = typer.Option(
            False, "--json", help="Include run identity and usage."
        ),
    ) -> None:
        from kora.cli.graphs import TriggerOptions, trigger_command

        trigger_command(
            profile(state_dir),
            diagnostics,
            TriggerOptions(
                path,
                namespace,
                None,
                idempotency_key,
                allow_unenforced_secrets,
                tuple(param or ()),
                rotation_target_id=rotation_target,
                wait=True,
                timeout=timeout,
            ),
            as_json,
        )

    @app.command(
        name="trigger",
        help=(
            "Start a deployed graph with validated parameters. Replaying an accepted "
            "start with the same --idempotency-key and arguments returns the original "
            "pending receipt. Use kora runs or kora events for the current state. "
            "API003 validation failures do not consume the idempotency key."
        ),
    )
    def trigger(
        graph: str,
        state_dir: StateDir = None,
        wait: Wait = False,
        timeout: WaitTimeout = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        graph_version: str | None = typer.Option(
            None, "--graph-version", help=GRAPH_VERSION_HELP
        ),
        idempotency_key: str | None = typer.Option(
            None, "--idempotency-key", help=START_KEY_HELP
        ),
        param: Annotated[
            list[str] | None,
            typer.Option(
                "--param", help="A literal KEY=JSON value; repeat for each key."
            ),
        ] = None,
        rotation_target: str | None = typer.Option(None, "--rotation-target"),
        allow_unenforced_secrets: bool = typer.Option(
            False, "--allow-unenforced-secrets"
        ),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.graphs import TriggerOptions, trigger_command

        trigger_command(
            profile(state_dir),
            diagnostics,
            TriggerOptions(
                graph,
                namespace,
                graph_version,
                idempotency_key,
                allow_unenforced_secrets,
                tuple(param or ()),
                rotation_target_id=rotation_target,
                wait=wait,
                timeout=timeout,
            ),
            as_json,
        )

    @app.command(
        name="schedule",
        help=(
            "Set, show, pause or resume a cron schedule. "
            "kora schedule set requires --graph-version, --cron and --timezone. "
            "Updating a paused schedule with set keeps it paused until resume."
        ),
    )
    def schedule(
        action: str,
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        graph_version: str | None = typer.Option(
            None, "--graph-version", help=GRAPH_VERSION_HELP
        ),
        cron: str | None = typer.Option(
            None, "--cron", help="Five cron fields or a macro such as @daily."
        ),
        misfire: str | None = typer.Option(
            None, "--misfire", help="skip (default) or fire_once after downtime."
        ),
        misfire_grace: str | None = typer.Option(
            None,
            "--misfire-grace",
            help="Grace for skip in seconds (60–86400, default 300).",
        ),
        timezone: str | None = typer.Option(None, "--timezone", help="IANA time zone"),
        param: Annotated[
            list[str] | None,
            typer.Option("--param", metavar="KEY=JSON", help="Repeat for each input."),
        ] = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.schedule import schedule_command

        schedule_command(
            environment,
            diagnostics,
            namespace,
            action,
            graph,
            {
                "graph_version": graph_version,
                "cron": cron,
                "timezone": timezone,
                "misfire": misfire,
                "misfire_grace_seconds": misfire_grace,
            },
            tuple(param or ()),
            as_json,
        )

    @app.command(
        name="webhook",
        help=(
            "Set, show, pause or resume a webhook binding. "
            + WEBHOOK_HTTPS_HELP
            + " For graph and trigger_name use 1-64 lowercase ASCII letters, digits "
            "or underscores, starting with a letter. After set, keep the existing "
            "WEBHOOK_<binding_id> signing key in KORA_API_WEBHOOK_SECRETS. "
            "Create it with mode 0600 only if absent."
        ),
    )
    def webhook(
        action: str,
        graph: str,
        trigger_name: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.webhook import webhook_command

        webhook_command(
            environment, diagnostics, namespace, action, graph, trigger_name, as_json
        )

    @app.command(name="cancel", help="Cancel a run or preview the affected work.")
    def cancel(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        preview: bool = typer.Option(
            False, "--preview", help="Inspect without cancelling."
        ),
        cursor: str | None = typer.Option(None, "--cursor", help="Continue a preview."),
        revision: str | None = typer.Option(
            None, "--revision", help="Require this preview revision."
        ),
        reason: str | None = typer.Option(
            None,
            "--reason",
            help="Kept private and omitted from public events. Avoid secrets.",
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.run_cancellation import cancel_command

        cancel_command(
            environment,
            diagnostics,
            run,
            namespace,
            preview,
            cursor,
            revision,
            reason,
            as_json,
        )

    @app.command(
        name="cost",
        help=(
            "Inspect saved costs by attempt and model. Check even failed and cancelled "
            "runs. Early totals may be unsettled."
        ),
    )
    def cost(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.cost import cost_command

        cost_command(environment, diagnostics, run, namespace, as_json)

    @app.command(
        name="inputs",
        help=(
            "Preview saved run inputs. Limits are 16 KiB and 32 levels. "
            "Keep a local copy of large inputs for later comparison."
        ),
    )
    def inputs(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.events import inputs_command

        inputs_command(environment, diagnostics, run, namespace, as_json)

    @app.command(
        name="trace",
        help=(
            "Inspect an attempt with transcript access. Defaults to the latest "
            "failed attempt, or the latest attempt on a successful run."
        ),
    )
    def trace(
        run_id: str,
        attempt: str | None = typer.Option(
            None, "--attempt", help="Attempt ID from events."
        ),
        view: str = typer.Option(
            "outline",
            "--view",
            help="outline, prompt, validation, raw_output or turns.",
        ),
        cursor: str | None = typer.Option(None, "--cursor"),
        limit: str | None = typer.Option(
            None, "--limit", help="Turns per page (1-50)."
        ),
        max_bytes: str | None = typer.Option(
            None, "--max-bytes", help="1024-262144 bytes."
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.trace import trace_command

        trace_command(
            profile(state_dir),
            diagnostics,
            run_id,
            attempt,
            view,
            cursor,
            limit,
            max_bytes,
            namespace,
            as_json,
        )

    @app.command(
        name="patches",
        help=(
            "List Team Git patches. Use --attempt and --output to save a verified "
            "patch with transcript access. Review untrusted changes before use."
        ),
    )
    def patches(
        run_id: str,
        attempt: str | None = typer.Option(None, "--attempt", help="Patch attempt ID."),
        output: Annotated[
            Path | None,
            typer.Option("--output", help="New file for the complete patch."),
        ] = None,
        offset: str | None = typer.Option(
            None,
            "--offset",
            help="Read one page with --attempt and --json. Start at 0.",
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(
            False, "--json", help="Print the API response or saved patch metadata."
        ),
    ) -> None:
        from kora.cli.patches import patches_command

        patches_command(
            environment,
            diagnostics,
            run_id,
            attempt,
            output,
            offset,
            namespace,
            as_json,
        )

    worktrees = typer.Typer(help="Manage Kora worktrees on a personal service.")
    app.add_typer(worktrees, name="worktrees")

    @worktrees.command(
        name="prune",
        help="Remove Kora worktrees, branches and patches for finished runs.",
    )
    def prune_worktrees(
        older_than_seconds: int = typer.Option(
            0, "--older-than-seconds", min=0, max=2147483647
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Only count eligible worktrees."
        ),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.worktrees import prune_command

        prune_command(environment, diagnostics, older_than_seconds, dry_run, as_json)

    evaluations = typer.Typer(help="Check saved graph outputs against expected JSON.")
    app.add_typer(evaluations, name="eval")

    @evaluations.command(
        name="reports",
        help="List recorded staging evaluations or inspect a saved plan.",
    )
    def evaluation_reports(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        plan: str | None = typer.Option(None, "--plan"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.evaluations import reports_command

        reports_command(environment, diagnostics, graph, namespace, plan, as_json)

    @evaluations.command(
        name="action",
        help="Read a recorded staging command from stdin as JSON (up to 32 KiB).",
    )
    def evaluation_action(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.evaluations import action_command

        action_command(environment, diagnostics, graph, namespace, as_json)

    experiments = typer.Typer(
        help="Run a recorded support-topic experiment. "
        "Requires a recorded team installation. "
        "Set KORA_URL and KORA_TOKEN using team credentials."
    )
    app.add_typer(experiments, name="experiment")

    @experiments.command(
        name="show", help="Inspect staging intake or your blind queue."
    )
    def experiment_show(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        labels: bool = typer.Option(False, "--labels"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.experiments import experiment_command

        experiment_command(
            environment, diagnostics, graph, namespace, as_json, labels=labels
        )

    @experiments.command(
        name="action", help="Read a staging action from JSON on stdin."
    )
    def experiment_action(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.experiments import experiment_command

        experiment_command(
            environment, diagnostics, graph, namespace, as_json, labels=None
        )

    @evaluations.command(
        name="review",
        help=(
            "Read evidence or use --action with a JSON command on stdin. "
            "Assess a run, remark, propose a change or create a local graph_draft. "
            "Save judge_settings once per version. Assess can send the selected "
            "step data and incur charges. Set judge=false to skip the judge. "
            "Use judge_preflight before judge and judge_calibrate. "
            "Recorded comparisons allow up to 64 attempts and 400 events per run. "
            "Preview with matrix_preview. Live matrix_run sends reviewed "
            "inputs to a configured provider and requires spend authorization."
        ),
    )
    def review_run(
        run_id: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        action: bool = typer.Option(False, "--action"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.run_review import review_command

        review_command(
            operator_profile(None), diagnostics, run_id, namespace, action, as_json
        )

    @evaluations.command(
        name="compare",
        help=(
            "Compare two pinned versions using saved runs. Read the comparison "
            "request from standard input as JSON (up to 64 KiB and eight cases)."
        ),
    )
    def compare_evals(
        graph: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.eval_compare import compare_command

        compare_command(environment, diagnostics, graph, namespace, as_json)

    @app.command(
        name="result",
        help=(
            "Read a successful run's saved JSON output. For a failed run, "
            "inspect kora events, kora artifacts and kora inputs." + PATCH_HELP
        ),
    )
    def result(
        run: str,
        state_dir: StateDir = None,
        wait: Wait = False,
        timeout: WaitTimeout = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(
            False, "--json", help="Include run identity and usage."
        ),
    ) -> None:
        from kora.cli.events import result_command

        result_command(
            operator_profile(state_dir),
            diagnostics,
            run,
            namespace,
            as_json,
            wait=wait,
            timeout=timeout,
        )

    @app.command(
        name="session", help="Show the current user and accessible namespaces."
    )
    def session(
        cursor: str | None = typer.Option(
            None,
            "--cursor",
            help="Keep the same filters as the first page. The page size is fixed.",
        ),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.events import session_command

        session_command(environment, diagnostics, cursor, as_json)

    run_commands = typer.Typer(invoke_without_command=True, no_args_is_help=False)
    app.add_typer(
        run_commands,
        name="runs",
        help="List namespace runs, newest first. Supply each filter only once.",
    )

    @run_commands.command(
        name="resolve",
        help="Resolve an interrupted attempt. Retry can repeat external effects.",
    )
    def resolve(
        run: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        retry: bool = typer.Option(False, "--retry"),
        fail: bool = typer.Option(False, "--fail"),
        revision: str | None = typer.Option(None, "--revision"),
        attempt: str | None = typer.Option(None, "--attempt"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.run_cancellation import resolve_command

        resolve_command(
            operator_profile(state_dir),
            diagnostics,
            run,
            namespace,
            retry,
            fail,
            revision,
            attempt,
            as_json,
        )

    @run_commands.command(
        name="signal", help="Resume a waiting node with JSON from stdin."
    )
    def signal_run(
        run: str,
        node: str,
        event: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal_extensions import signal_command

        signal_command(
            operator_profile(state_dir),
            diagnostics,
            run,
            node,
            event,
            namespace,
            as_json,
        )

    @app.command(name="poll", help="Submit one trusted Personal poll item from stdin.")
    def poll(
        graph: str,
        version: str,
        sender: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.personal_extensions import poll_command

        poll_command(
            operator_profile(state_dir),
            diagnostics,
            graph,
            version,
            sender,
            namespace,
            as_json,
        )

    @app.command(
        name="extensions",
        help="Install or remove a trusted Personal module.",
    )
    def extensions(
        action: str,
        version: str,
        node: str,
        module: Annotated[Path | None, typer.Argument()] = None,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.output import invalid_argument
        from kora.cli.personal_extensions import install_command

        if action not in ("install", "remove"):
            invalid_argument("Choose install or remove.", as_json)
        install_command(
            profile(state_dir), version, node, module, None, action == "remove", as_json
        )

    @app.command(
        name="secrets",
        help="Set a Personal secret from stdin or remove it.",
    )
    def secrets(
        action: str,
        version: str,
        node: str,
        alias: str,
        state_dir: StateDir = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        from kora.cli.output import invalid_argument
        from kora.cli.personal_extensions import install_command

        if action not in ("set", "remove"):
            invalid_argument("Choose set or remove.", as_json)
        install_command(
            profile(state_dir), version, node, None, alias, action == "remove", as_json
        )

    @run_commands.callback()
    def runs(
        ctx: typer.Context,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        graph: str | None = typer.Option(None, "--graph"),
        target: str | None = typer.Option(None, "--target"),
        status: str | None = typer.Option(None, "--status"),
        since: str | None = typer.Option(
            None, "--since", help="Created at or after this UTC timestamp."
        ),
        until: str | None = typer.Option(
            None, "--until", help="Created before this UTC timestamp."
        ),
        limit: str | None = typer.Option(
            None, "--limit", help="Page size from 1 to 100 (default 50)."
        ),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.run_list import runs_command

        if ctx.invoked_subcommand is not None:
            if as_json or any(
                value is not None
                for value in (
                    state_dir,
                    namespace,
                    graph,
                    target,
                    status,
                    since,
                    until,
                    limit,
                    cursor,
                )
            ):
                from kora.cli.output import invalid_argument

                invalid_argument("Pass options after the runs subcommand.", as_json)
            return

        runs_command(
            operator_profile(state_dir),
            diagnostics,
            namespace,
            graph,
            target,
            status,
            since,
            until,
            limit,
            cursor,
            as_json,
        )

    @app.command(name="events", help="Read a finite page of saved run events.")
    def events(
        run: str,
        state_dir: StateDir = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        follow: bool = typer.Option(
            False, "--follow", help="Unavailable in this profile."
        ),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.events import events_command

        events_command(
            profile(state_dir),
            diagnostics,
            run,
            namespace,
            limit,
            cursor,
            follow,
            as_json,
        )

    @app.command(name="actions", help="List external action status for a run.")
    def actions(
        run: str,
        state_dir: StateDir = None,
        lookup: str | None = typer.Option(
            None, "--lookup", help="Read a saved publication by intent digest."
        ),
        receipt: bool = typer.Option(
            False, "--receipt", help="Show the complete JSON receipt page."
        ),
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.action_status import actions_command

        actions_command(
            operator_profile(state_dir),
            diagnostics,
            run,
            namespace,
            limit,
            cursor,
            as_json or receipt,
            lookup,
        )

    @app.command(
        name="artifacts",
        short_help="List published artifact metadata for a run.",
        help="List published artifact metadata for a run." + PATCH_HELP,
    )
    def artifacts(
        run: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.artifacts import artifacts_command

        artifacts_command(
            environment, diagnostics, run, namespace, limit, cursor, as_json
        )

    @app.command(
        name="artifact", help="Inspect metadata and bounded preview for an artifact."
    )
    def artifact(
        artifact_id: str,
        namespace: str | None = typer.Option(None, "--namespace"),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.artifacts import artifact_command

        artifact_command(environment, diagnostics, artifact_id, namespace, as_json)

    @app.command(
        name="lineage", help="Traverse upstream or downstream artifact lineage."
    )
    def lineage(
        artifact_id: str,
        direction: Annotated[
            LineageDirectionOption,
            typer.Option(
                "--direction", metavar="DIRECTION", help="upstream or downstream"
            ),
        ],
        namespace: str | None = typer.Option(None, "--namespace"),
        limit: str | None = typer.Option(None, "--limit"),
        cursor: str | None = typer.Option(None, "--cursor", help=CURSOR_HELP),
        as_json: bool = typer.Option(False, "--json", help="Print the API response."),
    ) -> None:
        from kora.cli.artifacts import lineage_command

        lineage_command(
            environment,
            diagnostics,
            artifact_id,
            "upstream"
            if direction is LineageDirectionOption.UPSTREAM
            else "downstream",
            namespace,
            limit,
            cursor,
            as_json,
        )

    @app.command(
        name="open",
        help="Open the console or a run in your browser.",
    )
    def open_console(
        run: Annotated[
            str | None, typer.Argument(help="Run to open after sign-in.")
        ] = None,
        namespace: str | None = typer.Option(None, "--namespace"),
        state_dir: StateDir = None,
        browser: str | None = typer.Option(
            None,
            "--browser",
            help="Trusted browser name or absolute path (KORA_BROWSER).",
        ),
        no_open: bool = typer.Option(
            False, "--no-open", help="Print only the private one-time sign-in URL."
        ),
    ) -> None:
        from kora.cli.open_console import open_console_command

        open_console_command(
            operator_profile(state_dir),
            diagnostics,
            run,
            namespace,
            browser=browser,
            no_open=no_open,
        )

    @app.command(
        name="mcp",
        help="Serve the Kora MCP tools over stdio. "
        "Set KORA_MCP_TOKEN for authentication. Use kora_session on the "
        "operating server to discover accessible namespaces.",
    )
    def serve_mcp_command(
        server: Annotated[McpServerName, typer.Option("--server")],
        url: str | None = typer.Option(None, "--url"),
    ) -> None:
        serve_mcp(environment, diagnostics, server, url)

    @app.command(
        name="conformance", help="Check an installed provider or resume local cleanup."
    )
    def check_conformance(
        protocol: str,
        name: str,
        config: str | None = typer.Option(None, "--config"),
        fixtures: str | None = typer.Option(None, "--fixtures"),
        fixture_data: str | None = typer.Option(None, "--fixture-data"),
        harness_output_profile: str | None = typer.Option(
            None,
            "--harness-output-profile",
            help="Select tool-channel (default) or terminal-text for a harness.",
        ),
    ) -> None:
        conformance(
            diagnostics,
            protocol,
            name,
            config,
            fixtures,
            fixture_data,
            harness_output_profile,
        )

    @app.command(
        name="doctor",
        help="Check the local installation prerequisites.",
    )
    def check_installation(
        as_json: bool = typer.Option(False, "--json"),
        personal: bool = typer.Option(
            False,
            "--personal",
            help="Check the personal installation, agent binary and service.",
        ),
        state_dir: StateDir = None,
        path: str | None = typer.Argument(
            None, help="Executable path with --claude or --pi."
        ),
        codex: str | None = typer.Option(
            None, "--codex", help="Native Codex path for --personal."
        ),
        pi: bool = typer.Option(False, "--pi", help="Check Pi for --personal."),
        claude: bool = typer.Option(
            False, "--claude", help="Check Claude Code for --personal."
        ),
        state_root: str | None = typer.Option(
            None,
            "--state-root",
            help="Local runner directory with runner.json. "
            "This check does not apply to the personal API working directory "
            "or .kora-data.",
        ),
    ) -> None:
        from kora.cli.output import invalid_argument

        if personal and state_root is not None:
            invalid_argument(
                "Use --state-dir with --personal. Omit --state-root.", as_json
            )
        if not personal and (
            state_dir is not None or codex is not None or pi or claude
        ):
            invalid_argument(
                "--state-dir, --codex, --pi and --claude require --personal.", as_json
            )
        settings = doctor_settings if doctor_settings is not None else DoctorSettings()
        doctor(
            diagnostics,
            agent_profile(state_dir, claude, pi, path, as_json),
            replace(settings, personal=personal, codex=codex, pi=pi, claude=claude),
            as_json,
            None if state_root is None else str(Path(state_root).absolute()),
        )

    enforce_single_values(app)
    return app


def _json_requested(argv: Sequence[str]) -> bool:
    args = argv[1:] if argv and argv[0] == "--" else argv
    return "--json" in (args[: args.index("--")] if "--" in args else args)


def run_application(
    app: typer.Typer, argv: Sequence[str], diagnostics: ProcessDiagnostics
) -> int:
    command = typer.main.get_command(app)
    try:
        with command.make_context(PROGRAM, list(argv)) as context:
            command.invoke(context)
            if context.invoked_subcommand is None:
                write_usage(context.get_usage(), MISSING_COMMAND)
                return EXIT_USAGE
    except typer.Exit as exit_request:
        return exit_request.exit_code & EXIT_STATUS_MASK
    except typer.Abort:
        return EXIT_FAILURE
    except typer.TyperException as error:
        if _json_requested(argv):
            from kora.cli.output import write_argument_error

            field = "arguments"
            if isinstance(error, typer.BadParameter) and error.param is not None:
                field = error.param.name or field
            write_argument_error(
                f"Invalid or missing {field}. Check the command help.",
                details={"field_path": field, "rule": "invalid_arguments"},
            )
            return EXIT_USAGE
        if tuple(argv[:1]) == ("compile",) or tuple(argv[:2]) == ("--", "compile"):
            from kora.cli.compile import report_compile_argument

            missing_path = (
                isinstance(error, typer.BadParameter)
                and error.param is not None
                and error.param.name == "path"
            )
            report_compile_argument(
                diagnostics, "path" if missing_path else "arguments"
            )
            return EXIT_USAGE
        get_usage = getattr(getattr(error, "ctx", None), "get_usage", None)
        usage = str(get_usage()) if callable(get_usage) else ""
        message = error.format_message()
        if isinstance(error, typer.BadParameter) and not error.message:
            message = message.replace("\n\t", " ")
        write_usage(usage, message)
        return error.exit_code
    return EXIT_SUCCESS


class ThreadFailureHook:
    def __init__(self, log: ComponentLogger) -> None:
        self._log = log
        self._previous: Callable[[threading.ExceptHookArgs], object] | None = None

    def __enter__(self) -> "ThreadFailureHook":
        self._previous = threading.excepthook
        threading.excepthook = self._handle
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._previous is not None:
            threading.excepthook = self._previous

    def _handle(self, args: threading.ExceptHookArgs) -> None:
        if args.exc_value is not None:
            self._log.emit(THREAD_FAILED, exception=args.exc_value)


def exit_code_of(request: SystemExit) -> int:
    code = request.code
    if code is None:
        return EXIT_SUCCESS
    if isinstance(code, int):
        return code & EXIT_STATUS_MASK
    write_stderr(f"{truncate(escape_controls(str(code)))}\n")
    return EXIT_FAILURE


def silence_broken_stdout() -> int:
    devnull = os.open(os.devnull, os.O_WRONLY)
    if devnull != STDOUT_DESCRIPTOR:
        os.dup2(devnull, STDOUT_DESCRIPTOR)
        os.close(devnull)
    return EXIT_FAILURE


def flush_stdout(exit_code: int) -> int:
    stream = sys.stdout
    if stream is None:
        return exit_code
    try:
        stream.flush()
    except ValueError:
        return exit_code
    except OSError:
        silence_broken_stdout()
        return exit_code if exit_code != EXIT_SUCCESS else EXIT_FAILURE
    return exit_code


def main(
    argv: Sequence[str] | None = None,
    environ: Mapping[str, str] | None = None,
    application: typer.Typer | None = None,
    doctor_settings: DoctorSettings | None = None,
) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    environment = os.environ if environ is None else environ
    for component in (
        "api",
        "artifact_type.structured_output",
        "cel",
        "client",
        "conformance.lifetime",
        DATABASE_GROUP,
        "protocols.loading",
        "engine",
        "mcp",
        "scheduler",
    ):
        CATALOG.register_component(component)
    try:
        settings = read_logging_settings(environment, CATALOG.components())
    except LoggingConfigurationError as error:
        message = f"{CONFIGURATION_PREFIX}: {error.variable}: {error.reason}"
        if _json_requested(arguments):
            from kora.cli.output import write_argument_error

            write_argument_error(message, details={"field_path": error.variable})
        else:
            write_stderr(f"{message}\n")
        return EXIT_CONFIGURATION
    commands = arguments[1:] if arguments[:1] == ["--"] else arguments
    if (
        (commands or application is None)
        and (commands[0] if commands else None)
        not in {"api", "serve-team", "worker", "mcp", "db", "plugins", "conformance"}
        and LEVEL_VARIABLE not in environment
    ):
        settings = replace(settings, level=Level.ERROR)
    diagnostics = configure_process(CLI_COMPONENT, settings, new_instance_id(), utc_now)
    log = diagnostics.logger(CLI_COMPONENT, name="kora.cli")
    log.emit(PROCESS_STARTED)
    exit_code = EXIT_SOFTWARE
    try:
        with ThreadFailureHook(log), ExitStack() as scope:
            if (
                "KORA_STATE_DIR" in environment
                or commands[:2] == ["eval", "review"]
                or "KORA_PERSONAL_MANAGED" in environment
                or (
                    commands
                    and commands[0]
                    in {
                        "up",
                        "down",
                        "run",
                        "runs",
                        "actions",
                        "poll",
                        "extensions",
                        "secrets",
                        "preflight",
                        "deploy",
                        "result",
                        "open",
                        "setup",
                        "install-agent",
                        "update",
                        "demo",
                        "doctor",
                    }
                )
                or any(arg.split("=", 1)[0] == "--state-dir" for arg in commands)
            ):
                from kora.client.personal import personal_security

                scope.enter_context(personal_security(personal_access()))
            try:
                if application is None and arguments == ["--version"]:
                    application = build_app()
                exit_code = run_application(
                    application
                    or compose_application(environment, diagnostics, doctor_settings),
                    arguments,
                    diagnostics,
                )
            except KeyboardInterrupt:
                exit_code = EXIT_INTERRUPT
            except SystemExit as request:
                exit_code = exit_code_of(request)
            except BrokenPipeError:
                exit_code = silence_broken_stdout()
            except BaseException as error:
                log.emit(PROCESS_FAILED, exception=error, exit_code=EXIT_SOFTWARE)
                exit_code = EXIT_SOFTWARE
    finally:
        exit_code = flush_stdout(exit_code)
        log.emit(PROCESS_STOPPED, exit_code=exit_code)
        diagnostics.shutdown()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

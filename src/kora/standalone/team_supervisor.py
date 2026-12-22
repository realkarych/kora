import asyncio
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from kora.api.agent_execution import AgentExecutionRefused
from kora.cli.app import kora_version
from kora.db.identifiers import IdentifierGenerator
from kora.ir.graph_json import GraphValueRejected, ObjectReader
from kora.ir.json import JsonObject
from kora.ir.structured_output import StructuredOutputValidationError
from kora.models.first_agent import FirstAgentInstallation, FirstAgentProvider
from kora.models.workers import WorkerRegistration
from kora.observability import ProcessDiagnostics
from kora.plugins.harness.codex.app_server_errors import NativeErrorRefused
from kora.plugins.harness.codex.app_server_messages import MessageRefused
from kora.plugins.harness.codex.app_server_output import OutputRefused
from kora.plugins.harness.codex.app_server_rpc import RpcError
from kora.plugins.harness.codex.app_server_session import SessionRefused
from kora.plugins.harness.codex.app_server_startup import StartupError
from kora.plugins.harness.codex.app_server_tools import ToolRefused
from kora.plugins.harness.codex.app_server_turn import TurnError
from kora.plugins.harness.codex.app_server_usage import UsageError
from kora.plugins.harness.codex.chatgpt import ChatGPTRefused
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal import PersonalTurnError, joined, verified_copy
from kora.plugins.harness.codex.personal_result import PersonalResultError
from kora.plugins.harness.codex.team import TeamTurnRefused
from kora.plugins.harness.codex.usage_events import UsageEventRefused
from kora.plugins.harness.pi.personal import verified_pi_copy
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.runtime.local.team_codex import (
    MODEL,
    SANDBOX,
    IsolatedCodex,
    OfflineResponses,
    Sweep,
    TeamClosure,
)
from kora.plugins.runtime.local.team_pi import IsolatedPi
from kora.protocols.agent_session_snapshot import (
    StructuredCandidateMissing,
    checked_structured_output,
)
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import Clock
from kora.runner.channels import ChannelError
from kora.runner.filesystem import (
    DirectoryIdentity,
    FilesystemError,
    open_created_directory,
    open_local_directory,
)
from kora.runner.identity import NativeIdentityReader, complete_identity
from kora.runner.processes import ProcessError
from kora.standalone.agent_installation import AgentInstallation, InstallationRefused
from kora.standalone.personal_installation import (
    prepare_personal_files,
    selected_runtime,
)
from kora.standalone.team_worker import CancelledTurn, DispatchCancelled, TeamTurn

_FAILURES = (
    InstallationRefused,
    OSError,
    FilesystemError,
    ProcessError,
    ChannelError,
    ValidationError,
    ChatGPTRefused,
    NativeErrorRefused,
    MessageRefused,
    OutputRefused,
    RpcError,
    SessionRefused,
    StartupError,
    ToolRefused,
    TurnError,
    UsageError,
    UsageEventRefused,
    PersonalResultError,
    PersonalTurnError,
    TeamTurnRefused,
    StructuredCandidateMissing,
    StructuredOutputValidationError,
    GraphValueRejected,
    UnicodeError,
)


def _binary(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o500
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
    ):
        raise AgentExecutionRefused()
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns


def _inputs(
    payload: bytes,
    attempt: str,
    installation: FirstAgentInstallation,
    harness: Literal["codex", "pi"],
) -> tuple[str, JsonObject]:
    if len(payload) > 1 << 20:
        raise AgentExecutionRefused()
    request = ObjectReader(payload.decode()).object()
    config, rendered = request.get("config"), request.get("rendered")
    policy = request.get("execution_policy")
    denied = {"deny": ["*"]}
    if (
        request.get("attempt_id") != attempt
        or request.get("kind") != "agent"
        or request.get("render_profile") != "kora.literal-json.v1"
        or request.get("secret_aliases") != {}
        or request.get("resources") != []
        or request.get("protected_paths") != []
        or request.get("providers")
        != {
            "harness": installation.harness.record(harness),
            "runtime": installation.runtime.record("local"),
            "vcs": installation.vcs.record("git"),
        }
        or not isinstance(config, dict)
        or config.keys()
        != {"harness", "prompt", "workspace", "tool_policy", "output_schema"}
        or config["harness"] != harness
        or config["workspace"] != {"repo": "local"}
        or config["tool_policy"] != denied
        or not isinstance(policy, dict)
        or policy.get("values") != {"namespace": {}, "node": {"tool_policy": denied}}
        or not isinstance(rendered, dict)
    ):
        raise AgentExecutionRefused()
    prompt, schema = rendered.get("prompt"), config["output_schema"]
    if (
        not isinstance(prompt, str)
        or not isinstance(schema, dict)
        or schema.get("type") != "object"
    ):
        raise AgentExecutionRefused()
    return prompt, schema


@dataclass(slots=True, repr=False)
class _Supervisor:
    installation: FirstAgentInstallation
    registration: WorkerRegistration
    registry: Path
    directory: DirectoryIdentity
    runtime: IsolatedCodex | IsolatedPi
    binary: tuple[int, int, int, int]
    reader: NativeIdentityReader
    active: bool = False
    running: asyncio.Event | None = None

    def current(self) -> bool:
        process = self.reader.read(os.getpid()).process
        if (
            process is None
            or process.dead
            or not process.identity.leads_group
            or process.identity != self.registration.process
        ):
            return False
        try:
            if self.runtime.harness == "codex":
                try:
                    os.lstat("/private/etc/codex")
                except FileNotFoundError:
                    pass
                else:
                    return False
            directory = open_local_directory(self.registry)
            try:
                return directory.identity == self.directory and self.binary == _binary(
                    self.runtime.executable
                )
            finally:
                directory.close()
        except (AgentExecutionRefused, FilesystemError, OSError):
            return False

    def confirmed(
        self, installation: FirstAgentInstallation, registration: WorkerRegistration
    ) -> bool:
        return (
            self.active
            and self.installation == installation
            and self.registration == registration
            and registration.process.leads_group
            and self.current()
        )

    async def qualify(self) -> None:
        challenge = new_operation_id()
        schema: JsonObject = {
            "type": "object",
            "properties": {"challenge": {"type": "string"}},
            "required": ["challenge"],
            "additionalProperties": False,
        }

        async def probe() -> None:
            if not self.current():
                raise AgentExecutionRefused()

        deadline = asyncio.get_running_loop().time() + 30
        async with asyncio.timeout_at(deadline):
            result = await self.runtime.turn(
                "Kora offline qualification " + challenge,
                schema,
                deadline=deadline,
                stop=asyncio.Event(),
                confirm=self.current,
                authorize=probe,
                closure=None,
            )
        if (
            checked_structured_output(result).value != {"challenge": challenge}
            or result.harness != self.runtime.harness
            or result.installed_version
            != self.installation.harness.implementation_version
            or result.billing_class != "api_key"
            or not result.usage
            or any(
                row.model != MODEL or row.billing_class != "api_key"
                for row in result.usage
            )
            or not self.current()
        ):
            raise AgentExecutionRefused()
        self.active = True

    async def run(
        self,
        payload: bytes,
        grant: GrantBinding,
        history: GrantHistorySnapshot,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> TeamTurn | CancelledTurn:
        worker = self.registration
        if (
            not self.confirmed(self.installation, worker)
            or self.running is not None
            or grant.worker_id != worker.name
            or grant.incarnation_id != worker.incarnation_id
            or grant.execution_domain_id != worker.execution_domain_id
            or grant.lease_epoch != 1
            or grant.process != worker.process
            or grant.process is None
            or not grant.process.leads_group
        ):
            raise AgentExecutionRefused()
        self.running = asyncio.Event()
        complete = False
        try:
            prompt, schema = _inputs(
                payload, history.attempt_id, self.installation, self.runtime.harness
            )
            closure = TeamClosure(
                registry=self.registry,
                grant=grant,
                history=history,
                attempt_id=history.attempt_id,
                sweep=Sweep(new_operation_id(), {}),
            )
            await joined(asyncio.to_thread(closure.reserve))
            cancelled = False

            async def dispatch() -> None:
                nonlocal cancelled
                try:
                    await authorize()
                except DispatchCancelled:
                    cancelled = True
                    raise

            try:
                result = await self.runtime.turn(
                    prompt,
                    schema,
                    deadline=deadline,
                    stop=stop,
                    confirm=lambda: self.active and self.current(),
                    authorize=dispatch,
                    closure=closure,
                )
            except (DispatchCancelled, PersonalTurnError):
                if (
                    not cancelled
                    or self.runtime.unresolved
                    or not closure.sweep.confirmed
                    or closure.evidence is None
                    or not self.confirmed(self.installation, worker)
                ):
                    raise AgentExecutionRefused() from None
                complete = True
                return CancelledTurn(closure.evidence)
            if closure.evidence is None or not self.confirmed(
                self.installation, worker
            ):
                raise AgentExecutionRefused()
            complete = True
            return TeamTurn(
                "sha256:" + sha256(payload).hexdigest(), MODEL, result, closure.evidence
            )
        except _FAILURES:
            raise AgentExecutionRefused() from None
        finally:
            if not complete:
                self.active = False
            self.running.set()
            self.running = None


async def _verify_release(clock: Clock, diagnostics: ProcessDiagnostics) -> None:
    verifier = AgentInstallation(clock, diagnostics)
    try:
        interpreter, library = selected_runtime()
        files = await joined(
            asyncio.to_thread(
                prepare_personal_files, Path(sys.prefix), interpreter, library
            )
        )
        if Path(__file__) != Path(
            files.site
        ) / "kora/standalone/team_supervisor.py" or not {
            "kora/standalone/team_supervisor.py",
            "kora/standalone/team_service.py",
            "kora/standalone/team_worker.py",
            "kora/plugins/harness/codex/team.py",
            "kora/plugins/harness/pi/personal.py",
            "kora/plugins/harness/pi/personal_stream.py",
            "kora/plugins/harness/pi/team.py",
            "kora/plugins/runtime/local/team_codex.py",
            "kora/plugins/runtime/local/team_pi.py",
        } <= {member.path for member in files.members}:
            raise AgentExecutionRefused()
        await verifier.verify(files)
    finally:
        await verifier.close()


def qualify_offline_codex(
    worker: str,
    ids: IdentifierGenerator,
    executable: Path,
    registry: Path,
    responses: OfflineResponses,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
) -> AbstractAsyncContextManager[_Supervisor]:
    return _qualify_offline(
        "codex", worker, ids, executable, registry, responses, clock, diagnostics
    )


def qualify_offline_pi(
    worker: str,
    ids: IdentifierGenerator,
    executable: Path,
    registry: Path,
    responses: OfflineResponses,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
) -> AbstractAsyncContextManager[_Supervisor]:
    return _qualify_offline(
        "pi", worker, ids, executable, registry, responses, clock, diagnostics
    )


@asynccontextmanager
async def _qualify_offline(
    harness: Literal["codex", "pi"],
    worker: str,
    ids: IdentifierGenerator,
    executable: Path,
    registry: Path,
    responses: OfflineResponses,
    clock: Clock,
    diagnostics: ProcessDiagnostics,
) -> AsyncGenerator[_Supervisor]:
    def selected(version: str) -> FirstAgentProvider:
        return FirstAgentProvider(
            selection_id=ids.new(), selection_revision=1, implementation_version=version
        )

    if (
        sys.platform != "darwin"
        or os.uname().machine != "arm64"
        or not Path(SANDBOX).is_file()
    ):
        raise AgentExecutionRefused()
    reader = NativeIdentityReader()
    process = reader.read(os.getpid()).process
    if (
        process is None
        or process.dead
        or not complete_identity(process.identity)
        or not process.identity.leads_group
    ):
        raise AgentExecutionRefused()
    root = Path(tempfile.mkdtemp(prefix="kora-team-")).resolve()
    if harness == "pi":
        runtime = IsolatedPi(root / "pi", responses, clock)
        harness_version, copy = PI_SUITE_VERSION, verified_pi_copy
    else:
        runtime = IsolatedCodex(root / "codex", responses, clock)
        harness_version, copy = CODEX_VERSION, verified_copy
    try:
        try:
            await _verify_release(clock, diagnostics)
            directory = open_created_directory(registry)
            directory.close()
            location = directory.identity
            domain = (
                "domain-"
                + sha256(f"{location.device}:{location.inode}".encode()).hexdigest()
            )
            version = kora_version()
            installation = FirstAgentInstallation(
                execution_domain_id=domain,
                runtime=selected(version),
                vcs=selected(version),
                harness=selected(harness_version),
            )
            registration = WorkerRegistration(
                name=worker,
                incarnation_id=ids.new(),
                runtime="local",
                execution_domain_id=domain,
                version=version,
                capacity=1,
                process=process.identity,
            )
            await joined(asyncio.to_thread(copy, executable, root))
            supervisor = _Supervisor(
                installation,
                registration,
                registry,
                location,
                runtime,
                _binary(runtime.executable),
                reader,
            )
            await supervisor.qualify()
        except _FAILURES:
            raise AgentExecutionRefused() from None
        try:
            yield supervisor
        finally:
            supervisor.active = False
            if supervisor.running is not None:
                await joined(supervisor.running.wait())
    finally:
        if not runtime.unresolved:
            await joined(asyncio.to_thread(shutil.rmtree, root))

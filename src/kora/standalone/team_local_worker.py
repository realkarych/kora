import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path

from pydantic import ValidationError

from kora.client.errors import ApiError, ClientError
from kora.ir import ErrorClass
from kora.ir.json import JsonObject, JsonShapeError
from kora.ir.node import ExecutionFailureReason
from kora.ir.vcs_ref import VcsRef, checked_projection
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import PersonalRequest
from kora.models.graphs import OpaqueObject
from kora.models.team_http_worker import (
    WorkerAgentResultPayload,
    WorkerCommandResult,
    WorkerErrorValue,
)
from kora.models.worker_claims import WorkerClaim
from kora.observability import ProcessDiagnostics, SecretAdmissionError
from kora.plugins.harness.claude.personal import claude_launch, run_gated_claude_turn
from kora.plugins.harness.claude.personal_stream import MODEL as CLAUDE_MODEL
from kora.plugins.harness.codex.launch_configuration import (
    PROVIDER_KEY,
    CodexLaunchProfile,
)
from kora.plugins.harness.codex.personal import (
    CODEX_HOST_NAME,
    TURN_FAILURES,
    PersonalTurnError,
    personal_launch,
    personal_process,
    run_gated_chatgpt_turn,
    verify_binary,
)
from kora.plugins.harness.codex.personal_result import (
    CodexUsageSink,
    PersonalResult,
    PersonalResultError,
    prepare_agent_artifacts,
    prepare_personal_result,
)
from kora.plugins.harness.pi.personal import pi_launch, run_gated_pi_turn
from kora.plugins.harness.workspace import AgentWorkspace
from kora.plugins.runtime.local.team_codex import MARKER, MODEL, Sweep, TeamClosure
from kora.plugins.runtime.local.team_pi import PROVIDER as PI_PROVIDER
from kora.plugins.runtime.local.team_pi import PROVIDER_KEY as PI_KEY
from kora.plugins.vcs.git.personal import WorktreeError
from kora.protocols.evidence import EvidenceScope
from kora.protocols.identity import ProcessIdentity
from kora.protocols.lifetime import EnvironmentVariable, ProcessLaunch, new_operation_id
from kora.protocols.time import Clock
from kora.runner.filesystem import (
    FilesystemError,
    open_created_directory,
    open_local_directory,
    read_private_file,
)
from kora.runner.identity import IdentityState, NativeIdentityReader, complete_identity
from kora.standalone.personal_repositories import (
    PersonalRepositories,
    RepositoryConfigurationError,
)
from kora.standalone.report_process import (
    CommandTimeout,
    ReportInvalid,
    ReportProcessError,
    run_report,
    run_trusted,
)
from kora.standalone.team_harness import TeamHarness, supported_team_harness
from kora.standalone.team_http_worker_loop import (
    HttpWorkerConfigError,
    WorkerExecutionOutcome,
    WorkerExecutionRefused,
)
from kora.standalone.team_local_inputs import LocalRequest

_PROFILE = CodexLaunchProfile(MODEL, "https://api.openai.com/v1", "workspace-write")


def _read(directory: Path, name: str, limit: int) -> str:
    with closing(open_local_directory(directory)) as anchor:
        return read_private_file(anchor, name, limit).decode().strip()


def _copy(source: Path, root: Path, *, directory: Path, harness: TeamHarness) -> Path:
    paths = [(source, harness)]
    if harness == "codex":
        paths.append((source.with_name(CODEX_HOST_NAME), CODEX_HOST_NAME))
    for path, name in paths:
        size = path.lstat().st_size
        if not 0 < size <= 512 * 1024**2:
            raise PersonalTurnError("binary_mismatch")
        verify_binary(path, root / name, size, _read(directory, name + ".sha256", 128))
    return root / harness


def _launch(
    executable: Path,
    home: Path,
    root: Path,
    workspace: AgentWorkspace,
    *,
    directory: Path,
    key: str,
    schema: JsonObject,
    marker: EnvironmentVariable,
) -> ProcessLaunch:
    if executable.name == "claude":
        profile = home / ".claude"
        profile.mkdir(mode=0o700)
        if workspace.mcp:
            config_path = profile / "mcp.json"
            config_path.touch(mode=0o600)
            config_path.write_text(_read(directory, "mcp.json", 65536))
        launch = claude_launch(
            executable, profile, root, workspace, output_schema=schema, team=True
        )
        variable = "ANTHROPIC_API_KEY"
    elif executable.name == "pi":
        launch = pi_launch(executable, directory, root, workspace, team=True)
        variable = PI_KEY
        (root / "agent" / "models.json").write_bytes(
            canonical_bytes(
                {
                    "providers": {
                        PI_PROVIDER: {
                            "api": "openai-responses",
                            "baseUrl": _PROFILE.base_url,
                            "apiKey": f"${PI_KEY}",
                            "models": [{"id": MODEL}],
                        }
                    }
                }
            )
        )
    else:
        launch = personal_launch(executable, home, root, workspace, team=True)
        variable = PROVIDER_KEY
        config = f'model = "{MODEL}"\n' + _PROFILE.provider_config()
        if workspace.mcp and (directory / "mcp.toml").exists():
            config += _read(directory, "mcp.toml", 65536) + "\n"
        (home / "config.toml").write_text(config)
    return ProcessLaunch.model_validate(
        {
            **launch.model_dump(),
            "environment": (
                *launch.environment,
                marker,
                EnvironmentVariable(name=variable, value=key),
            ),
        }
    )


@dataclass(frozen=True, slots=True, repr=False)
class LocalWorker:
    registry: Path
    process: ProcessIdentity
    repositories: PersonalRepositories
    harness: TeamHarness
    agent_dir: Path | None
    executable: Path | None
    clock: Clock
    diagnostics: ProcessDiagnostics

    def _unstarted(self, closure: TeamClosure) -> None:
        closure.reserve()
        closure.not_started(self.clock.now())

    async def _agent(
        self,
        claim: WorkerClaim,
        request: PersonalRequest,
        sink: CodexUsageSink,
        closure: TeamClosure,
        marker: EnvironmentVariable,
        authorize: Callable[[], Awaitable[None]],
        deadline: float,
        stop: asyncio.Event,
    ) -> tuple[PersonalResult, bytes | None, VcsRef | None]:
        directory = self.agent_dir
        repo = None
        worktree = None
        started = self.clock.monotonic_ns()
        try:
            if directory is None or self.executable is None:
                raise PersonalTurnError("agent_unavailable")
            key = _read(directory, "api-key", 4096)
            if not key.isascii() or not key.isprintable() or " " in key:
                raise PersonalTurnError("agent_unavailable")
            if request.repository is not None:
                repo, worktree = await self.repositories.prepare(
                    request.repository,
                    claim.attempt_id,
                    stop=stop,
                    deadline=deadline,
                    change=request.change,
                    patch_sha256=request.patch_sha256,
                )
            secret = self.diagnostics.register_secret(key)
        except (
            OSError,
            FilesystemError,
            WorktreeError,
            PersonalTurnError,
            SecretAdmissionError,
            UnicodeError,
            asyncio.CancelledError,
        ):
            await asyncio.to_thread(self._unstarted, closure)
            raise

        def launch(
            executable: Path, home: Path, root: Path, workspace: AgentWorkspace
        ) -> ProcessLaunch:
            return _launch(
                executable,
                home,
                root,
                workspace,
                directory=directory,
                key=key,
                schema=request.schema,
                marker=marker,
            )

        digest = "sha256:" + sha256(request.payload).hexdigest()
        try:
            async with personal_process(
                separate_stdin=self.harness in ("pi", "claude"),
                executable=self.executable,
                profile=None,
                copy=partial(_copy, directory=directory, harness=self.harness),
                build_launch=launch,
                deadline=deadline,
                stop=stop,
                closure=closure,
                worktree=worktree,
                search_path=self.repositories.search_path,
            ) as (gate, home, root, workspace):
                if self.harness in ("pi", "claude"):
                    if self.harness == "claude":
                        model = CLAUDE_MODEL
                        session = await run_gated_claude_turn(
                            gate,
                            workspace=workspace,
                            prompt=request.prompt,
                            output_schema=request.schema,
                            sink=sink,
                            deadline=deadline,
                            stop=stop,
                            closure=closure,
                            authorize=authorize,
                        )
                    else:
                        model = MODEL
                        session = await run_gated_pi_turn(
                            gate,
                            prompt=request.prompt,
                            output_schema=request.schema,
                            sink=sink,
                            deadline=deadline,
                            stop=stop,
                            closure=closure,
                            authorize=authorize,
                            mcp=workspace.mcp,
                            images=len(workspace.images),
                        )
                    if (
                        session.billing_class != "api_key"
                        or session.usage != sink.ledger.rows()
                        or session.usage_coverage
                        != sink.ledger.coverage(result_seen=True)
                        or any(
                            row.model != model or row.billing_class != "api_key"
                            for row in session.usage
                        )
                    ):
                        raise PersonalResultError()
                    result = prepare_agent_artifacts(
                        session,
                        model=model,
                        price=claim.price_table,
                        worker_id=claim.current_grant.worker_id,
                        attempt_id=claim.attempt_id,
                        node_path=claim.node_path,
                        request_digest=digest,
                        duration_ms=(self.clock.monotonic_ns() - started) // 1_000_000,
                    )
                else:
                    turn = await run_gated_chatgpt_turn(
                        gate,
                        home=home,
                        workspace=workspace,
                        scratch=root / "scratch",
                        prompt=request.prompt,
                        output_schema=request.schema,
                        sink=sink,
                        deadline=deadline,
                        stop=stop,
                        closure=closure,
                        profile=_PROFILE,
                        authorize=authorize,
                    )
                    result = prepare_personal_result(
                        turn,
                        sink.ledger,
                        billing="api_key",
                        price=claim.price_table,
                        worker_id=claim.current_grant.worker_id,
                        attempt_id=claim.attempt_id,
                        node_path=claim.node_path,
                        request_digest=digest,
                        duration_ms=(self.clock.monotonic_ns() - started) // 1_000_000,
                    )
        finally:
            secret.release()
        patch = None
        change = None
        if repo is not None and worktree is not None:
            patch, change = await repo.save_change(
                worktree.root,
                deadline=deadline,
                stop=stop,
                publish=claim.publishes_change,
            )
        return result, patch, change

    async def execute_local(
        self,
        claim: WorkerClaim,
        request: LocalRequest,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> WorkerExecutionOutcome:
        sweep = Sweep(new_operation_id(), {})
        closure = TeamClosure(
            registry=self.registry,
            grant=claim.current_grant,
            history=claim.grant_history,
            attempt_id=claim.attempt_id,
            sweep=sweep,
        )
        marker = EnvironmentVariable(name=MARKER, value=sweep.marker)
        sink = CodexUsageSink()
        sink.billing = "api_key"
        sink.message = f"{self.harness}-team-turn"
        error: WorkerErrorValue = "artifact_invalid"
        unavailable = False
        try:
            await asyncio.to_thread(
                NativeIdentityReader().command_prelaunch,
                sweep.baseline,
                self.clock.monotonic_ns() + 5_000_000_000,
            )
            if request.command is not None and request.command.command is not None:
                await authorize()
                data, duration = await run_trusted(
                    claim,
                    request.command.command,
                    request.command.summaries,
                    self.repositories,
                    deadline,
                    stop,
                    closure,
                    marker,
                )
                return WorkerExecutionOutcome(
                    command=WorkerCommandResult(
                        output=data.decode(), duration_ms=duration
                    ),
                    closure=closure.evidence,
                )
            if request.stdin is not None:
                started = self.clock.monotonic_ns()
                data = await run_report(
                    payload=request.stdin,
                    deadline=deadline,
                    stop=stop,
                    closure=closure,
                    builtin=request.builtin,
                    marker=marker,
                )
                return WorkerExecutionOutcome(
                    command=WorkerCommandResult(
                        output=data.decode(),
                        duration_ms=(self.clock.monotonic_ns() - started) // 1_000_000,
                    ),
                    closure=closure.evidence,
                )
            if request.agent is not None:
                result, patch, change = await self._agent(
                    claim,
                    request.agent,
                    sink,
                    closure,
                    marker,
                    authorize,
                    deadline,
                    stop,
                )
                return WorkerExecutionOutcome(
                    result=WorkerAgentResultPayload(
                        summary=OpaqueObject(result.summary),
                        session=OpaqueObject(result.session),
                        model=result.model,
                        source_binding_digest=result.source_binding_digest,
                    ),
                    usage=result.usage,
                    usage_coverage=result.usage_coverage,
                    closure=closure.evidence,
                    patch=patch,
                    change=OpaqueObject(checked_projection(change)) if change else None,
                )
            await asyncio.to_thread(self._unstarted, closure)
        except (TimeoutError, CommandTimeout):
            error = "timeout"
        except ReportInvalid:
            error = "artifact_invalid"
        except ReportProcessError as failure:
            unavailable = (
                failure.execution_reason == ExecutionFailureReason.WORKSPACE_UNAVAILABLE
            )
            error = "artifact_invalid" if unavailable else "command_failed"
        except PersonalResultError as failure:
            mapping: dict[ErrorClass, WorkerErrorValue] = {
                ErrorClass.HARNESS_ERROR: "harness_error",
                ErrorClass.CONFIG_ERROR: "config_error",
                ErrorClass.PROVIDER_LIMITED: "provider_limited",
            }
            error = mapping.get(failure.error_class, "artifact_invalid")
        except WorktreeError:
            unavailable = True
            error = "artifact_invalid"
        except (ValidationError, UnicodeError):
            error = "artifact_invalid"
        except (
            ApiError,
            ClientError,
            WorkerExecutionRefused,
            FilesystemError,
            OSError,
            SecretAdmissionError,
        ):
            error = "infrastructure"
        except (PersonalTurnError, *TURN_FAILURES):
            error = "harness_error"
        evidence = closure.evidence
        if (
            evidence is not None
            and evidence.runtime is not None
            and evidence.runtime.scope == EvidenceScope.NO_RUNNER_STARTED
        ):
            error = (
                "harness_error"
                if claim.execution_context.kind == "agent"
                else "artifact_invalid"
            )
        elif stop.is_set():
            error = "infrastructure"
        return WorkerExecutionOutcome(
            error_class=error,
            workspace_unavailable=unavailable
            and error in ("artifact_invalid", "harness_error"),
            closure=closure.evidence,
            usage=sink.ledger.rows(),
            usage_coverage=sink.ledger.coverage(result_seen=False)
            if request.agent
            else None,
        )


def open_local_worker(
    environment: Mapping[str, str],
    diagnostics: ProcessDiagnostics,
    clock: Clock,
    *,
    claude: bool = False,
) -> LocalWorker:
    try:
        claude_path = environment.get("KORA_PERSONAL_CLAUDE")
        harness = environment.get(
            "KORA_WORKER_HARNESS",
            "claude" if claude or claude_path is not None else "codex",
        )
        if not supported_team_harness(harness) or (claude and harness != "claude"):
            raise HttpWorkerConfigError("invalid_harness")
        state = Path(
            environment.get(
                "KORA_WORKER_STATE_DIR", str(Path.home() / ".kora-team-worker")
            )
        )
        directory = (
            Path(environment["KORA_WORKER_AGENT_DIR"])
            if "KORA_WORKER_AGENT_DIR" in environment
            else None
        )
        override = environment.get(
            "KORA_WORKER_EXECUTABLE", claude_path if harness == "claude" else None
        )
        executable = None if directory is None else directory / harness
        if override is not None:
            executable = Path(override)
        if (
            not state.is_absolute()
            or (directory is not None and not directory.is_absolute())
            or (
                executable is not None
                and (directory is None or not executable.is_absolute())
            )
        ):
            raise HttpWorkerConfigError("invalid_worker_directory")
        with closing(open_created_directory(state)):
            pass
        repositories = PersonalRepositories.configured(
            environment.get(
                "KORA_TEAM_REPOSITORIES", environment.get("KORA_REPOSITORIES")
            ),
            environment.get("PATH", os.defpath),
            Path.home(),
            team=True,
            state=state,
            commands=environment.get("KORA_TEAM_COMMANDS"),
        )
        if os.getpgrp() != os.getpid():
            os.setpgid(0, 0)
        observation = NativeIdentityReader().read(os.getpid())
        process = observation.process
        if (
            observation.state != IdentityState.PRESENT
            or process is None
            or process.dead
            or not complete_identity(process.identity)
            or not process.identity.leads_group
        ):
            raise HttpWorkerConfigError("invalid_worker_identity")
        return LocalWorker(
            state / "registry",
            process.identity,
            repositories,
            harness,
            directory,
            executable,
            clock,
            diagnostics,
        )
    except (
        OSError,
        FilesystemError,
        RepositoryConfigurationError,
        JsonShapeError,
        UnicodeError,
    ):
        raise HttpWorkerConfigError("invalid_worker_configuration") from None

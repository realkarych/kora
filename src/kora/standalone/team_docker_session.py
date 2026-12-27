import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import ValidationError

from kora.ir.node import ErrorClass
from kora.models.first_agent import PersonalRequest
from kora.models.graphs import OpaqueObject
from kora.models.team_http_worker import WorkerAgentResultPayload, WorkerErrorValue
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.claude.personal_stream import MODEL as CLAUDE_MODEL
from kora.plugins.harness.codex.personal_result import (
    PersonalResultError,
    prepare_agent_artifacts,
)
from kora.plugins.runtime.docker import DockerRuntime
from kora.plugins.runtime.docker.attach import DockerStreams
from kora.plugins.runtime.docker.profile import MODEL
from kora.protocols.common import ProtocolContext
from kora.protocols.evidence import ClosureEvidence
from kora.protocols.harness import SessionResult
from kora.protocols.identity import Handle
from kora.runner.native_io import observed
from kora.standalone.team_harness import TeamHarness
from kora.standalone.team_http_worker_loop import (
    WorkerExecutionOutcome,
    WorkerExecutionRefused,
)


@dataclass(frozen=True, slots=True, repr=False)
class AttachedTurn:
    harness: TeamHarness
    request: PersonalRequest
    loop: asyncio.AbstractEventLoop
    authorize: Callable[[], Awaitable[None]]

    async def run(
        self,
        runtime: DockerRuntime,
        handle: Handle,
        ctx: ProtocolContext,
        streams: DockerStreams,
        *,
        deadline: float,
        allowed: Callable[[], bool],
        verify_running: Callable[[Handle], None],
    ) -> None:
        dispatched = False
        stop = asyncio.Event()

        async def check_grant() -> None:
            await self.authorize()

        async def dispatch() -> None:
            nonlocal dispatched
            if dispatched or not allowed():
                raise WorkerExecutionRefused()
            await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(check_grant(), self.loop)
            )
            if not allowed():
                raise WorkerExecutionRefused()
            runtime.verify_dispatch(handle, ctx)
            verify_running(handle)
            dispatched = True

        task = asyncio.create_task(
            runtime.run_attached_session(
                handle,
                ctx,
                streams,
                harness=self.harness,
                prompt=self.request.prompt,
                schema=self.request.schema,
                deadline=deadline,
                stop=stop,
                confirm=allowed,
                authorize=dispatch,
            )
        )
        try:
            while not task.done():
                if not allowed():
                    stop.set()
                    raise WorkerExecutionRefused()
                await asyncio.wait({task}, timeout=0.1)
            task.result()
            if not dispatched:
                raise WorkerExecutionRefused()
        finally:
            stop.set()
            task.cancel()
            if await observed(task):
                raise asyncio.CancelledError


def team_outcome(
    claim: WorkerClaim,
    session: SessionResult,
    closure: ClosureEvidence,
    *,
    version: str,
    duration_ms: int,
    exit_code: int | None,
) -> WorkerExecutionOutcome:
    runtime = closure.runtime
    if runtime is None or runtime.container is None:
        raise WorkerExecutionRefused()
    container = runtime.container
    model = CLAUDE_MODEL if session.harness == "claude" else MODEL
    if (
        session.harness != claim.resolved_config.get("harness")
        or session.installed_version != version
        or session.billing_class != "api_key"
        or any(
            row.billing_class != "api_key" or row.model != model
            for row in session.usage
        )
    ):
        raise WorkerExecutionRefused()

    def failed(error: WorkerErrorValue) -> WorkerExecutionOutcome:
        return WorkerExecutionOutcome(
            error_class=error,
            closure=closure,
            usage=session.usage,
            usage_coverage=session.usage_coverage,
        )

    if (
        exit_code != 0
        or container.oom_killed
        or session.turns != 1
        or not session.denials_complete
        or session.denials.total
        or session.unconfirmed_calls.total
        or session.policy_bypass
    ):
        return failed("harness_error")
    try:
        artifacts = prepare_agent_artifacts(
            session,
            model=model,
            worker_id=claim.current_grant.worker_id,
            price=claim.price_table,
            attempt_id=claim.attempt_id,
            node_path=claim.node_path,
            duration_ms=duration_ms,
            request_digest=container.labels.request_digest,
            image_digest=container.image_digest,
        )
        result = WorkerAgentResultPayload(
            summary=OpaqueObject(artifacts.summary),
            session=OpaqueObject(artifacts.session),
            source_binding_digest=artifacts.source_binding_digest,
            model=artifacts.model,
        )
    except PersonalResultError as error:
        if error.error_class == ErrorClass.HARNESS_ERROR:
            return failed("harness_error")
        if error.error_class == ErrorClass.PROVIDER_LIMITED:
            return failed("provider_limited")
        if error.error_class == ErrorClass.CONFIG_ERROR:
            return failed("config_error")
        return failed("artifact_invalid")
    except ValidationError:
        return failed("artifact_invalid")
    return WorkerExecutionOutcome(
        result=result,
        closure=closure,
        usage=session.usage,
        usage_coverage=session.usage_coverage,
    )

import asyncio
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from kora.client import KoraClient
from kora.models.first_agent import FirstAgentInstallation, check_first_agent_request
from kora.models.worker_claims import WorkerClaimRequest
from kora.models.worker_history import WorkerHistoryQuery
from kora.models.workers import WorkerRegistration
from kora.observability import LoggingSettings, configure_process
from kora.plugins.runtime.local.configuration import LocalRuntimeConfiguration
from kora.plugins.runtime.local.first_agent import check_first_agent_intake
from kora.plugins.runtime.local.runtime import LocalRuntime, own_identity
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.first_agent import FirstAgentInputs
from kora.protocols.time import SystemClock
from kora.runner.identity import NativeIdentityReader
from kora.runner.registry import COMPONENT, FirstGrantHead, Unsubmitted


async def refused(
    runtime: LocalRuntime, inputs: FirstAgentInputs, ctx: ProtocolContext, code: str
) -> None:
    try:
        await check_first_agent_intake(runtime, inputs, ctx)
    except KoraProtocolError as error:
        observed = error.code
    else:
        raise AssertionError("an unbound first agent was accepted")
    assert observed == code


async def exercise(
    runtime: LocalRuntime, ctx: ProtocolContext, config: LocalRuntimeConfiguration
) -> None:
    stream = sys.stdin.buffer
    registration = WorkerRegistration.model_validate_json(stream.readline())
    original = own_identity(NativeIdentityReader())
    registration = registration.model_copy(
        update={"process": original, "execution_domain_id": runtime.execution_domain_id}
    )
    async with KoraClient(sys.argv[1], stream.readline().decode().strip()) as client:
        worker = await client.register_worker(registration)
        request = WorkerClaimRequest(
            runtime="local",
            incarnation_id=registration.incarnation_id,
            execution_domain_id=registration.execution_domain_id,
            max=1,
            claim_id="first-agent",
        )
        granted = await client.claim_worker(worker.worker_id, request)
        claim = granted.claim
        assert claim is not None
        page = await client.grant_history(
            claim.attempt_id,
            WorkerHistoryQuery(
                lease_epoch=claim.lease_epoch,
                dispatcher_id=claim.dispatcher_id,
                snapshot_version=1,
                snapshot_upper_epoch=claim.grant_history.upper_epoch,
                snapshot_count=claim.grant_history.count,
                snapshot_digest=claim.grant_history.digest,
                received_count=0,
                prefix_digest=claim.grant_history.seed(),
            ),
        )
        assert await client.claim_worker(worker.worker_id, request) == granted
    assert page.snapshot == claim.grant_history
    assert page.grants == (claim.current_grant,)
    assert claim.current_grant.worker_id == worker.worker_id
    assert claim.process is not None
    assert claim.process.leads_group
    assert claim.process == original
    sys.stdout.buffer.write(granted.model_dump_json().encode() + b"\n")
    sys.stdout.buffer.flush()
    install = FirstAgentInstallation.model_validate_json(stream.readline())
    digest = stream.readline().strip().decode()
    payload = stream.readline().removesuffix(b"\n")
    inputs = check_first_agent_request(
        claim,
        install,
        "Summarize the repository.",
        payload,
        size=len(payload),
        digest=digest,
    )
    value = claim.deadline.value
    ctx = replace(
        ctx,
        namespace_id=claim.namespace_id,
        run_id=claim.run_id,
        attempt_id=claim.attempt_id,
        request_digest=digest,
        deadline=None if value is None else value.deadline(),
    )
    key = runtime.key(claim.attempt_id, ctx)

    await refused(runtime, inputs, ctx, "registry_unavailable")
    assert runtime.registry.read(key) is None
    progress = await runtime.accept_grant_history(
        claim.attempt_id, claim.current_grant, page, ctx
    )
    assert progress.complete
    assert progress.accepted == claim.grant_history.tip()
    head = runtime.registry.read(key)
    assert isinstance(head, FirstGrantHead)
    assert isinstance(head.entry, Unsubmitted)
    assert head.entry.deadline == ctx.deadline
    assert head.first_grant.closure is None
    await check_first_agent_intake(runtime, inputs, ctx)
    assert (
        await runtime.accept_grant_history(
            claim.attempt_id, claim.current_grant, page, ctx
        )
        == progress
    )
    await refused(
        runtime, inputs, replace(ctx, run_id="different"), "workload_conflict"
    )
    await refused(
        runtime, inputs, replace(ctx, request_digest=None), "workload_conflict"
    )
    await refused(
        runtime,
        replace(
            inputs, grant=inputs.grant.model_copy(update={"dispatcher_id": "other"})
        ),
        ctx,
        "workload_conflict",
    )
    await refused(
        runtime,
        replace(
            inputs,
            grant=inputs.grant.model_copy(
                update={"process": original.model_copy(update={"leads_group": False})}
            ),
        ),
        ctx,
        "lineage_unavailable",
    )
    other = await LocalRuntime.open(
        config, ctx, socket_directory=Path(sys.argv[3]), first_grant=True
    )
    try:
        await refused(other, inputs, ctx, "lineage_unavailable")
    finally:
        await other.close()
    assert other.executor.joined
    assert runtime.registry.read(key) == head
    assert await runtime.lookup(claim.attempt_id, ctx) is None
    assert not any(
        name.startswith(
            ("kora.testing", "kora.conformance", "kora.plugins.harness.fake")
        )
        for name in sys.modules
    )


async def main() -> None:
    diagnostics = configure_process(
        COMPONENT, LoggingSettings(), "first-agent-worker", lambda: datetime.now(UTC)
    )
    ctx = ProtocolContext(
        namespace_id="first-agent",
        run_id=None,
        attempt_id=None,
        logger=diagnostics.logger(COMPONENT),
        secrets=None,
        secret_admission=None,
        request_digest=None,
        deadline=None,
        clock=SystemClock(),
        activity=NoActivity(),
    )
    try:
        config = LocalRuntimeConfiguration(state_root=sys.argv[2])
        runtime = await LocalRuntime.open(
            config, ctx, socket_directory=Path(sys.argv[3]), first_grant=True
        )
        try:
            await exercise(runtime, ctx, config)
        finally:
            await runtime.close()
        assert runtime.executor.joined
        assert runtime.releases.joined
        assert runtime.sweeps.joined
    finally:
        assert diagnostics.shutdown()


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256

from kora.client import KoraClient
from kora.db.completion import complete
from kora.models.worker_claims import WorkerClaim
from kora.models.worker_history import WorkerHistoryQuery
from kora.plugins.runtime.docker import (
    BindingKey,
    BindingRecord,
    BindingState,
    EngineError,
    RegistryError,
    VerificationError,
    build_labels,
    cgroup_v2_absent,
    validate_image_ref,
    verify_termination,
)
from kora.plugins.runtime.docker.runtime import COMPONENT
from kora.plugins.runtime.docker.verifier import parse_rfc3339
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import (
    NANOSECONDS_PER_MICROSECOND,
    duration_ns,
    remaining_ns,
    thresholds,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import (
    MAX_DISPATCHERS,
    ClosureEvidence,
    DispatcherClosure,
    DispatcherQuiescence,
    EvidenceScope,
    TerminationReceipt,
)
from kora.protocols.history import (
    GrantHistoryPosition,
    GrantHistorySnapshot,
    chain_step,
    record_bytes,
)
from kora.protocols.identity import GrantBinding, Handle
from kora.protocols.lifetime import new_operation_id
from kora.protocols.time import Clock
from kora.runner.filesystem import (
    DirectoryAnchor,
    FilesystemError,
    open_local_directory,
    open_private_file,
    read_private_file,
)
from kora.runner.identity import IdentityState, NativeIdentityReader, complete_identity
from kora.runner.registry import (
    RETAINED_LIMIT,
    AttemptKey,
    FirstClosureRecord,
    FirstGrantRecord,
    synchronize,
    write_atomically,
)
from kora.standalone.team_docker_worker import DockerWorkerExecutor
from kora.standalone.team_http_worker_loop import WorkerExecutionRefused
from kora.standalone.worker_cancellation import check_grant, report_closure


async def _history(client: KoraClient, claim: WorkerClaim) -> tuple[GrantBinding, ...]:
    snapshot = claim.grant_history
    if not 2 <= snapshot.count <= MAX_DISPATCHERS:
        raise WorkerExecutionRefused()
    position = GrantHistoryPosition(
        after_epoch=None, received_count=0, prefix_digest=snapshot.seed()
    )
    grants: list[GrantBinding] = []
    while position != snapshot.tip():
        page = await client.grant_history(
            claim.attempt_id,
            WorkerHistoryQuery(
                lease_epoch=claim.lease_epoch,
                dispatcher_id=claim.dispatcher_id,
                snapshot_version=snapshot.version,
                snapshot_upper_epoch=snapshot.upper_epoch,
                snapshot_count=snapshot.count,
                snapshot_digest=snapshot.digest,
                after_epoch=position.after_epoch,
                received_count=position.received_count,
                prefix_digest=position.prefix_digest,
            ),
        )
        if page.snapshot != snapshot or page.start != position or not page.grants:
            raise WorkerExecutionRefused()
        grants.extend(page.grants)
        position = page.end
    if (
        grants[0].lease_epoch != 1
        or record_bytes(grants[-1]) != record_bytes(claim.current_grant)
        or len({grant.dispatcher_id for grant in grants}) != snapshot.count
        or any(
            grant.process is None
            or not grant.process.leads_group
            or not complete_identity(grant.process)
            for grant in grants
        )
    ):
        raise WorkerExecutionRefused()
    return tuple(grants)


async def recover_docker(
    client: KoraClient, executor: DockerWorkerExecutor, claim: WorkerClaim
) -> None:
    """Retire only the original Docker binding under the current recovery grant."""
    request = claim.execution_request
    if (
        claim.mode != "recover"
        or claim.execution_context.kind != "agent"
        or claim.handle is not None
        or request is None
        or request.digest != request.storage_ref.address.payload_digest
        or claim.permitted_actions != ("observe", "retire")
    ):
        raise WorkerExecutionRefused()
    grants = await _history(client, claim)
    lease = await check_grant(client, claim)
    if (
        lease.mode != "recover"
        or lease.lease_until <= executor.clock.now()
        or lease.publication is not None
        or "retire" not in lease.permitted_actions
        or (lease.grant_history, lease.grant_history_verified)
        not in ((claim.grant_history, None), (None, claim.grant_history))
    ):
        raise WorkerExecutionRefused()
    evidence = await docker_closure(executor, claim, request.digest, grants)
    if evidence is None:
        return
    closed = await report_closure(client, claim, evidence)
    if (
        closed.mode != "recover"
        or closed.publication is not None
        or closed.grant_history is not None
        or closed.grant_history_verified != claim.grant_history
    ):
        raise WorkerExecutionRefused()


@contextmanager
def _locked_grant(
    executor: DockerWorkerExecutor,
    key: AttemptKey,
    claim: WorkerClaim,
    first: GrantBinding,
) -> Generator[DirectoryAnchor, None, None]:
    history = claim.grant_history
    snapshot = GrantHistorySnapshot(
        version=history.version,
        namespace_id=history.namespace_id,
        attempt_id=history.attempt_id,
        execution_domain_id=history.execution_domain_id,
        count=1,
        upper_epoch=first.lease_epoch,
        digest=chain_step(history.seed(), record_bytes(first)),
    )
    expected = record_bytes(
        FirstGrantRecord(format="local-first-grant/1", snapshot=snapshot, grant=first)
    )
    name = f"{key.name}.first-grant.v1.json"
    directory = open_local_directory(executor.runtime.registry.root / "dispatchers")
    try:
        fd = open_private_file(directory, name, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (
                os.fstat(fd).st_size != len(expected)
                or os.read(fd, len(expected)) != expected
            ):
                raise WorkerExecutionRefused()
            synchronize(directory.descriptor)
            yield directory
            if read_private_file(directory, name, len(expected)) != expected:
                raise WorkerExecutionRefused()
        finally:
            os.close(fd)
    finally:
        directory.close()


def _verify_exit(grant: GrantBinding, current: GrantBinding) -> None:
    process, supervisor = grant.process, current.process
    if (
        process is None
        or supervisor is None
        or process.identity_key()[:3] != supervisor.identity_key()[:3]
        or process == supervisor
        or grant.incarnation_id == current.incarnation_id
    ):
        raise WorkerExecutionRefused()
    observed = NativeIdentityReader().read(process.pid)
    if observed.state == IdentityState.ABSENT and observed.process is None:
        return
    other = observed.process
    if (
        observed.state != IdentityState.PRESENT
        or other is None
        or other.identity.identity_key()[:4] != process.identity_key()[:4]
        or (not other.dead and other.identity.start_time == process.start_time)
    ):
        raise WorkerExecutionRefused()


def _closure_name(key: AttemptKey, grant: GrantBinding) -> str:
    if grant.lease_epoch == 1:
        return f"{key.name}.first-closure.v1.json"
    digest = sha256(record_bytes(grant)).hexdigest()
    return f"{key.name}.{grant.lease_epoch}.{digest}.closure.v1.json"


def _prior_closure(
    directory: DirectoryAnchor,
    key: AttemptKey,
    grant: GrantBinding,
    current: GrantBinding,
    cleaned: bool,
) -> DispatcherClosure | None:
    name = _closure_name(key, grant)
    try:
        raw = read_private_file(directory, name, RETAINED_LIMIT)
    except FileNotFoundError:
        if grant != current:
            _verify_exit(grant, current)
        return None
    saved = FirstClosureRecord.model_validate_json(raw)
    ack = saved.closure
    if (
        not cleaned
        or record_bytes(saved) != raw
        or not key.matches_closure(ack.quiescence, grant)
        or ack.quiescence.evidence_ref != f"registry:{name}"
        or (
            ack.process is not None
            and (
                not ack.process.leads_group
                or ack.process != grant.process
                or not complete_identity(ack.process)
                or grant.incarnation_id == current.incarnation_id
            )
        )
    ):
        raise WorkerExecutionRefused()
    return ack


def _acknowledge(
    directory: DirectoryAnchor,
    key: AttemptKey,
    grants: tuple[GrantBinding, ...],
    saved: tuple[DispatcherClosure | None, ...],
    clock: Clock,
) -> tuple[DispatcherClosure, ...]:
    closures: list[DispatcherClosure] = []
    for grant, prior in zip(grants, saved, strict=True):
        if prior is not None:
            closures.append(prior)
            continue
        name = _closure_name(key, grant)
        current = grant == grants[-1]
        closure = DispatcherClosure(
            quiescence=DispatcherQuiescence(
                attempt_id=key.attempt_id,
                execution_domain_id=key.execution_domain_id,
                dispatcher_id=grant.dispatcher_id,
                worker_incarnation_id=grant.incarnation_id,
                lease_generation=grant.lease_epoch,
                closed_at=clock.now(),
                evidence_ref=f"registry:{name}",
            ),
            provenance="registry_acknowledgement"
            if current
            else "runtime_observed_process_exit",
            process=None if current else grant.process,
        )
        data = record_bytes(
            FirstClosureRecord(format="local-first-closure/1", closure=closure)
        )
        if not write_atomically(
            directory, name, data, new_operation_id(), replace=False
        ):
            raise WorkerExecutionRefused()
        closures.append(closure)
    return tuple(closures)


def _verify_cleanup(executor: DockerWorkerExecutor, record: BindingRecord) -> None:
    container_id = record.container_id
    termination = record.termination
    if container_id is None or termination is None:
        raise WorkerExecutionRefused()
    host, engine = executor.host, executor.runtime.engine
    host.verify_hierarchy()
    if not cgroup_v2_absent(container_id, host.cgroup_root):
        raise WorkerExecutionRefused()
    inspected = engine.inspect_container(container_id)
    volume = engine.inspect_volume(record.volume_id)
    if record.state == BindingState.CLEANED:
        if inspected is not None or volume is not None:
            raise WorkerExecutionRefused()
        return
    labels = build_labels(
        domain=record.key.execution_domain_id,
        attempt=record.key.attempt_id,
        request_digest=record.key.request_digest,
        nonce=record.nonce,
        role=record.role,
    )
    if volume is not None and (
        volume.get("Name") != record.volume_id
        or volume.get("Driver") != "local"
        or volume.get("Options") not in (None, {})
        or volume.get("Labels") != labels
    ):
        raise WorkerExecutionRefused()
    if (
        inspected is not None
        and verify_termination(
            inspected,
            record,
            labels,
            cgroup_root=host.cgroup_root,
            verified_at=termination.verified_at,
        )
        != termination
    ):
        raise WorkerExecutionRefused()


async def _retire(
    executor: DockerWorkerExecutor,
    record: BindingRecord,
    handle: Handle,
    ctx: ProtocolContext,
) -> TerminationReceipt | None:
    runtime, host = executor.runtime, executor.host
    if record.state != BindingState.CLEANED:
        sample = executor.clock.sample()
        escalate = sample.monotonic_ns
        if ctx.deadline is not None:
            escalate = min(
                thresholds(ctx.deadline, sample).escalate_at_ns,
                escalate + duration_ns(ctx.deadline.grace),
            )
        status = await runtime.status(handle, ctx)
        if status.state == "queued":
            runtime.discard_unstarted(handle, ctx)
            return None
        if status.state == "running":
            host.verify_running(handle)
            if record.state == BindingState.CREATED:
                remaining = remaining_ns(escalate, executor.clock.monotonic_ns())
                grace = timedelta(microseconds=remaining // NANOSECONDS_PER_MICROSECOND)
                await runtime.cancel(handle, grace, ctx)
            elif record.state == BindingState.RUNNING:
                await runtime.request_stop(handle, ctx, escalate_at_ns=escalate)
            else:
                raise WorkerExecutionRefused()
        elif status.state != "exited" or record.started_at is None:
            raise WorkerExecutionRefused()
        host.verify_hierarchy()
        runtime.confirm_cancellation(handle, ctx)
        terminated = runtime.registry.require_cleanup_allowed(record.key)
        _verify_cleanup(executor, terminated)
        await runtime.release(handle, ctx)
    cleaned = runtime.registry.require_cleanup_allowed(record.key)
    if cleaned.state != BindingState.CLEANED or cleaned.termination is None:
        raise WorkerExecutionRefused()
    _verify_cleanup(executor, cleaned)
    evidence = await runtime.quiescence(handle, ctx)
    container = evidence.container
    if (
        container is None
        or container.labels.request_digest != record.key.request_digest
    ):
        raise WorkerExecutionRefused()
    return TerminationReceipt(
        kind="termination",
        attempt_id=record.key.attempt_id,
        execution_domain_id=record.key.execution_domain_id,
        retirement_id=f"docker-retire-{container.container_id[:24]}",
        stopped_at=parse_rfc3339(cleaned.termination.finished_at),
        evidence_ref=evidence.record_ref,
        scope=EvidenceScope.CONTAINER_CGROUP_V2,
        container=container,
    )


async def _reconcile(
    executor: DockerWorkerExecutor,
    claim: WorkerClaim,
    digest: str,
    grants: tuple[GrantBinding, ...],
) -> ClosureEvidence | None:
    runtime = executor.runtime
    first = grants[0]
    current = claim.current_grant
    config = runtime.config
    key = AttemptKey(current.execution_domain_id, claim.attempt_id)
    if (
        current.worker_id != config.worker_id
        or current.incarnation_id != config.incarnation_id
        or current.execution_domain_id != config.execution_domain_id
        or current.process is None
        or current.process.model_dump() != executor.process.model_dump()
        or first.lease_epoch != config.lease_epoch
        or len(grants) != claim.grant_history.count
        or (
            claim.mode == "execute"
            and not key.matches_history(claim.grant_history, first)
        )
    ):
        raise WorkerExecutionRefused()
    binding = BindingKey(
        attempt_id=claim.attempt_id,
        execution_domain_id=first.execution_domain_id,
        worker_id=first.worker_id,
        incarnation_id=first.incarnation_id,
        lease_epoch=first.lease_epoch,
        dispatcher_id=first.dispatcher_id,
        request_digest=digest,
    )
    matches = runtime.registry.find_by_attempt(
        attempt_id=key.attempt_id, execution_domain_id=key.execution_domain_id
    )
    if not matches and claim.mode == "execute":
        return None
    if len(matches) != 1:
        raise WorkerExecutionRefused()
    record = matches[0]
    if (
        record.key != binding
        or record.role != "candidate"
        or record.volume_id != binding.volume_name()
        or record.image_digest != validate_image_ref(config.image)[1]
    ):
        raise WorkerExecutionRefused()
    if claim.mode == "execute" and record.state == BindingState.CREATED:
        return None
    with _locked_grant(executor, key, claim, first) as directory:
        if runtime.registry.get(binding) != record or (
            claim.mode == "execute" and record.state != BindingState.CLEANED
        ):
            raise WorkerExecutionRefused()
        saved = tuple(
            _prior_closure(
                directory, key, grant, current, record.state == BindingState.CLEANED
            )
            for grant in grants
        )
        executor.host.verify_hierarchy()
        deadline = claim.deadline.value
        ctx = ProtocolContext(
            namespace_id=claim.namespace_id,
            run_id=claim.run_id,
            attempt_id=claim.attempt_id,
            logger=executor.diagnostics.logger(COMPONENT),
            secrets=None,
            secret_admission=None,
            request_digest=digest,
            deadline=None if deadline is None else deadline.deadline(),
            clock=executor.clock,
            activity=NoActivity(),
        )
        handle = await runtime.lookup(claim.attempt_id, ctx)
        if handle is None:
            raise WorkerExecutionRefused()
        receipt = await _retire(executor, record, handle, ctx)
        if receipt is None:
            return None
        dispatchers = _acknowledge(directory, key, grants, saved, executor.clock)
        return ClosureEvidence(
            runtime=receipt, dispatchers=dispatchers, publication=None
        )


async def docker_closure(
    executor: DockerWorkerExecutor,
    claim: WorkerClaim,
    digest: str,
    grants: tuple[GrantBinding, ...],
) -> ClosureEvidence | None:
    """Join cleanup and bind termination to each proven dispatcher before reporting."""

    def reconcile() -> ClosureEvidence | None:
        try:
            return asyncio.run(_reconcile(executor, claim, digest, grants))
        except (
            KoraProtocolError,
            EngineError,
            FilesystemError,
            RegistryError,
            VerificationError,
            ValueError,
            OSError,
        ):
            raise WorkerExecutionRefused() from None

    return await complete(asyncio.to_thread(reconcile))

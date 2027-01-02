from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import cast

from pydantic import MISSING
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.dependency_reads import STATES, BodyIteration, rejected_route
from kora.db.grant_history import HistoryReadLimits
from kora.db.identifiers import is_identifier
from kora.db.tables import artifact_version, attempt, event, node_instance
from kora.db.types import normalise_timestamp
from kora.engine.admission_preparation import checked_admission_graph
from kora.engine.admission_snapshot import AdmissionSnapshotLimits
from kora.engine.agent_completion import close_stopped_attempt
from kora.engine.attempt_publication import PublishedInput, published_input
from kora.engine.branch_selection import BranchFailure, BranchInputs, evaluate_branch
from kora.engine.dependency_rules import FAILURES, FINISHED, DependencyOutcome
from kora.engine.dependency_settlement import (
    DependencySettlementState,
    read_dependencies,
    settle_dependencies,
)
from kora.engine.expiry import (
    close_expired_waits,
    finish_cancelled_run,
    observe_attempt_expiry,
    observe_run_expiry,
    request_cancellation,
)
from kora.engine.expiry_context import (
    ACTIVE_ATTEMPT_STATUSES,
    ExpiryContext,
    ExpiryState,
)
from kora.engine.expiry_reads import read_expiry_run, timeout_reached
from kora.engine.graph_cel_facts import verify_graph_sites
from kora.engine.graph_execution_contract import CheckedExecutionContract
from kora.engine.graph_projection_paths import GraphProjectionReadLimits
from kora.engine.graph_snapshot import AcquiredGraphSnapshot
from kora.engine.graph_types import decode_admitted_object, read_document
from kora.engine.lease_recovery import close_undispatched_attempt
from kora.engine.readiness import (
    PreparedReadiness,
    ReadinessNode,
    ReadinessRejected,
    branch_targets,
    ordinary_readiness,
)
from kora.engine.run_input_values import decode_run_input_value
from kora.engine.run_promotion_read import read_promotion_status
from kora.engine.run_settlement import (
    RunSettlementState,
    settle_run,
    settlement_transition,
)
from kora.engine.staging_maintenance import retire_scheduling_mark
from kora.ir.document import GraphDocument
from kora.ir.expression_fields import CheckedCelSite
from kora.ir.graph_json import TextBudget
from kora.ir.json import JsonObject, JsonValue
from kora.ir.node import ErrorClass
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.ir.topology import BranchNode, Subgraph, SubgraphNode

MAX_MAPPED_SETTLEMENTS_PER_SWEEP = 8


async def has_subgraph_wrapper(connection: AsyncConnection, run_id: str) -> bool:
    return (
        await connection.scalar(
            select(node_instance.c.id)
            .where(
                node_instance.c.run_id == run_id,
                node_instance.c.kind == "subgraph",
                node_instance.c.top_level.is_(True),
            )
            .limit(1)
        )
        is not None
    )


@dataclass(frozen=True, slots=True)
class SubgraphPlan:
    run_id: str
    checked: CheckedExecutionContract
    document: GraphDocument
    root: PreparedReadiness
    sites: tuple[CheckedCelSite, ...]
    limits: GraphProjectionReadLimits
    params: JsonObject
    digests: dict[tuple[str, ...], str]
    closure_limits: tuple[HistoryReadLimits, int] | None = None
    local_team: bool = False

    @classmethod
    def prepare(
        cls,
        run_id: str,
        snapshot: AcquiredGraphSnapshot,
        admission: AdmissionSnapshotLimits,
        raw_params: bytes,
        closure_limits: tuple[HistoryReadLimits, int] | None = None,
        *,
        local_team: bool = False,
    ) -> "SubgraphPlan":
        checked = checked_admission_graph(snapshot, admission)
        params = decode_run_input_value(raw_params, max_bytes=admission.inputs.params)
        limits = admission.graph.projection
        contract = decode_admitted_object(checked.canonical_contract)
        document = read_document(checked.canonical_ir, TextBudget(limits.cel.ir_bytes))
        sites = verify_graph_sites(document, limits.cel)
        root = ordinary_readiness(checked, limits.cel.ir_bytes, None)
        outputs = cast(list[JsonObject], contract["outputs"])
        digests = {
            tuple(cast(list[str], item["path"])): cast(str, item["contract_digest"])
            for item in outputs
        }
        return cls(
            run_id,
            checked,
            document,
            root,
            sites,
            limits,
            params,
            digests,
            closure_limits,
            local_team,
        )

    def definition(self, body: BodyIteration) -> tuple[str, Subgraph]:
        graph = self.document.graph
        wrapper = graph.nodes[body.wrapper]
        if not isinstance(wrapper, SubgraphNode) or graph.subgraphs is MISSING:
            raise ReadinessRejected()
        return wrapper.config.body, graph.subgraphs[wrapper.config.body]


@dataclass(frozen=True, slots=True)
class Work:
    changed: bool = False
    candidates: tuple[tuple[str, BodyIteration | None], ...] = ()
    output: str | None = None


@dataclass(frozen=True, slots=True)
class Instance:
    identity: str
    status: str
    number: int
    started: datetime | None
    expired: datetime | None
    active: str | None
    failed_route: bool | None


async def instance(context: ExpiryContext, node: ReadinessNode) -> Instance:
    fields = node_instance.c
    body = node.body
    number = 1 if body is None or node.invariant else body.number
    path = node.instance_path
    if node.invariant and body is not None:
        path = replace(body, number=1).path(node.path)
    row = (
        await context.connection.execute(
            select(
                fields.id,
                fields.status,
                fields.subgraph_attempt,
                fields.started_at,
                fields.deadline_expired_at,
                fields.current_attempt_id,
                fields.branch_selection == [],
            ).where(
                fields.run_id == context.run_id,
                fields.node_path == path,
                fields.kind == node.kind,
                fields.trigger_rule == node.trigger_rule,
                fields.top_level.is_(body is None),
                fields.status.in_(STATES),
                fields.subgraph_attempt.between(1, 100)
                if node.kind == "subgraph"
                else fields.subgraph_attempt == number,
            )
        )
    ).one_or_none()
    if row is None or not is_identifier(row[0]):
        raise ReadinessRejected()
    result = Instance(*row)
    if node.kind in ("branch", "subgraph") and result.active is not None:
        raise ReadinessRejected()
    return result


async def transition(
    context: ExpiryContext,
    path: str,
    identity: str,
    status: str,
    reason: str | None,
    now: datetime,
) -> None:
    await context.connection.execute(
        update(node_instance)
        .where(node_instance.c.id == identity, node_instance.c.run_id == context.run_id)
        .values(status=status, updated_at=now)
    )
    await context.event(
        f"node.{status}", {"node_path": path, "reason": reason}, now, identity
    )
    await context.mark(now)


async def expand(
    context: ExpiryContext,
    body: BodyIteration,
    readiness: PreparedReadiness,
    now: datetime,
) -> None:
    rows = [
        dict(
            id=context.identifiers.new(),
            run_id=context.run_id,
            node_path=node.instance_path,
            kind=node.kind,
            status="pending",
            trigger_rule=node.trigger_rule,
            subgraph_attempt=body.number,
            top_level=False,
            consumed_versions={},
            attempt_count=0,
            created_at=now,
            updated_at=now,
        )
        for node in readiness.nodes
        if body.number == 1 or not node.invariant
    ]
    if not rows:
        raise ReadinessRejected()
    fields = node_instance.c
    prior = await context.connection.scalar(
        select(fields.id)
        .where(
            fields.run_id == context.run_id,
            fields.node_path.in_([row["node_path"] for row in rows]),
        )
        .limit(1)
    )
    if prior is not None:
        raise ReadinessRejected()
    if body.number == 1:
        await transition(context, body.wrapper, body.wrapper_id, "ready", None, now)
    await context.connection.execute(
        update(node_instance)
        .where(
            fields.id == body.wrapper_id,
            fields.run_id == context.run_id,
        )
        .values(
            subgraph_attempt=body.number,
            updated_at=now,
            **({"started_at": now} if body.number == 1 else {}),
        )
    )
    await context.connection.execute(insert(node_instance), rows)
    await transition(context, body.wrapper, body.wrapper_id, "running", None, now)


async def branch_source(
    context: ExpiryContext,
    plan: SubgraphPlan,
    body: BodyIteration,
    target: ReadinessNode,
) -> tuple[BranchNode, PublishedInput]:
    name, definition = plan.definition(body)
    branch = definition.nodes[target.path]
    if not isinstance(branch, BranchNode) or len(target.inputs) != 1:
        raise ReadinessRejected()
    entry = target.inputs[0]
    if (
        entry.producer_kind is None
        or entry.output is None
        or entry.type_name != "StructuredOutput"
        or entry.path is not None
    ):
        raise ReadinessRejected()
    source = await published_input(
        context.connection,
        context.run_id,
        entry.producer,
        entry.producer_kind,
        entry.output,
        entry.type_name,
        body,
        entry.invariant,
    )
    prefix = ("graph", "subgraphs", name, "nodes")
    if source is None or source.contract_digest != plan.digests.get(
        (*prefix, entry.producer, "outputs", entry.output)
    ):
        raise ReadinessRejected()
    return branch, source


async def checked_retry(
    context: ExpiryContext,
    plan: SubgraphPlan,
    body: BodyIteration,
    children: list[tuple[ReadinessNode, Instance]],
) -> bool:
    failed = False
    for node, row in children:
        if node.kind != "branch" or row.status != "succeeded" or not row.failed_route:
            continue
        branch, source = await branch_source(context, plan, body, node)
        fields = node_instance.c
        if "$fail_attempt" not in branch_targets(
            branch.config
        ) or not await context.connection.scalar(
            select(fields.id).where(
                fields.id == row.identity,
                fields.attempt_count == 0,
                fields.deadline_expired_at.is_(None),
                fields.consumed_versions == {node.inputs[0].name: source.version_id},
                rejected_route(context.run_id, body, node.targets),
            )
        ):
            raise ReadinessRejected()
        failed = True
    return failed


async def route(
    context: ExpiryContext,
    plan: SubgraphPlan,
    body: BodyIteration,
    target: ReadinessNode,
    identity: str,
    started: datetime,
    timeout: str | None,
    children: list[tuple[ReadinessNode, Instance]],
    payload: tuple[str, bytes] | None,
) -> Work:
    name, definition = plan.definition(body)
    branch, source = await branch_source(context, plan, body, target)
    entry = target.inputs[0]
    prefix = ("graph", "subgraphs", name, "nodes")
    if payload is None or payload[0] != source.version_id:
        return Work(output=source.version_id)
    data = payload[1]
    artifact = artifact_version.c
    if (
        type(data) is not bytes
        or len(data) > MAX_JSON_BYTES
        or not await context.connection.scalar(
            select(artifact.id).where(
                artifact.id == source.version_id,
                artifact.payload_digest == sha256(data).hexdigest(),
                artifact.size == len(data),
                artifact.validation_result["outcome"].as_string() == "valid",
            )
        )
    ):
        rejected = select(event.c.id).where(
            event.c.namespace_id == context.scope.namespace_id,
            event.c.run_id == context.run_id,
            event.c.node_instance_id == identity,
            event.c.kind == "branch.output_rejected",
        )
        if not await context.connection.scalar(select(rejected.exists())):
            await context.event(
                "branch.output_rejected",
                {
                    "node_path": target.instance_path,
                    "reason": ErrorClass.INTEGRITY_ERROR.value,
                },
                normalise_timestamp(context.clock()),
                identity,
            )
        if definition.outputs is not MISSING:
            await transition(
                context,
                target.instance_path,
                identity,
                "failed",
                ErrorClass.INTEGRITY_ERROR.value,
                normalise_timestamp(context.clock()),
            )
            return Work(True)
        return Work(output=source.version_id)
    config = branch.config
    first, second = branch_targets(config)
    case = config.cases[0]
    path = (*prefix, target.path, "config")
    inputs = BranchInputs(data, plan.params)

    async def evaluate(
        expression: str, suffix: tuple[str | int, ...], *, condition: bool
    ) -> bool | str | BranchFailure:
        site = next(
            (item for item in plan.sites if item.path == (*path, *suffix)), None
        )
        if site is None:
            raise ReadinessRejected()
        return await evaluate_branch(
            context,
            plan.document,
            definition,
            branch,
            expression,
            site,
            inputs,
            entry.name,
            plan.limits,
            ".".join(map(str, site.path)),
            condition=condition,
        )

    decision = await evaluate(case.when, ("cases", 0, "when"), condition=True)
    failure = decision if isinstance(decision, BranchFailure) else None
    selected = None if failure else first if decision else second
    if selected == "$fail_attempt":
        reason = case.reason if decision else config.else_reason
        suffix = ("cases", 0, "reason") if decision else ("else_reason",)
        outcome = (
            BranchFailure(ErrorClass.CONFIG_ERROR)
            if reason is MISSING
            else await evaluate(reason, suffix, condition=False)
        )
        if isinstance(outcome, BranchFailure):
            failure = outcome
            selected = None
    now = normalise_timestamp(context.clock())
    state = await observe_run_expiry(context, observed_at=now)
    if state is ExpiryState.EXPIRED:
        return await stop_run(context, plan, True)
    if state is not ExpiryState.ACTIVE:
        raise ReadinessRejected()
    if timeout_reached(started, now, timeout):
        await context.connection.execute(
            update(node_instance)
            .where(node_instance.c.id == body.wrapper_id)
            .values(deadline_expired_at=now, updated_at=now)
        )
        await context.mark(now)
        return Work(True)
    chosen: list[JsonValue] = [] if selected == "$fail_attempt" else [selected]
    fields = node_instance.c
    if not await context.connection.scalar(
        update(node_instance)
        .where(
            fields.id == identity,
            fields.status == "pending",
            fields.attempt_count == 0,
            fields.branch_selection.is_(None),
            fields.consumed_versions == {},
            fields.deadline_expired_at.is_(None),
        )
        .values(
            consumed_versions={entry.name: source.version_id},
            branch_selection=chosen if selected else None,
        )
        .returning(fields.id)
    ):
        raise ReadinessRejected()
    if selected:
        await context.event(
            "branch.selected",
            {"node_path": target.instance_path, "selected_targets": [selected]},
            now,
            identity,
        )
    await transition(
        context,
        target.instance_path,
        identity,
        "succeeded" if selected else "failed",
        failure.reason.value if failure else None,
        now,
    )
    if selected == "$fail_attempt":
        siblings = [(node, row) for node, row in children if row.identity != identity]
        await stop_children(context, body, siblings, now, "attempt_failed")
        if plan.closure_limits is not None:
            for _, sibling in siblings:
                if sibling.status not in FINISHED and sibling.active is not None:
                    await close_stopped_attempt(
                        context,
                        sibling.active,
                        *plan.closure_limits,
                        personal_codex=not plan.local_team,
                        local_team=plan.local_team,
                        rejected_body=body,
                    )
    return Work(True)


async def stop_children(
    context: ExpiryContext,
    body: BodyIteration,
    children: list[tuple[ReadinessNode, Instance]],
    now: datetime,
    reason: str,
) -> None:
    for target, saved in children:
        if saved.status in FINISHED:
            continue
        if saved.active is not None:
            await request_cancellation(
                context,
                now,
                saved.active,
                cause="timeout" if reason == "timeout" else "cancel",
            )
            await close_undispatched_attempt(context, saved.active, body=body)
        await close_expired_waits(context, now, saved.identity)
        await transition(
            context, target.instance_path, saved.identity, "cancelled", reason, now
        )


async def dependencies(
    context: ExpiryContext,
    plan: SubgraphPlan,
    readiness: PreparedReadiness,
    target: ReadinessNode,
    saved: Instance,
) -> DependencyOutcome:
    nodes = {item.path: item for item in readiness.nodes}
    decision = await read_dependencies(
        context.connection,
        context.run_id,
        target,
        tuple(nodes[key] for key in target.predecessors),
    )
    if decision.outcome is DependencyOutcome.REFUSED:
        raise ReadinessRejected()
    if decision.outcome in (
        DependencyOutcome.SKIPPED,
        DependencyOutcome.UPSTREAM_FAILED,
    ):
        state = await settle_dependencies(
            context, plan.checked.pin, readiness, saved.identity, target.path
        )
        if state is not DependencySettlementState.SETTLED:
            raise ReadinessRejected()
    return decision.outcome


async def expire_child(
    context: ExpiryContext, child: ReadinessNode, row: Instance, now: datetime
) -> bool:
    if row.active is None:
        return False
    physical = attempt.c
    due = await context.connection.scalar(
        select(physical.id).where(
            physical.id == row.active,
            physical.node_instance_id == row.identity,
            physical.started_at.is_not(None),
            (physical.deadline <= now) | physical.deadline_expired_at.is_not(None),
        )
    )
    if due is None:
        return False
    if await observe_attempt_expiry(context, row.active) is not ExpiryState.EXPIRED:
        return False
    if (
        await context.connection.scalar(
            select(physical.deadline_expired_at).where(physical.id == row.active)
        )
        is not None
    ):
        await transition(
            context, child.instance_path, row.identity, "failed", "timeout", now
        )
    return True


async def advance_body(
    context: ExpiryContext,
    plan: SubgraphPlan,
    wrapper: ReadinessNode,
    saved: Instance,
    payload: tuple[str, bytes] | None,
) -> Work:
    body = BodyIteration(saved.identity, wrapper.path, saved.number)
    _, definition = plan.definition(body)
    readiness = ordinary_readiness(plan.checked, plan.limits.cel.ir_bytes, body)
    limits = definition.limits
    timeout = None if limits is MISSING or limits.timeout is MISSING else limits.timeout
    if saved.status == "pending":
        if saved.number != 1 or saved.started is not None or saved.expired is not None:
            raise ReadinessRejected()
        await expand(context, body, readiness, normalise_timestamp(context.clock()))
        return Work(True)
    if saved.status != "running" or saved.started is None:
        raise ReadinessRejected()
    children = [(node, await instance(context, node)) for node in readiness.nodes]
    retry_selected = (
        await checked_retry(context, plan, body, children)
        if saved.expired is None
        else False
    )
    cleanup = retry_selected and bool(
        await context.connection.scalar(
            select(attempt.c.id)
            .where(
                attempt.c.node_instance_id.in_([row.identity for _, row in children]),
                attempt.c.status.in_(ACTIVE_ATTEMPT_STATUSES)
                | attempt.c.recovery_required,
            )
            .limit(1)
        )
    )
    now = normalise_timestamp(context.clock())
    parent = await observe_run_expiry(context, observed_at=now)
    if parent is ExpiryState.EXPIRED:
        return await stop_run(context, plan, True)
    if parent is not ExpiryState.ACTIVE:
        raise ReadinessRejected()
    if saved.expired is not None or timeout_reached(saved.started, now, timeout):
        await context.connection.execute(
            update(node_instance)
            .where(node_instance.c.id == body.wrapper_id)
            .values(deadline_expired_at=saved.expired or now)
        )
        await stop_children(context, body, children, now, "timeout")
        await transition(
            context, wrapper.path, saved.identity, "failed", "timeout", now
        )
        return Work(True)
    if retry_selected:
        if any(row.status not in FINISHED for _, row in children):
            raise ReadinessRejected()
        if cleanup and plan.closure_limits is not None:
            for _, child in children:
                if child.status == "cancelled" and child.active is not None:
                    await close_stopped_attempt(
                        context,
                        child.active,
                        *plan.closure_limits,
                        personal_codex=not plan.local_team,
                        local_team=plan.local_team,
                        rejected_body=body,
                    )
            return Work()
        retry = definition.retry
        if (
            retry is not MISSING
            and retry.max_attempts is not MISSING
            and retry.retry_on is not MISSING
            and "attempt_failed" in retry.retry_on
            and (
                retry.non_retryable is MISSING
                or "attempt_failed" not in retry.non_retryable
            )
        ):
            limit = retry.max_attempts
        else:
            limit = None
        sibling_failure = any(
            row.status == "failed" or (node.invariant and row.status != "succeeded")
            for node, row in children
        )
        if not sibling_failure and limit is not None and body.number < limit:
            if cleanup:
                return Work()
            successor = replace(body, number=body.number + 1)
            await expand(
                context,
                successor,
                ordinary_readiness(plan.checked, plan.limits.cel.ir_bytes, successor),
                now,
            )
        else:
            cause = (
                "subgraph.sibling_failed"
                if sibling_failure
                else "subgraph.retry_denied"
                if limit is None
                else "subgraph.exhausted"
            )
            await context.event(cause, {"node_path": wrapper.path}, now, saved.identity)
            await transition(
                context, wrapper.path, saved.identity, "failed", "attempt_failed", now
            )
        return Work(True)
    if all(row.status in FINISHED for _, row in children):
        failed = any(row.status in FAILURES for _, row in children)
        if not failed and definition.outputs is not MISSING:
            ((port, export),) = definition.outputs.items()
            producer = definition.nodes[export.from_]
            source = await published_input(
                context.connection,
                context.run_id,
                export.from_,
                producer.kind,
                export.output,
                export.type,
                body,
            )
            if source is None or source.contract_digest != plan.digests.get(
                ("graph", "nodes", wrapper.path, "outputs", port)
            ):
                raise ReadinessRejected()
            await context.connection.execute(
                update(node_instance)
                .where(node_instance.c.id == saved.identity)
                .values(consumed_versions={port: source.version_id})
            )
        await transition(
            context,
            wrapper.path,
            saved.identity,
            "failed" if failed else "succeeded",
            "upstream_failed" if failed else None,
            now,
        )
        return Work(True)
    for child, row in children:
        if row.active is None or row.status in FINISHED:
            continue
        if await expire_child(context, child, row, now):
            return Work(True)
    ready: list[tuple[str, BodyIteration | None]] = []
    for node, row in children:
        if row.status not in ("pending", "ready", "waiting"):
            continue
        outcome = await dependencies(context, plan, readiness, node, row)
        if outcome is DependencyOutcome.WAITING:
            continue
        if outcome is not DependencyOutcome.SATISFIED:
            return Work(True)
        if node.kind == "branch":
            return await route(
                context,
                plan,
                body,
                node,
                row.identity,
                saved.started,
                timeout,
                children,
                payload,
            )
        ready.append((row.identity, body))
    return Work(candidates=tuple(ready))


async def stop_run(context: ExpiryContext, plan: SubgraphPlan, expired: bool) -> Work:
    saved = await read_expiry_run(context)
    if saved is None or saved.status != "running":
        raise ReadinessRejected()
    await finish_cancelled_run(context, saved, timeout=expired)
    await close_cancelled_attempts(context, plan)
    await settle_run(context)
    return Work(True)


async def close_cancelled_attempts(context: ExpiryContext, plan: SubgraphPlan) -> None:
    for root in plan.root.nodes:
        owner = await instance(context, root)
        if root.kind != "subgraph":
            if owner.active is not None:
                await close_undispatched_attempt(context, owner.active)
            continue
        if owner.started is None:
            continue
        body = BodyIteration(owner.identity, root.path, owner.number)
        readiness = ordinary_readiness(plan.checked, plan.limits.cel.ir_bytes, body)
        for node in readiness.nodes:
            child = await instance(context, node)
            if child.active is not None:
                await close_undispatched_attempt(context, child.active, body=body)


async def _settle_mapped_siblings(
    context: ExpiryContext, plan: SubgraphPlan, index: int, owner: str
) -> None:
    siblings = plan.root.nodes[index + 1 : index + MAX_MAPPED_SETTLEMENTS_PER_SWEEP]
    for node in siblings:
        if node.mapped != owner or node.predecessors != (f"{owner}__batch",):
            break
        saved = await instance(context, node)
        if saved.status != "pending" or saved.active is not None:
            break
        state = await settle_dependencies(
            context, plan.checked.pin, plan.root, saved.identity, node.path
        )
        if state is DependencySettlementState.REFUSED:
            raise ReadinessRejected()
        if state is not DependencySettlementState.SETTLED:
            break


async def advance_subgraphs(
    context: ExpiryContext,
    plan: SubgraphPlan,
    payload: tuple[str, bytes] | None = None,
    *,
    cancel: bool = False,
) -> Work:
    async with settlement_transition(context):
        pin = plan.checked.pin
        if plan.run_id != context.run_id or not plan.root.matches(context.scope, pin):
            return Work()
        status = await read_promotion_status(
            context.connection, context.scope, pin, context.run_id, context.limits
        )
        if status in ("succeeded", "failed", "cancelled"):
            await close_cancelled_attempts(context, plan)
            settled = await settle_run(context)
            await retire_scheduling_mark(context)
            return Work(settled is RunSettlementState.SETTLED)
        if status != "running":
            return Work()
        state = await observe_run_expiry(context)
        if state is ExpiryState.EXPIRED:
            return await stop_run(context, plan, True)
        if state is not ExpiryState.ACTIVE:
            return Work()
        if cancel:
            return await stop_run(context, plan, False)
        candidates: list[tuple[str, BodyIteration | None]] = []
        for index, node in enumerate(plan.root.nodes):
            saved = await instance(context, node)
            if saved.status in FINISHED:
                continue
            if saved.active is not None and await expire_child(
                context, node, saved, normalise_timestamp(context.clock())
            ):
                return Work(True)
            if saved.status == "pending":
                outcome = await dependencies(context, plan, plan.root, node, saved)
                if outcome is DependencyOutcome.WAITING:
                    continue
                if outcome is DependencyOutcome.SKIPPED and node.mapped is not None:
                    await _settle_mapped_siblings(context, plan, index, node.mapped)
                if outcome is not DependencyOutcome.SATISFIED:
                    return Work(True)
            if node.kind == "subgraph":
                result = await advance_body(context, plan, node, saved, payload)
                if result.changed or result.output is not None:
                    return result
                candidates.extend(result.candidates)
            elif node.kind in ("agent", "command") and saved.status in (
                "pending",
                "ready",
                "waiting",
            ):
                candidates.append((saved.identity, None))
        if candidates:
            return Work(candidates=tuple(candidates))
        result = await settle_run(context)
        if result is RunSettlementState.EXPIRED:
            await close_cancelled_attempts(context, plan)
            await settle_run(context)
        return Work(result in (RunSettlementState.SETTLED, RunSettlementState.EXPIRED))

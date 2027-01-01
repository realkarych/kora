import asyncio
from dataclasses import dataclass
from enum import StrEnum

from pydantic import MISSING
from sqlalchemy import ColumnElement, and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.admission_waits import open_wait_statement
from kora.db.dependency_reads import (
    read_dependency_node,
    selected_group,
    selected_target,
)
from kora.db.identifiers import is_identifier
from kora.db.tables import attempt, fan_out_item, node_instance, wait
from kora.db.transactions import raise_private_metadata_error
from kora.db.types import POSTGRESQL, normalise_timestamp
from kora.engine.attempt_publication import current_branch_selection, published_input
from kora.engine.dependency_rules import (
    FAILURES,
    FINISHED,
    DependencyOutcome,
    decide_dependencies,
)
from kora.engine.expiry import observe_run_expiry
from kora.engine.expiry_context import ExpiryContext, ExpiryFailed, ExpiryState
from kora.engine.fan_out import item_decision
from kora.engine.graph_version_identity import GraphVersionPin
from kora.engine.locks import COMPONENT
from kora.engine.readiness import (
    PreparedReadiness,
    ReadinessNode,
    branch_groups,
    graph_readiness,
)
from kora.engine.run_promotion_read import read_promotion_status
from kora.engine.writer_mode import writable_postgres_transaction
from kora.ir.personal_dag import is_builtin
from kora.ir.topology import BranchNode, Graph
from kora.observability import CATALOG, EventSpec, FieldKind, Level, current_diagnostics
from kora.observability.errors import clear_exception_details

PREPARED: EventSpec = CATALOG.register(
    EventSpec(
        "engine.dependency_settlement.prepared",
        COMPONENT,
        Level.DEBUG,
        "dependency settlement prepared for commit",
        {"outcome": FieldKind.STRING},
    )
)


class DependencySettlementState(StrEnum):
    UNCHANGED = "unchanged"
    SETTLED = "settled"
    EXPIRED = "expired"
    REFUSED = "refused"


class DependencySettlementFailed(RuntimeError):
    def __init__(self) -> None:
        super().__init__("dependency settlement failed")


@dataclass(frozen=True, slots=True)
class DependencyDecision:
    outcome: DependencyOutcome
    reason: str | None = None


async def read_dependencies(
    connection: AsyncConnection,
    run_id: str,
    target: ReadinessNode,
    predecessors: tuple[ReadinessNode, ...],
    *,
    absent_producers: tuple[str, ...] = (),
    verify_selection: bool = False,
) -> DependencyDecision:
    if tuple(node.path for node in predecessors) != target.predecessors:
        return DependencyDecision(DependencyOutcome.REFUSED)
    states: dict[str, str] = {}
    owners: list[tuple[ReadinessNode, str]] = []
    for predecessor in predecessors:
        if predecessor.body != target.body:
            return DependencyDecision(DependencyOutcome.REFUSED)
        path = predecessor.path
        saved = await read_dependency_node(
            connection,
            run_id,
            path,
            predecessor.kind,
            predecessor.trigger_rule,
            body=target.body,
            invariant=predecessor.invariant,
        )
        if saved is None or (
            path in absent_producers and saved.status not in ("skipped", *FAILURES)
        ):
            return DependencyDecision(DependencyOutcome.REFUSED)
        for path_target in (target.path, *target.control_targets):
            if path_target in predecessor.targets:
                owners.append((predecessor, path_target))
        states[path] = saved.status
    outcome = decide_dependencies(target.trigger_rule, tuple(states.values()))
    if outcome in (DependencyOutcome.WAITING, DependencyOutcome.REFUSED):
        return DependencyDecision(outcome)
    for owner, gate_target in owners:
        gate = decide_dependencies("all_success", (states[owner.path],))
        if gate is not DependencyOutcome.SATISFIED:
            return DependencyDecision(gate, "trigger_rule_unsatisfied")
        source = None
        consumed = None
        if target.body is not None:
            if len(owner.inputs) != 1:
                return DependencyDecision(DependencyOutcome.REFUSED)
            entry = owner.inputs[0]
            if entry.output is None or entry.producer_kind is None:
                return DependencyDecision(DependencyOutcome.REFUSED)
            version = await published_input(
                connection,
                run_id,
                entry.producer,
                entry.producer_kind,
                entry.output,
                entry.type_name,
                target.body,
                entry.invariant,
            )
            if version is None:
                return DependencyDecision(DependencyOutcome.REFUSED)
            source = (entry.producer, entry.output)
            consumed = {entry.name: version.version_id}
        if owner.choices:
            group = (
                await current_branch_selection(
                    connection, run_id, owner.path, owner.choices, owner.inputs
                )
                if verify_selection
                else await selected_group(connection, run_id, owner.path, owner.choices)
            )
            if group is None:
                return DependencyDecision(DependencyOutcome.REFUSED)
            if gate_target not in group:
                return DependencyDecision(
                    DependencyOutcome.SKIPPED, "branch_not_selected"
                )
        else:
            choice = await selected_target(
                connection,
                run_id,
                owner.path,
                owner.targets,
                source=source,
                consumed=consumed,
                body=target.body,
                invariant=target.body is not None and owner.inputs[0].invariant,
            )
            if choice is None:
                return DependencyDecision(DependencyOutcome.REFUSED)
            if choice != gate_target:
                return DependencyDecision(
                    DependencyOutcome.SKIPPED, "branch_not_selected"
                )
    if target.mapped is not None and outcome is DependencyOutcome.SATISFIED:
        batch = next(
            (node.batch for node in predecessors if node.batch is not None), None
        )
        if batch is None:
            return DependencyDecision(DependencyOutcome.REFUSED)
        item = await item_decision(
            connection, run_id, target.path, target.mapped, batch
        )
        if item is not DependencyOutcome.SATISFIED:
            return DependencyDecision(
                item,
                "branch_not_selected" if item is DependencyOutcome.SKIPPED else None,
            )
    if (
        target.personal_dag
        and not target.collect_skips
        and any(
            entry.optional and states.get(entry.producer) in FAILURES
            for entry in target.inputs
        )
    ):
        return DependencyDecision(
            DependencyOutcome.UPSTREAM_FAILED, "required_input_unavailable"
        )
    if outcome is not DependencyOutcome.SATISFIED:
        return DependencyDecision(outcome, "trigger_rule_unsatisfied")
    required = decide_dependencies(
        "all_success", tuple(states[path] for path in target.required_predecessors)
    )
    if required is not DependencyOutcome.SATISFIED:
        return DependencyDecision(required, "required_input_unavailable")
    return DependencyDecision(DependencyOutcome.SATISFIED)


async def _unstarted_wait(context: ExpiryContext, node_id: str, status: str) -> bool:
    connection = context.connection
    node = node_instance.c
    unused = select(node.id).where(
        node.id == node_id,
        node.run_id == context.run_id,
        node.top_level.is_(True),
        node.attempt_count == 0,
        node.started_at.is_(None),
        node.consumed_versions == {},
        ~select(1).where(attempt.c.node_instance_id == node_id).exists(),
        ~select(1)
        .where(
            wait.c.node_instance_id == node_id,
            or_(wait.c.subscription.is_not(None), wait.c.observation.is_not(None)),
        )
        .exists(),
    )
    if await connection.scalar(unused) is None:
        return False
    rows = (
        await connection.execute(open_wait_statement(connection.dialect.name, node_id))
    ).all()
    if status == "ready":
        return not rows
    return (
        len(rows) == 1
        and is_identifier(rows[0][0])
        and rows[0][1] == "admission"
        and rows[0][2] is None
    )


async def reconcile_mapped_routes(
    context: ExpiryContext, pin: GraphVersionPin, graph: Graph
) -> bool:
    node = node_instance.c
    gate = node_instance.alias("mapped_control").c
    excluded: list[ColumnElement[bool]] = []
    for name, entry in graph.nodes.items():
        if (
            not is_builtin(entry, "collect")
            or entry.depends_on is MISSING
            or entry.inputs is MISSING
        ):
            continue
        (owner,) = entry.depends_on
        control = graph.nodes[owner]
        if not isinstance(control, BranchNode):
            return False
        group = next(group for group in branch_groups(control.config) if name in group)
        paths = [ref.from_ for ref in entry.inputs.values() if ref.from_ is not MISSING]
        excluded.append(
            and_(
                node.node_path.in_(paths),
                select(gate.id)
                .where(
                    gate.run_id == context.run_id,
                    gate.top_level.is_(True),
                    gate.node_path == owner,
                    gate.kind == "branch",
                    gate.status.in_(FINISHED),
                    or_(
                        gate.status != "succeeded", gate.branch_selection != list(group)
                    ),
                )
                .exists(),
            )
        )
    if not excluded:
        return False
    waiting = set(
        await context.connection.scalars(
            select(node.node_path)
            .where(
                node.run_id == context.run_id,
                node.top_level.is_(True),
                or_(*excluded),
                node.status.in_(("pending", "ready", "waiting")),
                node.attempt_count == 0,
            )
            .limit(len(graph.nodes) + 1)
        )
    )
    if not waiting:
        return False
    readiness = graph_readiness(context.scope, pin, graph)
    changed: set[str] = set()
    for target in readiness.nodes:
        if not (
            target.path in waiting
            and target.control_targets
            or not changed.isdisjoint(target.predecessors)
        ):
            continue
        identity = await context.connection.scalar(
            select(node.id).where(
                node.run_id == context.run_id,
                node.node_path == target.path,
                node.top_level.is_(True),
                node.status.in_(("pending", "ready", "waiting")),
                node.attempt_count == 0,
                node.started_at.is_(None),
                node.consumed_versions == {},
            )
        )
        if identity is None:
            continue
        result = await settle_dependencies(
            context, pin, readiness, identity, target.path
        )
        if result is DependencySettlementState.SETTLED:
            changed.add(target.path)
        elif result is DependencySettlementState.EXPIRED:
            return True
    return bool(changed)


async def _settle_dependencies(
    context: ExpiryContext,
    pin: GraphVersionPin,
    readiness: PreparedReadiness,
    node_id: str,
    node_path: str,
) -> DependencySettlementState:
    context.locks.require_connection(context.connection)
    context.require_capacity()
    if (
        not is_identifier(context.run_id)
        or not is_identifier(node_id)
        or not readiness.matches(context.scope, pin)
        or (
            context.connection.dialect.name == POSTGRESQL
            and not await writable_postgres_transaction(context.connection)
        )
    ):
        return DependencySettlementState.REFUSED
    if (
        await read_promotion_status(
            context.connection, context.scope, pin, context.run_id, context.limits
        )
        != "running"
    ):
        return DependencySettlementState.REFUSED
    nodes = {node.path: node for node in readiness.nodes}
    target = nodes.get(node_path)
    if target is None:
        return DependencySettlementState.REFUSED
    current = await read_dependency_node(
        context.connection,
        context.run_id,
        target.path,
        target.kind,
        target.trigger_rule,
        node_id=node_id,
        body=target.body,
    )
    if current is None:
        return DependencySettlementState.REFUSED
    if current.status in FINISHED:
        return DependencySettlementState.UNCHANGED
    if not current.unbound or not current.unexpired:
        return DependencySettlementState.REFUSED
    if current.status != "pending" and not (
        current.status in ("waiting", "ready")
        and target.body is None
        and target.control_targets
        and await _unstarted_wait(context, node_id, current.status)
    ):
        return DependencySettlementState.REFUSED
    decision = await read_dependencies(
        context.connection,
        context.run_id,
        target,
        tuple(nodes[path] for path in target.predecessors),
        verify_selection=bool(target.control_targets),
    )
    outcome = decision.outcome
    now = normalise_timestamp(context.clock())
    expiry = await observe_run_expiry(context, observed_at=now)
    if expiry is ExpiryState.EXPIRED:
        return DependencySettlementState.EXPIRED
    if expiry is not ExpiryState.ACTIVE or outcome is DependencyOutcome.REFUSED:
        return DependencySettlementState.REFUSED
    if outcome in (DependencyOutcome.SATISFIED, DependencyOutcome.WAITING):
        return DependencySettlementState.UNCHANGED
    if current.status == "waiting":
        closed = await context.connection.execute(
            update(wait)
            .where(
                wait.c.node_instance_id == node_id,
                wait.c.status == "open",
                wait.c.kind == "admission",
                wait.c.attempt_id.is_(None),
                wait.c.subscription.is_(None),
                wait.c.observation.is_(None),
            )
            .values(status="cancelled", updated_at=now)
        )
        if closed.rowcount != 1:
            return DependencySettlementState.REFUSED
    if target.mapped is not None:
        slot = fan_out_item.c
        await context.connection.execute(
            update(fan_out_item)
            .where(
                slot.run_id == context.run_id,
                slot.child_node_prefix == target.path,
                slot.status == "pending",
                slot.attempts == 0,
            )
            .values(status="skipped", updated_at=now)
        )
    await context.connection.execute(
        update(node_instance)
        .where(node_instance.c.id == node_id)
        .values(status=outcome.value, updated_at=now)
    )
    await context.event(
        f"node.{outcome.value}",
        {"node_path": target.instance_path, "reason": decision.reason},
        now,
        node_id,
    )
    await context.mark(now)
    return DependencySettlementState.SETTLED


async def settle_dependencies(
    context: ExpiryContext,
    pin: GraphVersionPin,
    readiness: PreparedReadiness,
    node_id: str,
    node_path: str,
) -> DependencySettlementState:
    try:
        result = await _settle_dependencies(context, pin, readiness, node_id, node_path)
    except asyncio.CancelledError as error:
        clear_exception_details(error)
        raise
    except (
        SQLAlchemyError,
        ValueError,
        TypeError,
        RecursionError,
        OverflowError,
        ExpiryFailed,
    ):
        result = None
    finally:
        del context, pin, readiness, node_id, node_path
    if result is None:
        raise_private_metadata_error(DependencySettlementFailed())
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.logger(COMPONENT).emit(PREPARED, outcome=result.value)
    return result

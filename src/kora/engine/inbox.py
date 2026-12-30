from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256

from pydantic import MISSING
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text, read_approval_cost
from kora.db.run_input_reads import RunInputBinding
from kora.db.tables import (
    approval_request,
    artifact_version,
    attempt,
    event,
    graph,
    graph_version,
    node_instance,
    run,
    wait,
)
from kora.db.types import JsonObject, normalise_timestamp
from kora.engine.approval_cost import calculate_approval_cost
from kora.engine.expiry_context import ExpiryContext, bounded_json
from kora.engine.graph_output_sources import object_at
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.graph_version_identity import (
    CheckedGraphVersionIdentity,
    GraphVersionPin,
)
from kora.engine.quote_evidence import read_quote
from kora.engine.run_settlement import RunSettlementState, settle_run
from kora.ir.checked_review import KINDS
from kora.ir.cost import RunCost
from kora.ir.inbox import InboxStep
from kora.ir.structured_output import same_descriptor
from kora.protocols.authentication import Principal
from kora.protocols.boundary import BoundaryModel
from kora.protocols.inbox import InboxAnswer, InboxItem, Key, QuoteBinding, QuoteFacts

FORM_BYTES = 16_384


class StaleReview(ValueError):
    pass


class Evidence(BoundaryModel):
    result_id: Key
    session_id: Key
    attempt_id: Key
    result_digest: str
    session_digest: str
    schema_digest: str
    source_digest: str


async def evidence(connection: AsyncConnection, run_id: str, agent: str) -> Evidence:
    node, saved, physical = node_instance.c, artifact_version.c, attempt.c
    statement = (
        select(
            saved.output_name,
            saved.id,
            saved.attempt_id,
            saved.digest,
            saved.contract_digest,
            saved.validation_result["source_binding_digest"].as_string(),
        )
        .select_from(
            node_instance.join(attempt, physical.node_instance_id == node.id).join(
                artifact_version, saved.attempt_id == physical.id
            )
        )
        .where(
            node.run_id == run_id,
            node.node_path == agent,
            node.status == "succeeded",
            node.kind == "agent",
            node.top_level.is_(True),
            physical.id == node.current_attempt_id,
            physical.status == "succeeded",
            physical.execution_state == "stopped",
            physical.current_dispatcher_open.is_(False),
            saved.node_instance_id == node.id,
            saved.run_id == run_id,
            saved.status == "published",
            saved.payload_state == "present",
            saved.digest == saved.payload_digest,
            saved.worker_id == physical.worker_id,
            saved.validation_result["outcome"].as_string() == "valid",
        )
        .limit(3)
    )
    rows = (await connection.execute(statement)).all()
    items = {row[0]: row for row in rows}
    if len(rows) != 2 or items.keys() != {"summary", "session"}:
        raise StaleReview()
    summary, session = items["summary"], items["session"]
    if summary[5] != session[5]:
        raise StaleReview()
    return Evidence(
        result_id=summary[1],
        session_id=session[1],
        attempt_id=summary[2],
        result_digest=summary[3],
        session_digest=session[3],
        schema_digest=summary[4],
        source_digest=summary[5],
    )


def consumed_versions(item: InboxItem) -> JsonObject:
    refs: JsonObject = {"result": item.result_id}
    if item.proof is not MISSING:
        refs["evidence"] = item.proof.report_id
    return refs


async def open_review(
    context: ExpiryContext,
    checked: CheckedGraphVersionIdentity,
    step: InboxStep,
    node_id: str,
    proof: QuoteBinding | MISSING = MISSING,
) -> None:
    connection, scope = context.connection, context.scope
    context.require_capacity()
    source = await evidence(connection, context.run_id, step.agent)
    now = normalise_timestamp(context.clock())
    cost = await calculate_approval_cost(
        connection, context.locks, scope.namespace_id, context.run_id, now
    )
    name = await connection.scalar(
        select(graph.c.name).where(
            graph.c.id == scope.graph_id, graph.c.namespace_id == scope.namespace_id
        )
    )
    if not isinstance(name, str) or await connection.scalar(
        select(wait.c.id).where(wait.c.node_instance_id == node_id).limit(1)
    ):
        raise StaleReview()
    if proof is not MISSING and (
        checked.pin
        != GraphVersionPin(scope.graph_id, scope.version_id, proof.execution_contract)
        or object_at(checked.values.ir, ["graph"]).get("id") != name
    ):
        raise StaleReview()
    item = InboxItem(
        version=1 if proof is MISSING else 3,
        proof=proof,
        id=node_id,
        run_id="run_" + context.run_id,
        graph=name,
        graph_version_id="gv_" + scope.version_id,
        step=step.name,
        question=step.question,
        deadline=now + timedelta(hours=1),
        agent=step.agent,
        graph_digest=checked.ir_digest,
        cost_digest=sha256(cost.model_dump_json().encode()).hexdigest(),
        **source.model_dump(),
    )
    timer = context.identifiers.new()
    stamps = {"created_at": now, "updated_at": now}
    await connection.execute(
        insert(wait).values(
            id=timer,
            node_instance_id=node_id,
            kind="approval",
            wake_at=item.deadline,
            status="open",
            **stamps,
        )
    )
    await connection.execute(
        insert(approval_request).values(
            id=item.id,
            node_instance_id=node_id,
            wait_id=timer,
            channel="inbox",
            delivery={
                "version": 1,
                "marker": item.id,
                "desired_state": "open",
                "revision": 1,
            },
            form=item.model_dump(mode="json"),
            context_artifact_version_id=item.result_id,
            bound_digests={"review": item.revision()},
            run_cost_version=1,
            run_cost=cost.model_dump(mode="json"),
            status="pending",
            **stamps,
        )
    )
    await connection.execute(
        update(node_instance)
        .where(node_instance.c.id == node_id)
        .values(
            status="waiting",
            consumed_versions=consumed_versions(item),
            updated_at=now,
        )
    )
    await context.event(
        "node.waiting", {"node_path": step.name, "reason": "approval"}, now, node_id
    )
    await context.event(
        "approval.requested",
        {"approval_id": item.id, "wait_id": timer, "review": item.revision()},
        now,
        node_id,
    )


@dataclass(frozen=True, slots=True)
class Pending:
    scope: GraphResourceScope
    node: str
    timer: str
    item: InboxItem

    @property
    def run_id(self) -> str:
        return self.item.run_id[4:]

    async def require_inventory(self, connection: AsyncConnection) -> None:
        node, physical, timer, req = (
            node_instance.c,
            attempt.c,
            wait.c,
            approval_request.c,
        )
        count = 2 if self.item.proof is MISSING else len(KINDS)
        nodes = select(node.id).where(node.run_id == self.run_id).limit(count + 1).cte()
        ids = select(nodes.c.id)
        stopped = (
            select(1)
            .select_from(
                node_instance.join(attempt, physical.node_instance_id == node.id)
            )
            .where(
                node.run_id == self.run_id,
                node.kind == "agent",
                node.node_path == self.item.agent,
                node.status == "succeeded",
                node.top_level.is_(True),
                node.subgraph_attempt == 1,
                node.attempt_count == 1,
                node.deadline_expired_at.is_(None),
                node.current_attempt_id == physical.id,
                physical.id == self.item.attempt_id,
                physical.number == 1,
                physical.status == "succeeded",
                physical.desired_state == "run",
                physical.execution_state == "stopped",
                physical.recovery_required.is_(False),
                physical.current_dispatcher_open.is_(False),
                physical.lease_owner.is_(None),
                physical.lease_until.is_(None),
            )
        )
        checked = select(1).where(
            stopped.exists(),
            ~ids.offset(count).exists(),
            ~select(1)
            .where(
                physical.node_instance_id.in_(ids), physical.id != self.item.attempt_id
            )
            .exists(),
            ~select(1)
            .where(
                timer.node_instance_id.in_(ids),
                timer.status == "open",
                timer.id != self.timer,
            )
            .exists(),
            ~select(1)
            .where(req.node_instance_id.in_(ids), req.id != self.item.id)
            .exists(),
        )
        if await connection.scalar(checked) is None:
            raise StaleReview()

    async def verified_quote(self, connection: AsyncConnection) -> QuoteFacts | MISSING:
        if self.item.proof is MISSING:
            return MISSING
        scope = self.scope
        try:
            return await read_quote(
                connection,
                RunInputBinding(
                    scope.namespace_id, scope.graph_id, scope.version_id, self.run_id
                ),
                self.item.result_id,
                self.item.result_digest,
                binding=self.item.proof,
                reviewing=True,
            )
        except ValueError:
            raise StaleReview() from None

    async def verify(self, connection: AsyncConnection) -> RunCost:
        await self.require_inventory(connection)
        cost = (
            await read_approval_cost(connection, self.scope.namespace_id, self.item.id)
        ).snapshot
        source = await evidence(connection, self.run_id, self.item.agent)
        if (
            cost is None
            or sha256(cost.model_dump_json().encode()).hexdigest()
            != self.item.cost_digest
            or source
            != Evidence.model_validate(
                self.item.model_dump(include=set(Evidence.model_fields))
            )
        ):
            raise StaleReview()
        return cost


async def request_status(
    connection: AsyncConnection, namespace_id: str, request_id: str
) -> str | None:
    req, node = approval_request.c, node_instance.c
    statement = (
        select(req.status)
        .select_from(
            approval_request.join(node_instance, req.node_instance_id == node.id).join(
                run, node.run_id == run.c.id
            )
        )
        .where(
            run.c.namespace_id == namespace_id,
            req.channel == "inbox",
            req.id == request_id,
        )
    )
    status = await connection.scalar(statement)
    return status if isinstance(status, str) else None


async def pending(
    connection: AsyncConnection,
    namespace_id: str,
    *,
    request_id: str | None = None,
    after: str | None = None,
    run_id: str | None = None,
) -> list[Pending]:
    node, parent, timer, req = node_instance.c, run.c, wait.c, approval_request.c
    statement = (
        select(
            req.id,
            node.id,
            timer.id,
            parent.id,
            parent.graph_id,
            parent.graph_version_id,
            graph.c.name,
            graph_version.c.ir_digest,
            node.node_path,
            timer.wake_at,
            timer.created_at,
            req.context_artifact_version_id,
            bounded_text(connection, req.form, FORM_BYTES),
            bounded_json(req.bound_digests, 512),
            bounded_json(node.consumed_versions, 512),
            bounded_json(req.delivery, 1024),
        )
        .select_from(
            approval_request.join(wait, req.wait_id == timer.id)
            .join(node_instance, req.node_instance_id == node.id)
            .join(run, node.run_id == parent.id)
            .join(graph, graph.c.id == parent.graph_id)
            .join(graph_version, graph_version.c.id == parent.graph_version_id)
        )
        .where(
            parent.namespace_id == namespace_id,
            parent.status == "running",
            parent.target_key.is_(None),
            parent.target_held_since.is_(None),
            parent.finished_at.is_(None),
            parent.deadline_expired_at.is_(None),
            graph.c.namespace_id == namespace_id,
            graph_version.c.graph_id == parent.graph_id,
            req.id == node.id,
            req.channel == "inbox",
            req.status == "pending",
            req.response.is_(None),
            req.approver.is_(None),
            req.created_at == timer.created_at,
            req.bound_commit_sha.is_(None),
            node.top_level.is_(True),
            node.status == "waiting",
            node.subgraph_attempt == 1,
            node.deadline_expired_at.is_(None),
            node.kind == "human_input",
            node.current_attempt_id.is_(None),
            node.attempt_count == 0,
            timer.node_instance_id == node.id,
            timer.status == "open",
            timer.kind == "approval",
            timer.reason.is_(None),
            timer.attempt_id.is_(None),
        )
        .order_by(req.id)
        .limit(26)
    )
    if request_id is not None:
        statement = statement.where(req.id == request_id)
    if after is not None:
        if await request_status(connection, namespace_id, after) is None:
            raise StaleReview()
        statement = statement.where(req.id > after)
    if run_id is not None:
        statement = statement.where(parent.id == run_id)
    result: list[Pending] = []
    for row in await connection.execute(statement):
        (
            identity,
            node_id,
            wait_id,
            owner,
            graph_id,
            version,
            name,
            digest,
            path,
            wake,
            opened,
            source,
            raw,
            binding,
            consumed,
            delivery,
        ) = row
        try:
            item = InboxItem.model_validate_json(raw)
        except ValueError:
            raise StaleReview() from None
        if (
            (identity, owner, version, name, digest, path, wake, source)
            != (
                item.id,
                item.run_id[4:],
                item.graph_version_id[3:],
                item.graph,
                item.graph_digest,
                item.step,
                item.deadline,
                item.result_id,
            )
            or wake != opened + timedelta(hours=1)
            or binding != {"review": item.revision()}
            or consumed != consumed_versions(item)
            or not same_descriptor(
                delivery,
                {
                    "version": 1,
                    "marker": item.id,
                    "desired_state": "open",
                    "revision": 1,
                },
            )
        ):
            raise StaleReview()
        result.append(
            Pending(
                GraphResourceScope(namespace_id, graph_id, version),
                node_id,
                wait_id,
                item,
            )
        )
    return result


async def resolve_review(
    context: ExpiryContext,
    *,
    reply: tuple[Principal, InboxAnswer, Callable[[], bool]] | None = None,
) -> str | None:
    context.locks.require_connection(context.connection)
    context.require_capacity()
    connection = context.connection
    reviews = await pending(
        connection, context.scope.namespace_id, run_id=context.run_id
    )
    if len(reviews) != 1 or reviews[0].scope != context.scope:
        return None
    review = reviews[0]
    item = review.item
    expired = normalise_timestamp(context.clock()) >= item.deadline
    if reply is None and not expired:
        return None
    if reply is not None and not expired:
        await review.verify(connection)
        await review.verified_quote(connection)
    else:
        await review.require_inventory(connection)
    now = normalise_timestamp(context.clock())
    expired = expired or now >= item.deadline
    if not expired and (
        reply is None or reply[1].revision != item.revision() or not reply[2]()
    ):
        return None
    actor: JsonObject | None = None
    response: JsonObject | None = None
    status = "expired"
    if not expired and reply is not None:
        principal, answer, _ = reply
        actor = {
            "kind": "user",
            "owner": principal.owner,
            "token_id": principal.token_id,
        }
        response = {"version": 1, **answer.model_dump(mode="json")}
        status = "approved" if answer.decision == "approve" else "rejected"
    await connection.execute(
        update(approval_request)
        .where(approval_request.c.id == item.id)
        .values(
            status=status,
            response=response,
            approver=actor,
            updated_at=now,
            delivery={
                "version": 1,
                "marker": item.id,
                "desired_state": "closed",
                "revision": 2,
            },
        )
    )
    await connection.execute(
        update(wait)
        .where(wait.c.id == review.timer)
        .values(status="expired" if expired else "resolved", updated_at=now)
    )
    outcome = "succeeded" if status == "approved" else "failed"
    await connection.execute(
        update(node_instance)
        .where(node_instance.c.id == review.node)
        .values(status=outcome, updated_at=now)
    )
    payload: JsonObject = {
        "approval_id": item.id,
        "review": item.revision(),
        "status": status,
    }
    if actor is None:
        await context.event("approval.expired", payload, now, review.node)
    else:
        await connection.execute(
            insert(event).values(
                id=context.identifiers.new(),
                namespace_id=context.scope.namespace_id,
                run_id=context.run_id,
                node_instance_id=review.node,
                kind="approval.responded",
                actor=actor,
                payload=payload,
                at=now,
                created_at=now,
                updated_at=now,
            )
        )
    await context.event(
        "node." + outcome,
        {
            "node_path": item.step,
            "reason": None if outcome == "succeeded" else "approval_" + status,
        },
        now,
        review.node,
    )
    if (
        await settle_run(context) is not RunSettlementState.SETTLED
        or (
            await connection.scalar(
                select(run.c.status).where(run.c.id == context.run_id)
            )
        )
        != outcome
    ):
        raise StaleReview()
    return status

from hashlib import sha256

from sqlalchemy import select, update

from kora.db.run_input_reads import RunInputBinding
from kora.db.tables import artifact_version, node_instance
from kora.db.types import normalise_timestamp
from kora.engine.branch_selection import (
    BranchFailure,
    BranchInputs,
    evaluate_branch,
    record_selection,
)
from kora.engine.dependency_settlement import (
    DependencySettlementState,
    settle_dependencies,
)
from kora.engine.expiry_context import ExpiryContext
from kora.engine.graph_cel_facts import checked_saved_facts
from kora.engine.graph_projection_paths import GraphProjectionReadLimits
from kora.engine.graph_version_identity import CheckedGraphVersionIdentity
from kora.engine.inbox import evidence, open_review
from kora.engine.quote_evidence import (
    evaluation,
    params_for,
    prepare_proof,
)
from kora.engine.readiness import PreparedReadiness
from kora.ir.checked_review import (
    CONDITION,
    KINDS,
    ROUTE,
    STOP,
    QuoteUnavailable,
    checked_review,
    quote_report,
)
from kora.ir.json import JsonObject
from kora.ir.node import ErrorClass, ExecutionFailureReason
from kora.ir.structured_output import parse_structured_output_json, same_descriptor
from kora.ir.topology import BranchNode
from kora.ir.vcs_ref_json import canonical_bytes


async def finish_node(
    context: ExpiryContext,
    identity: str,
    path: str,
    status: str,
    consumed: JsonObject,
    reason: str | None = None,
) -> None:
    now = normalise_timestamp(context.clock())
    node = node_instance.c
    saved = await context.connection.scalar(
        update(node_instance)
        .where(
            node.id == identity,
            node.run_id == context.run_id,
            node.status == "pending",
            node.consumed_versions == {},
            node.branch_selection.is_(None),
        )
        .values(status=status, updated_at=now, consumed_versions=consumed)
        .returning(node.id)
    )
    if saved != identity:
        raise QuoteUnavailable()
    await context.event(
        "node." + status, {"node_path": path, "reason": reason}, now, identity
    )


async def advance_review(
    context: ExpiryContext,
    checked: CheckedGraphVersionIdentity,
    readiness: PreparedReadiness,
    limits: GraphProjectionReadLimits,
    attempt_id: str,
    success: bool,
    inputs: BranchInputs | None,
) -> bool | BranchFailure:
    _, document, sites = checked_saved_facts(
        checked.canonical_ir, checked.values.execution_contract, limits.cel
    )
    step = checked_review(document)
    if (
        step is None
        or len(sites) != 2
        or sites[1].path != ("graph", "nodes", "review", "config", "approve_when")
        or sites[1].authored
        or sites[0].path != ("graph", "nodes", ROUTE, "config", "cases", 0, "when")
        or not isinstance(branch := document.graph.nodes[ROUTE], BranchNode)
    ):
        raise QuoteUnavailable()
    connection = context.connection
    node = node_instance.c
    rows = (
        await connection.execute(
            select(node.id, node.node_path, node.kind)
            .where(
                node.run_id == context.run_id,
                node.status == "pending",
                node.node_path.in_(list(KINDS)),
                node.trigger_rule == "all_success",
                node.deadline_expired_at.is_(None),
                node.top_level.is_(True),
                node.subgraph_attempt == 1,
                node.attempt_count == 0,
                node.current_attempt_id.is_(None),
                node.branch_selection.is_(None),
                node.consumed_versions == {},
                node.started_at.is_(None),
            )
            .limit(len(KINDS))
        )
    ).all()
    if len(rows) != len(KINDS) - 1 or {path: kind for _, path, kind in rows} != {
        name: kind for name, kind in KINDS.items() if kind != "agent"
    }:
        raise QuoteUnavailable()
    ids = {path: identity for identity, path, _ in rows}
    if await connection.scalar(
        select(artifact_version.c.id)
        .where(artifact_version.c.node_instance_id.in_(list(ids.values())))
        .limit(1)
    ):
        raise QuoteUnavailable()
    active: str | BranchFailure | None = "quote_source" if success else None
    proof = None
    for target in readiness.nodes[1:]:
        path = target.path
        identity = ids[path]
        state = await settle_dependencies(
            context, checked.pin, readiness, identity, path
        )
        if active != path:
            if state != DependencySettlementState.SETTLED:
                raise QuoteUnavailable()
            continue
        if state != DependencySettlementState.UNCHANGED:
            raise QuoteUnavailable()
        if path == "quote_source":
            source = await evidence(connection, context.run_id, step.agent)
            if (
                inputs is None
                or source.attempt_id != attempt_id
                or source.result_digest != sha256(inputs.summary).hexdigest()
            ):
                raise QuoteUnavailable()
            answer = parse_structured_output_json(inputs.summary).value
            scope = context.scope
            binding = RunInputBinding(
                scope.namespace_id, scope.graph_id, scope.version_id, context.run_id
            )
            try:
                params = await params_for(connection, binding)
                if not isinstance(answer, dict) or not same_descriptor(
                    inputs.params, params
                ):
                    raise QuoteUnavailable()
                report = quote_report(params, answer, context.run_id, source.result_id)
            except ValueError:
                active = BranchFailure(ErrorClass.ARTIFACT_INVALID)
                await finish_node(
                    context, identity, path, "failed", {}, active.reason.value
                )
                continue
            proof = prepare_proof(
                checked, report, context.identifiers.new(), context.identifiers.new()
            )
            await proof.publish(context, identity)
            await finish_node(
                context, identity, path, "succeeded", {"answer": source.result_id}
            )
            active = ROUTE
        elif proof is None or inputs is None:
            raise QuoteUnavailable()
        elif path == ROUTE:
            value = await evaluate_branch(
                context,
                document,
                document.graph,
                branch,
                CONDITION,
                sites[0],
                BranchInputs(canonical_bytes(proof.report), inputs.params),
                "proof",
                limits,
                f"graph.nodes.{ROUTE}.config.cases[0].when",
            )
            if (
                not isinstance(value, BranchFailure)
                and value is not proof.report["matched"]
            ):
                raise QuoteUnavailable()
            active = (
                value
                if isinstance(value, BranchFailure)
                else step.name
                if value
                else STOP
            )
            await record_selection(
                context,
                identity,
                ROUTE,
                {"proof": proof.binding.report_id},
                active if isinstance(active, BranchFailure) else (active,),
            )
        elif path == STOP:
            active = BranchFailure(ExecutionFailureReason.MANUAL_SOURCE_VERIFICATION)
            await finish_node(
                context,
                identity,
                path,
                "failed",
                {"proof": proof.binding.report_id},
                active.reason.value,
            )
        elif path == step.name:
            if await evaluation(connection, context.run_id):
                await finish_node(
                    context, identity, path, "skipped", {}, "evaluation_cutoff"
                )
                active = None
            else:
                await open_review(context, checked, step, identity, proof.binding)
                await context.mark(context.clock())
        else:
            raise QuoteUnavailable()
    if isinstance(active, BranchFailure):
        return active
    return active == step.name

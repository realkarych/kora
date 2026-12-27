from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256

from sqlalchemy import select

from kora.db.tables import event, run
from kora.db.types import canonical_json
from kora.engine.bound_approval import (
    MAX_FORM_BYTES,
    BoundApprovalSpec,
    open_bound_approval,
)
from kora.engine.branch_selection import BranchFailure, BranchInputs
from kora.engine.checked_review import finish_node
from kora.engine.expiry_context import ExpiryContext
from kora.engine.inbox import evidence
from kora.engine.repair_plan import CheckedChange, RepairPlan, review_form
from kora.ir.inbox import InboxStep
from kora.ir.json import JsonObjectField
from kora.ir.node import ErrorClass, EventReason, ExecutionFailureReason


class RepairNeeded(RuntimeError):
    def __init__(self, proposal: bytes, question: str) -> None:
        super().__init__("The pending review requires an independent check.")
        self.proposal = proposal
        self.question = question


@dataclass(slots=True, repr=False)
class RepairReview:
    plan: RepairPlan
    proposal_digest: str | None = None
    change: CheckedChange | ErrorClass | None = None
    opened: bool = False

    async def checked(self, run_id: str, request: RepairNeeded) -> "RepairReview":
        change = await self.plan.verify(run_id, request.proposal, request.question)
        return RepairReview(self.plan, sha256(request.proposal).hexdigest(), change)

    async def open(
        self,
        context: ExpiryContext,
        step: InboxStep,
        node_id: str,
        attempt_id: str,
        inputs: BranchInputs | None,
    ) -> bool | BranchFailure:
        plan = self.plan
        source = await evidence(context.connection, context.run_id, step.agent)
        if (
            context.scope.version_id != plan.version_id
            or inputs is None
            or source.attempt_id != attempt_id
            or source.result_digest != sha256(inputs.summary).hexdigest()
        ):
            raise ValueError("repair evidence unavailable")
        trigger = run.c.trigger
        expected = trigger["kind"].as_string() == "manual"
        if plan.label is not None:
            expected = (trigger["kind"].as_string() == "webhook") & (
                trigger["binding_id"].as_string() == plan.label.binding_id
            )
        owners = (
            (
                await context.connection.execute(
                    select(event.c.actor["owner"].as_string())
                    .select_from(run.join(event, event.c.run_id == run.c.id))
                    .where(
                        run.c.id == context.run_id,
                        expected,
                        run.c.idempotency_key == plan.key,
                        event.c.kind == "run.created",
                        event.c.actor["kind"].as_string() == "user",
                    )
                    .limit(2)
                )
            )
            .scalars()
            .all()
        )
        if (
            len(owners) != 1
            or not isinstance(owners[0], str)
            or not owners[0]
            or (plan.label is not None and owners[0] != plan.label.owner_id)
        ):
            return await _failed(context, node_id, step.name, source.result_id)
        if self.proposal_digest is None:
            raise RepairNeeded(inputs.summary, step.question)
        change = self.change
        if self.proposal_digest != source.result_digest or change is None:
            return await _failed(context, node_id, step.name, source.result_id)
        if isinstance(change, ErrorClass):
            return await _failed(context, node_id, step.name, source.result_id, change)
        ref = change.ref
        form = review_form(
            step.question,
            change.diff,
            change.baseline,
            change.verification,
            plan.publisher,
            plan.label,
        )
        if (
            ref.repo != plan.repo
            or ref.base_commit != plan.base
            or ref.changed_paths != (plan.path,)
            or ref.branch != f"kora/review/{context.run_id}"
            or ref.pushed_by.kind != "local_service"
            or len(canonical_json(form).encode()) > MAX_FORM_BYTES
        ):
            return await _failed(context, node_id, step.name, source.result_id)
        await open_bound_approval(
            context,
            BoundApprovalSpec(
                node_id=node_id,
                node_path=step.name,
                context_artifact_version_id=source.result_id,
                bound_commit_sha=ref.commit,
                target_ref=ref,
                form=JsonObjectField(form),
                gate_digests={
                    "repair.initiator": sha256(owners[0].encode()).hexdigest(),
                    "repair.check": plan.check_digest,
                    "repair.form": sha256(canonical_json(form).encode()).hexdigest(),
                    "repair.original": change.original_digest,
                    "repair.replacement": change.replacement_digest,
                    "repair.proposal": source.result_digest,
                    "repair.diff": sha256(change.diff.encode()).hexdigest(),
                    "repair.baseline": sha256(change.baseline.encode()).hexdigest(),
                    "repair.verification": sha256(
                        change.verification.encode()
                    ).hexdigest(),
                },
                wake_at=context.clock() + timedelta(hours=1),
            ),
        )
        await context.mark(context.clock())
        self.opened = True
        return True

    async def attach(self) -> None:
        if self.opened and isinstance(self.change, CheckedChange):
            await self.change.attach()


async def _failed(
    context: ExpiryContext,
    node_id: str,
    step: str,
    result_id: str,
    reason: EventReason = ExecutionFailureReason.MANUAL_SOURCE_VERIFICATION,
) -> BranchFailure:
    await finish_node(
        context, node_id, step, "failed", {"result": result_id}, reason.value
    )
    return BranchFailure(reason)

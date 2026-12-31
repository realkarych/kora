from datetime import datetime
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text
from kora.db.tables import (
    approval_request,
    artifact_version,
    event,
    graph_version,
    node_instance,
    run,
    wait,
)
from kora.db.team_authentication import TeamAuthorityInvalid, TeamDirectory
from kora.db.types import canonical_json
from kora.engine.bound_approval import read_bound_approval
from kora.engine.draft_change_request import approved_draft
from kora.engine.graph_accounts import GraphAccountRejected, GraphAccounts
from kora.ir.json import JsonObject
from kora.protocols.inbox import InboxItem
from kora.protocols.publisher import (
    ConfluenceTarget,
    Destination,
    GitHubIssueTarget,
    Grant,
    PublicationIntent,
    PublisherCatalog,
    PublisherRefused,
    RepositoryTarget,
    TelegramTarget,
)


def review_question(target: Destination) -> str:
    if isinstance(target, GitHubIssueTarget):
        raise PublisherRefused()
    if isinstance(target, RepositoryTarget):
        return (
            f"Open a draft request on {target.kind} for {target.repo} "
            f"into {target.base_branch} via {target.name}?"
        )
    if isinstance(target, ConfluenceTarget):
        return (
            f"Create a Confluence page on {target.site}.atlassian.net in space "
            f"{target.space} under page {target.parent_page} via {target.name}?"
        )
    return (
        f"Send this summary to Telegram chat {target.chat_id} via {target.name} "
        f"with a limit of {target.max_bytes} bytes?"
    )


def code_review_form(
    target: RepositoryTarget, diff: str, verification: str
) -> JsonObject:
    return {
        "kind": "publication",
        "destination": target.model_dump(mode="json"),
        "question": review_question(target),
        "diff": diff,
        "verification": verification,
    }


async def preflight(
    connection: AsyncConnection,
    catalog: PublisherCatalog,
    grant: Grant,
    *,
    deployment_digest: str | None = None,
) -> Destination:
    binding = catalog.preflight(grant)
    version = graph_version.c
    digest = await connection.scalar(
        select(version.deployment_digest).where(
            version.id == grant.graph_version_id,
            version.graph_id == grant.graph_id,
            version.status == "active",
        )
    )
    if digest is None or deployment_digest is not None and digest != deployment_digest:
        raise PublisherRefused()
    try:
        await GraphAccounts().require_for_skip(
            connection, grant.namespace_id, grant.graph_id, lock=False
        )
    except GraphAccountRejected:
        raise PublisherRefused() from None
    return binding.target


async def _code_review(
    writer: AsyncConnection, intent: PublicationIntent, target: RepositoryTarget
) -> tuple[str, datetime]:
    grant = intent.grant
    key = intent.approval_id
    if key is None:
        raise PublisherRefused()
    record = await read_bound_approval(writer, grant.namespace_id, key)
    draft = await approved_draft(writer, grant.namespace_id, key)
    if record is None or draft is None:
        raise PublisherRefused()
    item = record.item
    ref = item.target_ref
    diff, verification = item.form.get("diff"), item.form.get("verification")
    if not isinstance(diff, str) or not isinstance(verification, str):
        raise PublisherRefused()
    expected = code_review_form(target, diff, verification)
    if (
        not diff
        or not verification
        or sha256(diff.encode()).hexdigest() != intent.artifact_digest
        or sha256(verification.encode()).hexdigest()
        != intent.checks.get("verification")
        or not record.evidence_valid
        or not draft.active
        or draft.observation.draft_action is not None
        or record.node_id != intent.node_id
        or record.run_id != intent.run_id
        or item.channel != "inbox"
        or item.deadline is None
        or item.context_artifact_version_id != intent.artifact_id
        or item.bound_commit_sha != intent.commit
        or item.observed_head_sha != intent.commit
        or ref is None
        or ref.base_commit != intent.base_commit
        or ref.branch != intent.branch
        or ref.repo != target.repo
        or ref.pushed_by.stable_id == draft.reviewer
        or item.bound_digests
        != {**intent.checks, "publication.artifact": intent.artifact_digest}
        or canonical_json(item.form) != canonical_json(expected)
        or item.revision() != draft.revision
        or draft.revision != intent.approval_revision
    ):
        raise PublisherRefused()
    authors = (
        await writer.scalars(
            select(event.c.actor["owner"].as_string())
            .where(
                event.c.run_id == intent.run_id,
                event.c.namespace_id == grant.namespace_id,
                event.c.kind == "run.created",
                event.c.actor["kind"].as_string() == "user",
            )
            .limit(2)
        )
    ).all()
    if len(authors) != 1 or not authors[0] or authors[0] == draft.reviewer:
        raise PublisherRefused()
    return draft.reviewer, item.deadline


async def _artifact_review(
    writer: AsyncConnection, intent: PublicationIntent
) -> tuple[str, datetime]:
    req, timer = approval_request.c, wait.c
    row = (
        await writer.execute(
            select(
                bounded_text(writer, req.form, 16384),
                req.approver["owner"].as_string(),
                timer.wake_at,
            )
            .select_from(approval_request.join(wait, req.wait_id == timer.id))
            .where(
                req.id == intent.approval_id,
                req.node_instance_id == intent.node_id,
                req.status == "approved",
                req.channel == "inbox",
                req.context_artifact_version_id == intent.artifact_id,
                req.bound_commit_sha.is_(None),
                req.bound_digests["review"].as_string() == intent.approval_revision,
                req.response["version"].as_integer() == 1,
                req.response["decision"].as_string() == "approve",
                req.response["revision"].as_string() == intent.approval_revision,
                req.approver["kind"].as_string() == "user",
                req.evaluation_error.is_(None),
                timer.node_instance_id == intent.node_id,
                timer.kind == "approval",
                timer.status == "resolved",
                timer.evaluation_error.is_(None),
            )
        )
    ).one_or_none()
    if row is None or not row[0] or not isinstance(row[1], str):
        raise PublisherRefused()
    item = InboxItem.model_validate_json(row[0])
    if (
        item.id != intent.approval_id
        or item.id != intent.node_id
        or item.run_id != "run_" + intent.run_id
        or item.graph_version_id != "gv_" + intent.grant.graph_version_id
        or item.step != intent.grant.step
        or item.question != review_question(intent.target)
        or item.deadline != row[2]
        or item.result_id != intent.artifact_id
        or item.result_digest != intent.artifact_digest
        or item.revision() != intent.approval_revision
        or intent.checks != {"schema": item.schema_digest, "source": item.source_digest}
    ):
        raise PublisherRefused()
    return row[1], item.deadline


async def guard_publication(
    writer: AsyncConnection, intent: PublicationIntent, payload: bytes
) -> datetime | None:
    grant, target = intent.grant, intent.target
    parent, node, saved = run.c, node_instance.c, artifact_version.c
    if (
        sha256(payload).hexdigest() != intent.artifact_digest
        or not payload
        or isinstance(target, TelegramTarget)
        and len(payload) > target.max_bytes
    ):
        raise PublisherRefused()
    query = (
        select(parent.id)
        .select_from(
            run.join(node_instance, node.run_id == parent.id).join(
                artifact_version, saved.run_id == parent.id
            )
        )
        .where(
            parent.namespace_id == grant.namespace_id,
            parent.id == intent.run_id,
            parent.graph_id == grant.graph_id,
            parent.graph_version_id == grant.graph_version_id,
            ((parent.status == "running") & parent.finished_at.is_(None))
            | (
                (parent.status == "succeeded")
                & parent.finished_at.is_not(None)
                & parent.needs_scheduling
                & (not isinstance(target, RepositoryTarget))
            ),
            parent.deadline_expired_at.is_(None),
            node.id == intent.node_id,
            node.node_path == grant.step,
            node.status == "succeeded",
            node.top_level.is_(True),
            saved.id == intent.artifact_id,
            saved.status == "published",
            saved.payload_state == "present",
            saved.validation_result["outcome"].as_string() == "valid",
            saved.digest == intent.artifact_digest,
            saved.payload_digest == intent.artifact_digest,
            saved.size == len(payload),
        )
    )
    if not isinstance(target, RepositoryTarget):
        query = query.where(
            saved.output_name == "summary",
            saved.type_name == "StructuredOutput",
            saved.contract_digest == intent.checks.get("schema"),
            saved.validation_result["source_binding_digest"].as_string()
            == intent.checks.get("source"),
        )
        if intent.checks.keys() != {"schema", "source"}:
            raise PublisherRefused()
    if target.require_approval:
        query = query.where(node.kind == "human_input")
    else:
        query = query.where(saved.node_instance_id == node.id, node.kind == "agent")
    if await writer.scalar(query) != intent.run_id:
        raise PublisherRefused()
    try:
        await GraphAccounts().guard_claim(
            writer, grant.namespace_id, grant.graph_id, intent.run_id
        )
        if not target.require_approval:
            return None
        reviewer, deadline = (
            await _code_review(writer, intent, target)
            if isinstance(target, RepositoryTarget)
            else await _artifact_review(writer, intent)
        )
        expiry = await TeamDirectory().reviewer_expiry(
            writer, reviewer, grant.namespace_id, None, lock=True
        )
    except (TeamAuthorityInvalid, GraphAccountRejected):
        raise PublisherRefused() from None
    if expiry is None:
        raise PublisherRefused()
    return min(expiry, deadline)

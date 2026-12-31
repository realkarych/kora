from datetime import datetime
from typing import Literal

from pydantic import Field
from sqlalchemy import ColumnElement, delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import attempt, node_instance, run
from kora.db.tables import personal_publication_action as actions
from kora.db.tables import publication_dedup as dedup
from kora.db.types import POSTGRESQL
from kora.ir.json import JsonObject, JsonObjectField, JsonValue
from kora.ir.personal_extensions import PublicationSpec
from kora.protocols.boundary import BoundaryModel
from kora.protocols.publisher import (
    DedupKey,
    Mention,
    PublicationIntent,
    PublisherRefused,
    PublisherReply,
)
from kora.protocols.worker_claim_system import ClaimSystem


class PublicationConflict(Exception):
    pass


class Reservation(BoundaryModel):
    intent: PublicationIntent
    key: DedupKey | None
    on_existing: Literal["reuse", "skip", "fail"]
    notify_inbox: bool
    mentions: tuple[Mention, ...] = Field(max_length=8)
    issue: JsonObjectField | None
    title: str = Field(max_length=256)
    summary: str = Field(max_length=1024)
    prior: bool = False
    expected_id: str | None = None
    expected_url: str | None = None
    expected_head: str | None = None


def read_reservation(document: JsonValue) -> tuple[JsonObject, Reservation]:
    if not isinstance(document, dict):
        raise PublisherRefused()
    return document, Reservation.model_validate(document.get("reservation"))


def _dedup_scope(saved: Reservation) -> tuple[ColumnElement[bool], ...]:
    grant = saved.intent.grant
    c = dedup.c
    return (
        c.namespace_id == grant.namespace_id,
        c.graph_id == grant.graph_id,
        c.destination == grant.destination,
        c.dedup_key == saved.key,
    )


async def _active(
    writer: AsyncConnection, claim: ClaimSystem, node: str, now: datetime
) -> None:
    current = await writer.scalar(
        select(attempt.c.id)
        .select_from(
            run.join(node_instance, node_instance.c.run_id == run.c.id).join(
                attempt, attempt.c.node_instance_id == node_instance.c.id
            )
        )
        .where(
            run.c.id == claim.run_id,
            run.c.namespace_id == claim.namespace_id,
            run.c.status == "running",
            node_instance.c.id == node,
            node_instance.c.current_attempt_id == claim.attempt_id,
            attempt.c.id == claim.attempt_id,
            attempt.c.status == "claimed",
            attempt.c.desired_state == "run",
            attempt.c.lease_epoch == claim.lease_epoch,
            attempt.c.lease_until > now,
            attempt.c.execution_request.is_not(None),
        )
        .with_for_update()
    )
    if current is None:
        raise PublicationConflict()


async def reserve(
    writer: AsyncConnection,
    claim: ClaimSystem,
    saved: Reservation,
    rid: str,
    now: datetime,
    action: JsonObject,
) -> tuple[str, Reservation, bool]:
    intent = saved.intent
    grant = intent.grant
    await _active(writer, claim, intent.node_id, now)
    existing = (
        await writer.execute(
            select(
                actions.c.reservation_id,
                actions.c.intent_digest,
                actions.c.action_document,
            ).where(
                actions.c.run_id == intent.run_id,
                actions.c.node_instance_id == intent.node_id,
            )
        )
    ).one_or_none()
    if existing is not None:
        if existing[1] != intent.digest() or "reservation" not in existing[2]:
            raise PublicationConflict()
        return (
            existing[0],
            Reservation.model_validate(existing[2]["reservation"]),
            False,
        )
    if saved.key:
        create = postgres_insert if writer.dialect.name == POSTGRESQL else sqlite_insert
        won = await writer.scalar(
            create(dedup)
            .values(
                namespace_id=grant.namespace_id,
                graph_id=grant.graph_id,
                destination=grant.destination,
                dedup_key=saved.key,
                latest_run_id=intent.run_id,
                external_kind=intent.target.kind,
                updated_at=now,
            )
            .on_conflict_do_nothing()
            .returning(dedup.c.latest_run_id)
        )
        if won is None:
            prior = (
                await writer.execute(
                    select(
                        dedup.c.external_id,
                        dedup.c.external_url,
                        dedup.c.observed_head_sha,
                    ).where(*_dedup_scope(saved))
                )
            ).one()
            saved = Reservation.model_validate(
                dict(saved)
                | {
                    "prior": True,
                    "expected_id": prior[0],
                    "expected_url": prior[1],
                    "expected_head": prior[2],
                }
            )
    await writer.execute(
        insert(actions).values(
            run_id=intent.run_id,
            node_instance_id=intent.node_id,
            attempt_id=claim.attempt_id,
            reservation_id=rid,
            destination=grant.destination,
            provider=intent.target.kind,
            mode="live",
            dedup_key=saved.key,
            on_existing=saved.on_existing,
            intent_digest=intent.digest(),
            state="reserved",
            bound_commit_sha=intent.commit,
            branch_name=intent.branch if intent.commit else None,
            action_document={
                "reservation": saved.model_dump(mode="json"),
                "action": action,
            },
            created_at=now,
            updated_at=now,
        )
    )

    return rid, saved, True


async def complete_publication(
    writer: AsyncConnection,
    rid: str,
    saved: Reservation,
    reply: PublisherReply,
    state: str,
    document: JsonObject,
    now: datetime,
) -> None:
    intent = saved.intent
    confirmed = reply.status in ("created", "observed")
    number = str(reply.number) if confirmed else None
    changed = await writer.scalar(
        update(actions)
        .where(
            actions.c.reservation_id == rid,
            actions.c.intent_digest == intent.digest(),
            actions.c.state.in_(("reserved", "branch_published", "uncertain")),
        )
        .values(
            state=state,
            action_document=document,
            updated_at=now,
            external_id=number,
            external_url=reply.url,
            observed_head_sha=reply.head_sha,
        )
        .returning(actions.c.run_id)
    )
    if changed is None:
        raise PublicationConflict()
    if saved.key:
        if confirmed and state != "skipped":
            await writer.execute(
                update(dedup)
                .where(*_dedup_scope(saved))
                .values(
                    latest_run_id=intent.run_id,
                    external_id=number,
                    external_url=reply.url,
                    observed_head_sha=reply.head_sha,
                    updated_at=now,
                )
            )
        elif not saved.prior and state in ("failed", "skipped"):
            await writer.execute(
                delete(dedup).where(
                    *_dedup_scope(saved),
                    dedup.c.external_id.is_(None),
                    dedup.c.latest_run_id == intent.run_id,
                )
            )


async def branch_published(
    writer: AsyncConnection, claim: ClaimSystem, node: str, rid: str, now: datetime
) -> None:
    await _active(writer, claim, node, now)
    document = (
        await writer.execute(
            select(actions.c.action_document).where(actions.c.reservation_id == rid)
        )
    ).scalar_one()
    document["action"]["publication_status"] = "branch_published"
    changed = await writer.scalar(
        update(actions)
        .where(actions.c.reservation_id == rid, actions.c.state == "reserved")
        .values(state="branch_published", updated_at=now, action_document=document)
        .returning(actions.c.run_id)
    )
    if changed is None:
        raise PublicationConflict()


async def record_refusal(
    writer: AsyncConnection,
    claim: ClaimSystem,
    spec: PublicationSpec,
    node: str,
    digest: str,
    rid: str,
    now: datetime,
    action: JsonObject,
) -> None:
    provider = spec.destination.partition(":")[0]
    await _active(writer, claim, node, now)
    create = postgres_insert if writer.dialect.name == POSTGRESQL else sqlite_insert
    await writer.execute(
        create(actions)
        .values(
            run_id=claim.run_id,
            node_instance_id=node,
            attempt_id=claim.attempt_id,
            reservation_id=rid,
            destination=spec.destination,
            provider=provider,
            mode="live",
            on_existing=spec.on_existing,
            intent_digest=digest,
            state="failed",
            action_document={"action": action},
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing()
    )


async def unconfirmed(
    reader: AsyncConnection, after: str
) -> list[tuple[str, JsonValue, str]]:
    rows = (
        await reader.execute(
            select(
                actions.c.reservation_id,
                actions.c.action_document,
                actions.c.intent_digest,
            )
            .where(
                actions.c.mode == "live",
                actions.c.state.in_(("reserved", "branch_published", "uncertain")),
                actions.c.reservation_id > after,
            )
            .order_by(actions.c.reservation_id)
            .limit(16)
        )
    ).all()

    return [(rid, document, digest) for rid, document, digest in rows]

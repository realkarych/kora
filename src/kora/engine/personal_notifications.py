from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import IdentifierGenerator
from kora.db.tables import personal_inbox_item as inbox
from kora.db.tables import personal_notification_delivery as delivery
from kora.db.tables import personal_publication_action as actions
from kora.engine.publication_store import Reservation, read_reservation
from kora.ir.json import JsonObject
from kora.protocols.publisher import PublisherRefused


async def enqueue(
    writer: AsyncConnection,
    saved: Reservation,
    action: JsonObject,
    ids: IdentifierGenerator,
    now: datetime,
) -> None:
    intent = saved.intent
    if saved.notify_inbox:
        title, summary = saved.title, saved.summary
        if intent.target.kind == "github":
            title = f"GitHub draft #{action['number']}"
            summary = f"Head commit {action['observed_head_sha']}"
        await writer.execute(
            insert(inbox).values(
                id=ids.new(),
                namespace_id=intent.grant.namespace_id,
                run_id=intent.run_id,
                node_instance_id=intent.node_id,
                step=intent.grant.step,
                kind=intent.target.kind,
                title=title,
                summary=summary,
                destination=intent.target.name,
                external_url=action.get("url"),
                external_id=str(action.get("number")),
                publication_status=action.get("publication_status"),
                notification_status=action.get("notification_status"),
                notification_detail=action.get("notification_detail"),
                status="unread",
                created_at=now,
                updated_at=now,
            )
        )
    if action.get("notification_status") == "pending":
        for name in saved.mentions:
            await writer.execute(
                insert(delivery).values(
                    run_id=intent.run_id,
                    node_instance_id=intent.node_id,
                    channel="github_mention",
                    recipient=name,
                    state="pending",
                    attempts=0,
                    external_target_url=action.get("url"),
                    next_attempt_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )


async def record(
    writer: AsyncConnection,
    reservation_id: str,
    document: JsonObject,
    state: str,
    detail: str,
    now: datetime,
) -> None:
    action = document["action"]
    if not isinstance(action, dict):
        raise PublisherRefused()
    action["notification_status"] = state
    action["notification_detail"] = detail
    if state == "delivered":
        document.pop("reservation", None)
    run_id, node = (
        await writer.execute(
            update(actions)
            .where(actions.c.reservation_id == reservation_id)
            .values(action_document=document, updated_at=now)
            .returning(actions.c.run_id, actions.c.node_instance_id)
        )
    ).one()
    await writer.execute(
        update(inbox)
        .where(inbox.c.run_id == run_id, inbox.c.node_instance_id == node)
        .values(notification_status=state, notification_detail=detail, updated_at=now)
    )


@dataclass(frozen=True, slots=True)
class Notification:
    reservation_id: str
    document: JsonObject
    attempts: int
    saved: Reservation


async def claim_notification(
    writer: AsyncConnection, now: datetime
) -> Notification | None:
    c = delivery.c
    row = (
        await writer.execute(
            select(c.run_id, c.node_instance_id, c.attempts)
            .where(c.next_attempt_at <= now, c.state != "delivered")
            .order_by(c.next_attempt_at, c.run_id, c.node_instance_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).one_or_none()
    if row is None:
        return None
    run_id, node, attempts = row
    scope = (
        c.run_id == run_id,
        c.node_instance_id == node,
        c.channel == "github_mention",
    )
    reservation_id, raw = (
        await writer.execute(
            select(actions.c.reservation_id, actions.c.action_document).where(
                actions.c.run_id == run_id, actions.c.node_instance_id == node
            )
        )
    ).one()
    document, saved = read_reservation(raw)
    action = document.get("action")
    if (
        not isinstance(action, dict)
        or action.get("number") is None
        or action.get("intent_digest") != saved.intent.digest()
        or saved.intent.run_id != run_id
        or saved.intent.node_id != node
        or action.get("publication_status") not in ("published", "reconciled")
    ):
        raise PublisherRefused()
    recipients = (
        (
            await writer.execute(
                update(delivery)
                .where(*scope, c.attempts == attempts, c.next_attempt_at <= now)
                .values(
                    state="requested",
                    attempts=attempts + 1,
                    next_attempt_at=now + timedelta(seconds=60),
                    updated_at=now,
                )
                .returning(c.recipient)
            )
        )
        .scalars()
        .all()
    )
    if not recipients or sorted(recipients) != sorted(saved.mentions):
        raise PublisherRefused()

    await record(
        writer,
        reservation_id,
        document,
        "requested",
        "GitHub mention comment requested.",
        now,
    )
    return Notification(reservation_id, document, attempts, saved)


async def settle(
    writer: AsyncConnection,
    notification: Notification,
    delivered: bool,
    link: str | None,
    now: datetime,
) -> None:
    c = delivery.c
    attempts = notification.attempts
    intent = notification.saved.intent
    scope = (
        c.run_id == intent.run_id,
        c.node_instance_id == intent.node_id,
        c.channel == "github_mention",
    )
    state = "delivered" if delivered else "failed"
    detail = (
        "GitHub confirmed the mention comment. Recipient delivery is unknown."
        if delivered
        else "GitHub did not confirm the comment. Publication remains confirmed."
    )
    changed = await writer.scalar(
        update(delivery)
        .where(*scope, c.attempts == attempts + 1, c.state == "requested")
        .values(
            state=state,
            last_error=None if delivered else "comment_unconfirmed",
            external_comment_url=link,
            next_attempt_at=None
            if delivered
            else now + timedelta(seconds=2 ** min(attempts, 10)),
            updated_at=now,
        )
        .returning(c.recipient)
    )
    if changed is not None:
        await record(
            writer,
            notification.reservation_id,
            notification.document,
            state,
            detail,
            now,
        )

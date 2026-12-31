import asyncio
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from kora.db.connection import (
    Database,
    DatabaseSnapshotRejected,
    DatabaseWriterRejected,
)
from kora.db.identifiers import IdentifierGenerator
from kora.engine import personal_notifications as notifications
from kora.engine.publication_store import Reservation
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.action_status import PublicationAction
from kora.plugins.publisher.github_issue import GitHubIssue
from kora.protocols.publisher import (
    Binding,
    PublisherRefused,
)
from kora.protocols.time import Clock
from kora.standalone.personal_diagnostics import OUTBOX_RETRY, log_publication_warning


def issue_publisher(saved: Reservation, bindings: Mapping[str, Binding]) -> GitHubIssue:
    binding = bindings.get(saved.intent.target.name)
    if saved.issue is None or binding is None or not binding.target.personal_direct:
        raise PublisherRefused()
    publisher = binding.prepare(saved.intent, canonical_bytes(saved.issue))
    if not isinstance(publisher, GitHubIssue):
        raise PublisherRefused()
    return publisher


@dataclass(frozen=True, slots=True)
class PersonalOutbox:
    database: Database
    clock: Clock
    ids: IdentifierGenerator
    bindings: Mapping[str, Binding]
    wake: asyncio.Event

    async def deliver_one(self) -> bool:
        async with self.database.transaction() as writer:
            notification = await notifications.claim_notification(
                writer, self.clock.now()
            )
            if notification is None:
                return False
            saved = notification.saved
            action = PublicationAction.model_validate(notification.document["action"])
            if action.number is None:
                raise PublisherRefused()

        link = None
        try:
            publisher = issue_publisher(saved, self.bindings)
            reply = await publisher.post_mention_notification(
                action.number, recipients=saved.mentions
            )
            reply.verify(saved.intent, reply.status)
            delivered = (
                reply.status in ("observed", "created")
                and reply.number == action.number
            )
            if delivered and publisher.comment_links:
                link = publisher.comment_links[0]
        except ValueError:
            delivered = False
        async with self.database.transaction() as writer:
            await notifications.settle(
                writer, notification, delivered, link, self.clock.now()
            )
        return True

    async def run(self, stop: asyncio.Event) -> None:
        backoff = 1
        while not stop.is_set():
            self.wake.clear()
            try:
                delivered = await self.deliver_one()
            except (
                SQLAlchemyError,
                DatabaseWriterRejected,
                DatabaseSnapshotRejected,
                PublisherRefused,
                ValidationError,
                OSError,
            ):
                log_publication_warning(OUTBOX_RETRY)
                delay, signal = backoff, stop
                backoff = min(30, backoff * 2)
            else:
                backoff = 1
                if delivered:
                    continue
                delay, signal = 1, self.wake
            try:
                async with asyncio.timeout(delay):
                    await signal.wait()
            except TimeoutError:
                continue

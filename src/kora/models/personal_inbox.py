import re
from typing import Annotated, Literal, Self

from pydantic import Field, StrictStr, model_validator

from kora.models.errors import WireRecord
from kora.models.run_cost import NodePath
from kora.models.run_events import (
    ULID_PATTERN,
    EventCursor,
    EventLimit,
    NodeIdentity,
    RunIdentity,
)
from kora.protocols.identity import Instant
from kora.protocols.publisher import LogicalName

ItemId = Annotated[StrictStr, Field(pattern=f"^pinb_{ULID_PATTERN}$")]
InboxFilter = Literal["all", "unread", "read"]
NotificationStatus = Literal["none", "pending", "requested", "delivered", "failed"]


class PersonalInboxQuery(WireRecord):
    status: InboxFilter = "all"
    limit: EventLimit = 50
    cursor: EventCursor | None = None


class PersonalInboxItem(WireRecord):
    item_id: ItemId
    run_id: RunIdentity
    node_instance_id: NodeIdentity
    step: NodePath
    kind: Annotated[StrictStr, Field(max_length=32)]
    title: Annotated[StrictStr, Field(max_length=256)]
    summary: Annotated[StrictStr, Field(max_length=1024)]
    destination: LogicalName
    external_url: Annotated[StrictStr, Field(max_length=512)] | None
    external_id: Annotated[StrictStr, Field(pattern=r"^[1-9][0-9]{0,18}$")] | None
    publication_status: Literal["published", "reconciled", "reused"]
    notification_status: NotificationStatus
    notification_detail: Annotated[StrictStr, Field(max_length=256)] | None
    status: Literal["unread", "read"]
    created_at: Instant
    acknowledged_at: Instant | None

    @model_validator(mode="after")
    def check_item(self) -> Self:
        if (self.status == "read") != (self.acknowledged_at is not None):
            raise ValueError("Inconsistent acknowledgement.")
        if self.external_url is not None:
            resource = (
                "issues" if self.destination.startswith("github_issue:") else "pull"
            )
            if not re.fullmatch(
                r"https://github\.com/[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*/"
                + resource
                + "/"
                + str(self.external_id),
                self.external_url,
            ):
                raise ValueError("Invalid publication link.")
        return self


class PersonalInboxPage(WireRecord):
    items: tuple[PersonalInboxItem, ...] = Field(max_length=100)
    next_cursor: EventCursor | None

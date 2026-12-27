from dataclasses import dataclass
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import ConfigDict, Field, StrictStr

from kora.ir.json import JsonObjectField
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity_records import Identifier
from kora.protocols.secret_value import SecretValue

MAX_WEBHOOK_BYTES = 256 * 1024
MAX_POLL_EVENTS = 100
TriggerMode = Literal["webhook", "poll"]
Cursor = Annotated[StrictStr, Field(pattern=r"^[!-~]{1,255}$")]


class TriggerEvent(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")

    delivery_key: Identifier = Field(repr=False)
    sender: Identifier = Field(repr=False)
    params: JsonObjectField = Field(repr=False)
    origin: Literal["production"] = "production"


@dataclass(frozen=True, slots=True, repr=False)
class WebhookRequest:
    body: bytes
    signature: str


@dataclass(frozen=True, slots=True, repr=False)
class PollRequest:
    cursor: str | None
    limit: int
    deadline: float


class PollItem(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")

    cursor: Cursor = Field(repr=False)
    event: TriggerEvent


class PollBatch(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")

    items: tuple[PollItem, ...] = Field(max_length=MAX_POLL_EVENTS)


@runtime_checkable
class TriggerAdapter(Protocol):
    @property
    def mode(self) -> TriggerMode: ...

    async def receive(
        self, request: WebhookRequest | PollRequest, secret: SecretValue
    ) -> TriggerEvent | PollBatch:
        """Authenticate and normalize deliveries without acknowledging them."""
        ...

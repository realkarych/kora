from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictStr

from kora.models.errors import WireRecord
from kora.models.launchable_graphs import GraphName
from kora.models.run_events import ULID_PATTERN

Action = Literal["set", "show", "pause", "resume"]


class WebhookTarget(WireRecord):
    namespace: GraphName
    graph: GraphName
    trigger_name: GraphName


class WebhookCommand(WebhookTarget):
    action: Action


class WebhookView(WireRecord):
    name: GraphName
    binding_id: Annotated[StrictStr, Field(pattern=f"^{ULID_PATTERN}$")]
    paused: StrictBool


class WebhookResponse(WireRecord):
    items: tuple[WebhookView, ...] = Field(max_length=1)

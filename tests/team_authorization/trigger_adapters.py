import hmac
from dataclasses import dataclass, field
from typing import Literal

from kora.ir.json import JsonValue
from kora.ir.vcs_ref_json import decode_strict_json
from kora.protocols.metadata import ProtocolName, ProviderMetadata
from kora.protocols.secret_value import SecretValue
from kora.protocols.trigger import (
    MAX_WEBHOOK_BYTES,
    PollBatch,
    PollItem,
    PollRequest,
    TriggerAdapter,
    TriggerEvent,
    WebhookRequest,
)


def sensor(name: str, adapter: TriggerAdapter) -> ProviderMetadata:
    return ProviderMetadata(
        ProtocolName.SENSOR,
        name,
        lambda: adapter,
        {"type": "object", "properties": {}, "additionalProperties": False},
        "1.0",
    )


@dataclass(frozen=True)
class ProjectHook:
    mode: Literal["webhook"] = "webhook"

    async def receive(
        self, request: WebhookRequest | PollRequest, secret: SecretValue
    ) -> TriggerEvent:
        if not isinstance(request, WebhookRequest):
            raise ValueError("wrong mode")
        expected = hmac.digest(secret.reveal().encode(), request.body, "sha256").hex()
        if not request.signature.isascii() or not hmac.compare_digest(
            expected, request.signature
        ):
            raise ValueError("invalid signature")
        payload = decode_strict_json(request.body, MAX_WEBHOOK_BYTES, 4)
        if not isinstance(payload, dict) or payload.keys() != {
            "project_id",
            "issue_id",
            "severity",
            "origin",
        }:
            raise ValueError("invalid issue")
        return TriggerEvent.model_validate(
            {
                "sender": payload["project_id"],
                "delivery_key": payload["issue_id"],
                "params": {"severity": payload["severity"]},
                "origin": payload["origin"],
            }
        )


@dataclass(frozen=True, slots=True, repr=False)
class ChatUpdate:
    update_id: str
    chat_id: int = 10
    user_id: int = 5
    severity: JsonValue = "normal"
    origin: str = "production"

    def event(self) -> TriggerEvent:
        return TriggerEvent.model_validate(
            {
                "sender": f"chat-{self.chat_id}:user-{self.user_id}",
                "delivery_key": self.update_id,
                "params": {"severity": self.severity},
                "origin": self.origin,
            }
        )


@dataclass
class ChatQueue:
    updates: list[ChatUpdate]
    credential: str = field(repr=False)
    mode: Literal["poll"] = "poll"
    requests: list[PollRequest] = field(default_factory=list[PollRequest])

    async def receive(
        self, request: WebhookRequest | PollRequest, secret: SecretValue
    ) -> PollBatch:
        if not isinstance(request, PollRequest) or not hmac.compare_digest(
            self.credential, secret.reveal()
        ):
            raise ValueError("queue refused")
        self.requests.append(request)
        start = int(request.cursor or "0")
        return PollBatch(
            items=tuple(
                PollItem(cursor=str(index + 1), event=update.event())
                for index, update in enumerate(
                    self.updates[start : start + request.limit], start
                )
            )
        )

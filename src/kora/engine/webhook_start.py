import hashlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import is_identifier
from kora.engine.start_records import StartRecordRejected

WEBHOOK_PREFIX = "webhook: "


@dataclass(frozen=True, slots=True, repr=False)
class WebhookStart:
    binding_id: str
    authorize: Callable[[AsyncConnection, bool], Awaitable[None]]


def webhook_key(binding_id: str, delivery_id: str) -> str:
    if not is_identifier(binding_id) or not delivery_id:
        raise StartRecordRejected()
    digest = hashlib.sha256(delivery_id.encode("utf-8")).hexdigest()
    return f"{WEBHOOK_PREFIX}{binding_id}:{digest}"


def matches_webhook_key(key: str, binding_id: str) -> bool:
    prefix = f"{WEBHOOK_PREFIX}{binding_id}:"
    return (
        is_identifier(binding_id)
        and key.startswith(prefix)
        and re.fullmatch("[a-f0-9]{64}", key[len(prefix) :]) is not None
    )

import asyncio
from dataclasses import dataclass, field

import httpcore

from kora.ir.vcs_ref_json import canonical_bytes, decode_strict_json
from kora.plugins.publisher.live import Endpoint, Unproven, matches, obj
from kora.protocols.publisher import PublicationIntent, PublisherReply, TelegramTarget
from kora.protocols.secret_value import SecretRevealRefused, SecretValue

MAX_RESPONSE = 65536


@dataclass(frozen=True, slots=True, repr=False)
class Telegram:
    intent: PublicationIntent
    target: TelegramTarget
    endpoint: Endpoint
    token: SecretValue
    payload: bytes
    attempted: asyncio.Event = field(default_factory=asyncio.Event, init=False)

    async def publish_once(self) -> PublisherReply:
        digest = self.intent.digest()
        refused = PublisherReply(intent_digest=digest, status="refused")
        if not 1 <= len(self.payload) <= self.target.max_bytes:
            return refused
        try:
            text = self.payload.decode("utf-8")
        except UnicodeError:
            return refused
        if self.attempted.is_set():
            return await self.lookup_readonly()
        self.attempted.set()
        try:
            async with (
                asyncio.timeout(15),
                httpcore.AsyncConnectionPool(
                    ssl_context=self.endpoint.tls, retries=0
                ) as pool,
                self.token.telegram_message(
                    pool,
                    self.endpoint.origin,
                    canonical_bytes({"chat_id": self.target.chat_id, "text": text}),
                ) as response,
            ):
                if response.status != 200:
                    raise Unproven
                body = bytearray()
                async for chunk in response.aiter_stream():
                    if len(body) + len(chunk) > MAX_RESPONSE:
                        raise Unproven
                    body.extend(chunk)
                value = decode_strict_json(body, MAX_RESPONSE, 16)
                if not isinstance(value, dict) or value.get("ok") is not True:
                    raise Unproven
                message = obj(value.get("result"))
                number = message.get("message_id")
                if (
                    type(number) is not int
                    or not 0 < number <= 2147483647
                    or not matches(
                        obj(message.get("chat")).get("id"), int(self.target.chat_id)
                    )
                ):
                    raise Unproven
                return PublisherReply(
                    status="created", intent_digest=digest, number=number
                )
        except SecretRevealRefused:
            return refused
        except (
            Unproven,
            OSError,
            httpcore.NetworkError,
            httpcore.ProtocolError,
            httpcore.TimeoutException,
        ):
            return await self.lookup_readonly()

    async def lookup_readonly(self) -> PublisherReply:
        return PublisherReply(intent_digest=self.intent.digest(), status="unknown")

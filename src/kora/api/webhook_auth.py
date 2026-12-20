import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass

from starlette.requests import Request

from kora.db.completion import complete
from kora.observability import ProcessDiagnostics, SecretAdmissionError
from kora.protocols.secret_value import SecretScope
from kora.protocols.time import Clock

WebhookKey = Callable[[str, bytes, str, SecretScope], bool]


class InvalidDelivery(Exception):
    pass


def single(request: Request, name: bytes) -> str:
    values = [value for key, value in request.headers.raw if key.lower() == name]
    if len(values) != 1:
        raise InvalidDelivery()
    return values[0].decode("latin-1")


@dataclass(frozen=True, repr=False)
class SignedDelivery:
    delivery_id: str
    timestamp: str
    signatures: str

    @classmethod
    def parse(cls, request: Request) -> "SignedDelivery":
        identifier = single(request, b"webhook-id")
        timestamp = single(request, b"webhook-timestamp")
        signatures = single(request, b"webhook-signature")
        if (
            any(
                key.lower() in (b"authorization", b"cookie")
                for key, _ in request.headers.raw
            )
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier)
            or not re.fullmatch(r"[1-9][0-9]{0,10}", timestamp)
            or not 1 <= len(signatures) <= 1024
            or not signatures.isascii()
        ):
            raise InvalidDelivery()
        return cls(identifier, timestamp, signatures)

    def require_fresh(self, clock: Clock) -> None:
        if abs(clock.now().timestamp() - int(self.timestamp)) > 300:
            raise InvalidDelivery()

    def valid(
        self,
        binding_id: str,
        payload: bytes,
        resolve: WebhookKey,
        diagnostics: ProcessDiagnostics,
    ) -> bool:
        scope = SecretScope(diagnostics)
        try:
            prefix = f"{self.delivery_id}.{self.timestamp}.".encode()
            return resolve(binding_id, prefix + payload, self.signatures, scope)
        except (SecretAdmissionError, ValueError):
            return False
        finally:
            scope.release()

    async def verify(
        self,
        clock: Clock,
        binding_id: str,
        payload: bytes,
        resolve: WebhookKey,
        diagnostics: ProcessDiagnostics,
    ) -> None:
        if not await complete(
            asyncio.to_thread(self.valid, binding_id, payload, resolve, diagnostics)
        ):
            raise InvalidDelivery()
        self.require_fresh(clock)

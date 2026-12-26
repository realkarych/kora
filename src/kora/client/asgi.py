import asyncio
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass

import httpx

from kora.models.request_uploads import RequestUploadRequest
from kora.models.worker_claims import WorkerClaim, WorkerClaimRequest

Message = MutableMapping[str, object]
Scope = MutableMapping[str, object]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class AsgiResponseLimit(RuntimeError):
    pass


class AsgiResponseIncomplete(RuntimeError):
    pass


@dataclass(slots=True, repr=False)
class EmbeddedClaimCall:
    target: str
    body: WorkerClaimRequest | RequestUploadRequest
    deadline: float
    child: asyncio.Task[object] | None = None
    entered: bool = False
    admitted: Callable[[], bool] | None = None

    def payload_allowed(self) -> bool:
        return self.admitted is not None and self.admitted()

    def current(self) -> bool:
        return (
            self.child is not None
            and self.child is asyncio.current_task()
            and not self.child.cancelling()
            and asyncio.get_running_loop().time() < self.deadline
        )


class EmbeddedClaimApplication:
    def __init__(
        self,
        owner: asyncio.Task[object],
        live: Callable[[], bool],
        dispatch: Callable[[EmbeddedClaimCall, Scope, Receive, Send], Awaitable[None]],
    ) -> None:
        self._owner = owner
        self._live = live
        self._dispatch = dispatch
        self._active: EmbeddedClaimCall | None = None
        self._grant: tuple[str, str, int] | None = None

    def record(self, claim: WorkerClaim | None) -> None:
        if claim is not None:
            self._grant = (
                (claim.attempt_id, claim.dispatcher_id, claim.lease_epoch)
                if claim.mode == "execute"
                and claim.grant_history.count == 1
                and claim.execution_request is None
                and "seal_request" in claim.permitted_actions
                else None
            )

    def prepare(
        self,
        claim: tuple[str, WorkerClaimRequest | RequestUploadRequest] | None,
        deadline: float,
    ) -> EmbeddedClaimCall | None:
        if (
            claim is None
            or self._active is not None
            or asyncio.current_task() is not self._owner
            or not self._live()
        ):
            return None
        target, body = claim
        if not isinstance(body, WorkerClaimRequest) and self._grant != (
            target,
            body.dispatcher_id,
            body.lease_epoch,
        ):
            return None
        return EmbeddedClaimCall(target, body, deadline)

    def start(self, call: EmbeddedClaimCall, child: asyncio.Task[object]) -> None:
        call.child = child
        self._active = call

    def finish(self) -> None:
        if self._active is not None:
            self._active.admitted = None
            self._active.child = None
            self._active = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        call = self._active
        if call is None or call.entered or not call.current() or not self._live():
            raise AsgiResponseIncomplete("No active Worker exchange")
        call.entered = True
        await self._dispatch(call, scope, receive, send)


class InProcessTransport:
    def __init__(self, application: ASGIApp, max_connections: int) -> None:
        self.application = application
        self.slots: asyncio.Semaphore = asyncio.Semaphore(max_connections)

    async def receive(
        self, request: httpx.Request, limit: int, sending: Callable[[], None]
    ) -> httpx.Response:
        size = 0
        exceeded = False
        completed = False

        async def bounded(scope: Scope, receive: Receive, send: Send) -> None:
            async def bounded_send(message: Message) -> None:
                nonlocal size, exceeded, completed
                if message["type"] == "http.response.body":
                    body: object = message.get("body", b"")
                    if not isinstance(body, bytes):
                        raise TypeError("ASGI response body must be bytes")
                    if len(body) > limit - size:
                        exceeded = True
                        raise AsgiResponseLimit("ASGI response exceeds its byte limit")
                    size += len(body)
                await send(message)
                if message["type"] == "http.response.body" and not message.get(
                    "more_body", False
                ):
                    completed = True

            sending()
            await self.application(scope, receive, bounded_send)
            if not completed:
                raise AsgiResponseIncomplete("ASGI response did not finish")

        async with (
            self.slots,
            httpx.ASGITransport(app=bounded, raise_app_exceptions=False) as transport,
        ):
            response = await transport.handle_async_request(request)
            if exceeded:
                await response.aclose()
                raise AsgiResponseLimit("ASGI response exceeds its byte limit")
            if not completed:
                await response.aclose()
                raise AsgiResponseIncomplete("ASGI response did not finish")
            return response

    async def aclose(self) -> None:
        return

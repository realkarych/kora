import asyncio

from kora.api.exchange import ApiExchange, EmbeddedClaim
from kora.client import KoraClient
from kora.client.asgi import (
    EmbeddedClaimApplication,
    EmbeddedClaimCall,
    Receive,
    Scope,
    Send,
)
from kora.models.worker_claims import WorkerClaimRequest
from kora.observability import ProcessDiagnostics
from kora.protocols.authentication import Principal


class EmbeddedWorkerBinding:
    def __init__(
        self,
        task: asyncio.Task[object],
        principal: Principal,
        incarnation_id: str,
        execution_domain_id: str,
    ) -> None:
        if principal.kind != "service":
            raise ValueError("A Worker service identity is required")
        self._task = task
        self._principal = principal
        self._incarnation_id = incarnation_id
        self._domain = execution_domain_id
        self._stopped = False
        self._client: KoraClient | None = None

    def _live(self) -> bool:
        return (
            not self._stopped and not self._task.done() and not self._task.cancelling()
        )

    def client(
        self,
        application: ApiExchange,
        token: str,
        *,
        request_timeout: float = 15.0,
        diagnostics: ProcessDiagnostics | None = None,
    ) -> KoraClient:
        if not self._live() or self._client is not None:
            raise RuntimeError("The Worker binding is unavailable")

        async def dispatch(
            call: EmbeddedClaimCall, scope: Scope, receive: Receive, send: Send
        ) -> None:
            authorized = False

            def live() -> bool:
                return self._live() and call.current()

            def authorize(
                principal: Principal, worker_id: str, request: WorkerClaimRequest
            ) -> bool:
                nonlocal authorized
                if authorized or not live():
                    return False
                authorized = True
                return (
                    principal == self._principal
                    and principal.owner == worker_id == call.worker_id
                    and request == call.body
                    and request.runtime == principal.runtime
                    and request.incarnation_id == self._incarnation_id
                    and request.execution_domain_id == self._domain
                )

            await application.http_exchange(
                scope, receive, send, EmbeddedClaim(authorize, live)
            )

        self._client = KoraClient(
            "http://127.0.0.1",
            token,
            request_timeout=request_timeout,
            max_connections=1,
            diagnostics=diagnostics,
            asgi_app=EmbeddedClaimApplication(self._task, self._live, dispatch),
        )
        return self._client

    def stop(self) -> None:
        self._stopped = True

    async def aclose(self) -> None:
        self.stop()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

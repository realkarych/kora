import asyncio
import re
from urllib.parse import quote

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled

from kora.api.exchange import ApiExchange, EmbeddedClaim
from kora.client.asgi import (
    EmbeddedClaimApplication,
    EmbeddedClaimCall,
    Receive,
    Scope,
    Send,
)
from kora.client.errors import ClientError, Failure, Outcome
from kora.client.request_uploads import (
    RequestPartSource,
    RequestSourceOwner,
    RequestUploadBody,
)
from kora.client.transport import KoraClient, settle
from kora.ir.json import JsonObject
from kora.models.request_uploads import REQUEST_UPLOAD_META_BYTES, RequestUploadRequest
from kora.models.worker_claims import WorkerClaimRequest
from kora.observability import ProcessDiagnostics
from kora.protocols.authentication import Principal


class EmbeddedWorkerClient(KoraClient):
    async def transfer_request(
        self,
        attempt_id: str,
        request: RequestUploadRequest,
        source: RequestPartSource | None,
        *,
        deadline: float | None = None,
    ) -> JsonObject:
        self._require_available()
        owner = RequestSourceOwner(source) if source is not None else None
        self._upload = owner
        try:
            if (
                self._embedded is None
                or re.fullmatch(r"[!-~]{1,256}", attempt_id) is None
            ):
                raise ClientError(Failure.DESTINATION_POLICY, Outcome.NOT_SENT)
            body = RequestUploadBody(request, owner)
            segment = quote(attempt_id, safe="").replace(".", "%2E")
            return await self._request_json(
                "POST",
                f"/api/v1/attempts/{segment}/artifacts",
                lambda response: response,
                response_limit=REQUEST_UPLOAD_META_BYTES,
                claim=(attempt_id, request),
                deadline=deadline,
                body=body,
                headers=body.headers,
            )
        finally:
            if owner is not None:
                with CancelScope(shield=True):
                    await self._release(owner)
                await checkpoint_if_cancelled()

    async def _release(self, owner: RequestSourceOwner) -> bool:
        try:
            return await settle(owner.close())
        finally:
            if owner.source is None:
                self._upload = None

    async def aclose(self) -> None:
        owner = self._upload
        if owner is not None:
            owner.prepare_shutdown()
        with CancelScope(shield=True):
            try:
                await super().aclose()
            finally:
                if owner is not None and not await self._release(owner):
                    raise OSError("The embedded Worker source did not close.")
        await checkpoint_if_cancelled()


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
        self._client: EmbeddedWorkerClient | None = None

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
    ) -> EmbeddedWorkerClient:
        if not self._live() or self._client is not None:
            raise RuntimeError("The Worker binding is unavailable")

        async def dispatch(
            call: EmbeddedClaimCall, scope: Scope, receive: Receive, send: Send
        ) -> None:
            def live() -> bool:
                return self._live() and call.current()

            def matches(
                principal: Principal,
                target: str,
                request: WorkerClaimRequest | RequestUploadRequest,
            ) -> bool:
                if (
                    principal != self._principal
                    or target != call.target
                    or request != call.body
                ):
                    return False
                if not isinstance(request, WorkerClaimRequest):
                    return True
                return (
                    principal.owner == target
                    and request.runtime == principal.runtime
                    and request.incarnation_id == self._incarnation_id
                    and request.execution_domain_id == self._domain
                )

            proof = EmbeddedClaim(matches, live)
            call.admitted = proof.authenticated
            await application.http_exchange(scope, receive, send, proof)

        self._client = EmbeddedWorkerClient(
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

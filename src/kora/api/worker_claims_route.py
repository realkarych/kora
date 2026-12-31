from dataclasses import replace

from starlette.responses import Response

from kora.api.errors import (
    DependencyRetryContext,
    definitive_error,
    dependency_unavailable,
)
from kora.api.exchange import current_exchange
from kora.api.responses import error_response
from kora.db.run_revisions import RevisionUnavailable, read_revision
from kora.engine.claim_context import ClaimAccessRejected, ClaimQuery
from kora.engine.claim_snapshot import RetryHistoryUnavailable
from kora.engine.worker_claim_poll import ClaimOverloaded, WorkerClaimPoll
from kora.ir.agent_workspace import pinned_workspace
from kora.ir.graph_json import ObjectReader
from kora.models.errors import ApiErrorCode
from kora.models.worker_claims import WorkerClaimRequest
from kora.models.workers import WorkerName
from kora.observability import ProcessDiagnostics
from kora.protocols.worker_claim_wire import ClaimPartition, prepare_claim_part


class WorkerClaimsRoute:
    def __init__(self, poll: WorkerClaimPoll) -> None:
        self.poll = poll

    async def recover_expiry(self, diagnostics: ProcessDiagnostics) -> None:
        await self.poll.recover_expiry(diagnostics)

    async def __call__(
        self, worker_id: WorkerName, body: WorkerClaimRequest
    ) -> Response:
        exchange = current_exchange()
        principal = exchange.principal
        if principal is None:
            raise RuntimeError("worker authentication is required")
        query = ClaimQuery(worker_id=worker_id, **body.model_dump(exclude={"max"}))
        try:
            embedded = exchange.embedded_claim
            admit = exchange.admit_claim
            if embedded is not None:
                if not embedded.authorize(principal, worker_id, body):
                    raise ClaimAccessRejected("forbidden")

                def admit_embedded() -> None:
                    if not embedded.live():
                        raise ClaimAccessRejected("forbidden")
                    if exchange.admit_claim is not None:
                        exchange.admit_claim()

                admit = admit_embedded
            delivery = await self.poll.poll(query, principal, admit=admit)
            if delivery is not None and b'"workspace"' in delivery.immutable.payload:
                immutable = ObjectReader(delivery.immutable.payload.decode()).object()
                config = immutable.get("resolved_config")
                workspace = (
                    pinned_workspace(config) if isinstance(config, dict) else None
                )
                if workspace is not None:
                    async with self.poll.database.read_transaction() as reader:
                        revision = await read_revision(
                            reader,
                            delivery.system.run_id,
                            workspace.repo,
                            workspace.rev,
                        )
                    if revision is not None:
                        immutable["resolved_rev"] = revision
                        delivery = replace(
                            delivery,
                            immutable=prepare_claim_part(
                                ClaimPartition.IMMUTABLE, immutable
                            ),
                        )
        except (RetryHistoryUnavailable, RevisionUnavailable):
            return error_response(
                dependency_unavailable(
                    DependencyRetryContext.EXPLICIT_OPERATION_SAFE_RETRY,
                    request_id=exchange.request_id,
                ),
                method="POST",
            )
        except ClaimOverloaded:
            return error_response(
                dependency_unavailable(
                    DependencyRetryContext.PROVEN_PRE_EFFECT,
                    request_id=exchange.request_id,
                ),
                method="POST",
            )
        except ClaimAccessRejected as error:
            code = {
                "forbidden": ApiErrorCode.FORBIDDEN,
                "conflict": ApiErrorCode.CONFLICT,
                "stale": ApiErrorCode.STALE_GRANT,
            }[error.reason]
            return error_response(
                definitive_error(code, request_id=exchange.request_id), method="POST"
            )
        return Response(
            b'{"claim":null}' if delivery is None else delivery.encode(),
            media_type="application/json",
        )

from typing import Protocol, TypeGuard

from pydantic import Field

from kora.client.transport import IDEMPOTENCY_KEY
from kora.ir.json import JsonObject
from kora.models.graphs import DeployResponse, OpaqueObject
from kora.models.runs import TriggerRequest


class OperationResult(Protocol):
    @property
    def document(self) -> JsonObject: ...


def response_document(result: OperationResult) -> JsonObject:
    return result.document


class TriggerInputs(TriggerRequest):
    params: OpaqueObject = Field(default_factory=OpaqueObject)

    def pinned(self, deployment: DeployResponse) -> TriggerRequest:
        return TriggerRequest.model_validate(
            {**dict(self), "graph_version": deployment.graph_version_id}
        )


def valid_start_key(value: object) -> TypeGuard[str | None]:
    return value is None or (
        isinstance(value, str) and IDEMPOTENCY_KEY.fullmatch(value) is not None
    )

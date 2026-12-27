import asyncio
from dataclasses import dataclass
from functools import partial
from typing import cast
from weakref import WeakValueDictionary

from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

from kora.api.errors import RequestRejection
from kora.api.exchange import current_exchange
from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.graph_deployment_route import BodyRejected, decode_json_body, read_bytes
from kora.api.graph_services import GraphServices
from kora.api.run_trigger_limits import START_READ_SECONDS
from kora.api.run_trigger_route import manual_start_preparation, start_response
from kora.api.webhook_auth import InvalidDelivery, SignedDelivery, WebhookKey
from kora.api.webhook_bindings import Binding, WebhookSpec, read_binding
from kora.db.completion import complete
from kora.db.transactions import writer_transaction
from kora.engine.cron import current_operator
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.start_acceptance import accept_manual_start
from kora.engine.start_records import (
    PreparedManualStartRequest,
    StartRecordRejected,
    prepare_manual_start_request,
)
from kora.engine.webhook_start import WebhookStart, webhook_key
from kora.ir.parameter_issue import ParameterIssue, ParameterRule
from kora.ir.vcs_ref_json import parameter_float
from kora.models.errors import ApiErrorEnvelope
from kora.models.webhooks import WebhookTarget
from kora.observability import ProcessDiagnostics
from kora.protocols.authentication import Principal
from kora.protocols.time import Clock


def start_request(
    spec: WebhookSpec, payload: bytes, version_id: str | None = None
) -> PreparedManualStartRequest:
    params = decode_json_body(payload, parse_float=parameter_float, webhook=True)
    if not isinstance(params, dict):
        raise BodyRejected(
            RequestRejection.PARAMETERS,
            ParameterIssue("params", ParameterRule.TYPE, "object"),
        )
    try:
        return prepare_manual_start_request(
            spec.namespace_id,
            spec.graph_id,
            cast("dict[str, object]", params),
            graph_version_id=version_id,
        )
    except StartRecordRejected:
        raise BodyRejected(RequestRejection.PARAMETERS) from None


@dataclass(frozen=True)
class DeliveryAuthority:
    clock: Clock
    target: WebhookTarget
    binding: Binding
    delivery: SignedDelivery

    async def operator(self, connection: AsyncConnection, lock: bool) -> Principal:
        spec = self.binding.spec
        if spec.view.paused or self.binding != await read_binding(
            connection, self.target, team=spec.team
        ):
            raise GraphAccountRejected()
        operator = await current_operator(
            connection,
            spec.namespace_id,
            spec.owner,
            spec.token_id,
            self.clock.now,
            team=spec.team,
            lock=lock,
        )
        if operator is None:
            raise GraphAccountRejected()
        self.delivery.require_fresh(self.clock)
        return operator

    async def authorize(self, connection: AsyncConnection, lock: bool) -> None:
        await self.operator(connection, lock)
        if lock:
            writer_transaction(connection).before_commit(
                partial(self.delivery.require_fresh, self.clock)
            )


async def receive(
    request: Request,
    target: WebhookTarget,
    services: GraphServices,
    clock: Clock,
    team: bool,
    keys: WebhookKey,
    diagnostics: ProcessDiagnostics,
    pending: WeakValueDictionary[str, asyncio.Lock],
) -> Response | ApiErrorEnvelope:
    delivery = SignedDelivery.parse(request)
    delivery.require_fresh(clock)
    database = services.database
    deadline = asyncio.get_running_loop().time() + START_READ_SECONDS
    async with asyncio.timeout_at(deadline):
        payload = await read_bytes(request, MAX_REQUEST_BYTES)
        async with database.read_snapshot(deadline=deadline) as reader:
            binding = await read_binding(reader, target, team=team)
        if binding is None:
            raise InvalidDelivery()
        spec = binding.spec
        binding_id = spec.view.binding_id
        await delivery.verify(clock, binding_id, payload, keys, diagnostics)
        if team and services.team_execution is None:
            raise GraphAccountRejected()
        authority = DeliveryAuthority(clock, target, binding, delivery)
        async with database.read_snapshot(deadline=deadline) as reader:
            principal = await authority.operator(reader, False)
        if any(
            key.lower() in (b"idempotency-key", b"content-encoding")
            for key, _ in request.headers.raw
        ):
            raise BodyRejected(RequestRejection.SELECTORS)
        key = webhook_key(binding_id, delivery.delivery_id)
        version_id = None
        execution = services.team_execution
        plan = execution.repair if execution is not None else None
        if (
            plan is not None
            and plan.label is not None
            and (
                binding_id == plan.label.binding_id
                or webhook_key(plan.label.binding_id, delivery.delivery_id) == plan.key
            )
        ):
            if not team or not plan.admits(binding_id, spec.owner, key):
                raise GraphAccountRejected()
            version_id = plan.version_id
        start = await complete(
            asyncio.to_thread(start_request, spec, payload, version_id)
        )
    del payload
    gate = pending.setdefault(key, asyncio.Lock())
    async with asyncio.timeout_at(deadline):
        await gate.acquire()
    try:
        result = await accept_manual_start(
            services.start_selection(clock),
            principal,
            start,
            key,
            manual_start_preparation(services, start, key),
            deadline=asyncio.get_running_loop().time() + START_READ_SECONDS,
            identifiers=services.identifiers,
            clock=clock.now,
            webhook=WebhookStart(binding_id, authority.authorize),
        )
    finally:
        gate.release()
    return start_response(result, target.namespace, current_exchange().request_id)

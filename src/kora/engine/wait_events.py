import hmac
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import (
    Field,
    SecretBytes,
    StrictInt,
    StrictStr,
    ValidationError,
    model_validator,
)
from sqlalchemy import Select, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.identifiers import Clock, IdentifierGenerator
from kora.db.tables import (
    approval_request,
    event_evaluation,
    inbound_event,
    node_instance,
    run,
    wait,
)
from kora.db.types import canonical_json, normalise_timestamp
from kora.db.wait_events import (
    DELIVERY,
    ROUTE,
    WAIT_KIND_EXTERNAL_EVENT,
    release_route,
    reserve_key,
)
from kora.engine.expiry import finish_run_expiry, observe_run_expiry
from kora.engine.expiry_context import ExpiryContext, ExpiryState, bounded_json
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.locks import TransitionLocks
from kora.engine.run_promotion_read import PromotionReadLimits
from kora.ir.json import JsonObject, JsonObjectField, parse_json_object
from kora.ir.standard_schema_policy import SchemaDomain, domain_limits
from kora.ir.standard_schema_support import check_standard_schema_source
from kora.ir.standard_schema_validation import validate_standard_schema
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Identifier, Instant, Sha256

Channel = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")]
Key = Annotated[StrictStr, Field(pattern=r"^[a-zA-Z0-9_.:/-]{1,128}$")]
Provider = Literal["telegram", "ci"]
BUFFER_WINDOW = timedelta(seconds=5)
MAX_BYTES = 16_384
DOMAIN = SchemaDomain.OUTPUT
POLICY = {"policy": DOMAIN.value, "parameters": domain_limits(DOMAIN)}


class TelegramReply(BoundaryModel):
    kind: Literal["telegram"]
    chat_id: Annotated[StrictInt, Field(ge=-(2**63), le=2**63 - 1)]
    thread_id: Annotated[StrictInt, Field(ge=0, le=2**63 - 1)]


class CIFinished(BoundaryModel):
    kind: Literal["ci"]
    repo: Key
    pipeline_id: Key


Correlation = Annotated[TelegramReply | CIFinished, Field(discriminator="kind")]


def _key(correlation: Correlation) -> str:
    return sha256(
        canonical_json(parse_json_object(correlation.model_dump())).encode()
    ).hexdigest()


def _token_digest(source: str, sender: str, token: str) -> str:
    return sha256(canonical_json([source, sender, token]).encode()).hexdigest()


def _schema(schema: JsonObject) -> JsonObject:
    return {
        "documents": [{"name": None, "schema": dict(schema)}],
        "constraints": [0],
        "metadata": {},
    }


class WaitEventSpec(BoundaryModel):
    channel: Channel
    correlation_key: Correlation
    sender: Key
    payload_schema: JsonObjectField
    deadline: Instant
    on_expiry: Literal["fail", "skip"]

    @model_validator(mode="after")
    def check_schema(self) -> Self:
        schema = parse_json_object(self.payload_schema, max_bytes=MAX_BYTES)
        if (
            schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or check_standard_schema_source(_schema(schema), DOMAIN, POLICY).reason
            != "none"
        ):
            raise ValueError("invalid external event schema")
        canonical_json(schema)
        return self


class WaitBinding(BoundaryModel):
    namespace_id: Identifier
    channel: Channel
    provider: Provider
    source: Key
    senders: frozenset[Key]
    targets: frozenset[Key]
    max_seconds: Annotated[StrictInt, Field(gt=0, le=31_536_000)]
    secret: SecretBytes = Field(min_length=32, repr=False)

    def allows(self, key: Correlation, sender: str) -> bool:
        target = str(key.chat_id) if isinstance(key, TelegramReply) else key.repo
        return (
            key.kind == self.provider
            and target in self.targets
            and sender in self.senders
        )


class WaitChannels(BoundaryModel):
    discovered: frozenset[Provider]
    bindings: tuple[WaitBinding, ...]

    def find(self, namespace_id: str, channel: str) -> WaitBinding | None:
        matches = [
            b
            for b in self.bindings
            if b.namespace_id == namespace_id and b.channel == channel
        ]
        if len(matches) != 1 or matches[0].provider not in self.discovered:
            return None
        return matches[0]


class WaitEventRejected(ValueError):
    pass


def preflight_wait_event(
    channels: WaitChannels, namespace_id: str, spec: WaitEventSpec, now: datetime
) -> WaitBinding:
    binding = channels.find(namespace_id, spec.channel)
    if (
        binding is None
        or not binding.allows(spec.correlation_key, spec.sender)
        or not timedelta(0)
        < spec.deadline - normalise_timestamp(now)
        <= timedelta(seconds=binding.max_seconds)
    ):
        raise WaitEventRejected("external event wait unavailable")
    return binding


class Subscription(WaitEventSpec):
    source: Key
    token_digest: Sha256


@dataclass(frozen=True, slots=True)
class OpenedWait:
    wait_id: str
    wait_token: str = field(repr=False)


class WaitDelivery(BoundaryModel):
    namespace_id: Identifier
    channel: Channel
    source: Key
    sender: Key
    correlation_key: Correlation
    wait_token: Sha256 = Field(repr=False)
    delivery_key: Key
    payload: JsonObjectField = Field(repr=False)

    def signed_bytes(self) -> bytes:
        return canonical_json(
            parse_json_object(self.model_dump(), max_bytes=MAX_BYTES + 2048)
        ).encode()


async def _run_state(context: ExpiryContext, now: datetime) -> ExpiryState:
    context.locks.require_connection(context.connection)
    context.locks.require(context.run_id)
    recorded = await context.connection.scalar(
        select(run.c.deadline_expired_at.is_not(None)).where(
            run.c.id == context.run_id,
            run.c.finished_at.is_(None),
            run.c.status == "running",
        )
    )
    if recorded is None:
        return ExpiryState.REFUSED
    state = await observe_run_expiry(context, observed_at=now)
    if recorded and state is ExpiryState.EXPIRED:
        await finish_run_expiry(context)
    return state


async def open_wait_event(
    context: ExpiryContext,
    node_id: str,
    spec: WaitEventSpec,
    channels: WaitChannels,
    *,
    buffer_early: bool = False,
) -> OpenedWait:
    connection = context.connection
    now = normalise_timestamp(context.clock())
    namespace = context.scope.namespace_id
    binding = preflight_wait_event(channels, namespace, spec, now)
    node = node_instance.c
    if (
        await _run_state(context, now) is not ExpiryState.ACTIVE
        or await connection.scalar(
            select(node.id).where(
                node.id == node_id,
                node.run_id == context.run_id,
                node.kind == "wait_event",
                node.top_level.is_(True),
                node.status == "ready",
                node.current_attempt_id.is_(None),
                node.attempt_count == 0,
                ~select(wait.c.id).where(wait.c.node_instance_id == node.id).exists(),
                ~select(approval_request.c.id)
                .where(approval_request.c.node_instance_id == node.id)
                .exists(),
            )
        )
        is None
    ):
        raise WaitEventRejected("external event node unavailable")
    opened = OpenedWait(context.identifiers.new(), secrets.token_hex(32))
    subscription = Subscription.model_validate(
        spec.model_dump()
        | {
            "source": binding.source,
            "token_digest": _token_digest(
                binding.source, spec.sender, opened.wait_token
            ),
        }
    )
    if not await reserve_key(
        connection,
        identity=opened.wait_id,
        namespace_id=namespace,
        name=ROUTE + spec.channel,
        key=_key(spec.correlation_key),
        digest=subscription.token_digest,
        now=now,
    ):
        raise WaitEventRejected("external event route unavailable")
    wake = min(now + BUFFER_WINDOW, spec.deadline) if buffer_early else spec.deadline
    await connection.execute(
        insert(wait).values(
            id=opened.wait_id,
            node_instance_id=node_id,
            kind=WAIT_KIND_EXTERNAL_EVENT,
            status="open",
            wake_at=wake,
            subscription=subscription.model_dump(mode="json"),
            reason={"channel": spec.channel, "provider": binding.provider},
            observation={"buffering": buffer_early},
            created_at=now,
            updated_at=now,
        )
    )
    await connection.execute(
        update(node_instance)
        .where(node.id == node_id)
        .values(status="waiting", started_at=now, updated_at=now)
    )
    await context.event(
        "wait.opened",
        {
            "wait_id": opened.wait_id,
            "channel": spec.channel,
            "deadline": spec.deadline.isoformat(),
        },
        now,
        node_id,
    )
    return opened


class Observation(BoundaryModel):
    buffering: bool
    current: JsonObjectField | None = Field(default=None, repr=False)


class PendingWait(BoundaryModel):
    wait_id: Identifier
    node_id: Identifier
    subscription: Subscription
    wake_at: Instant
    observation: Observation


def _open_for_run(run_id: str) -> Select[object, object, object, object, object]:
    node, timer = node_instance.c, wait.c
    return (
        select(
            timer.id.label("wait_id"),
            node.id.label("node_id"),
            bounded_json(timer.subscription, 2 * MAX_BYTES).label("subscription"),
            timer.wake_at,
            bounded_json(timer.observation, 2 * MAX_BYTES).label("observation"),
        )
        .select_from(
            wait.join(node_instance, timer.node_instance_id == node.id).join(
                inbound_event, inbound_event.c.id == timer.id
            )
        )
        .where(
            inbound_event.c.auth_kind == "wait_route",
            node.run_id == run_id,
            node.kind == "wait_event",
            node.status == "waiting",
            node.top_level.is_(True),
            node.current_attempt_id.is_(None),
            node.attempt_count == 0,
            timer.kind == WAIT_KIND_EXTERNAL_EVENT,
            timer.status == "open",
            timer.attempt_id.is_(None),
            ~select(approval_request.c.id)
            .where(approval_request.c.node_instance_id == node.id)
            .exists(),
        )
    )


async def due_wait_event(
    connection: AsyncConnection, run_id: str, now: datetime | None
) -> str | None:
    candidates = _open_for_run(run_id).with_only_columns(wait.c.id)
    if now is not None:
        candidates = candidates.where(wait.c.wake_at <= now)
    return await connection.scalar(
        candidates.order_by(wait.c.wake_at, wait.c.id).limit(1)
    )


async def _pending(context: ExpiryContext, wait_id: str) -> PendingWait | None:
    context.locks.require_connection(context.connection)
    context.locks.require(context.run_id)
    query = _open_for_run(context.run_id).where(
        wait.c.id == wait_id,
        inbound_event.c.namespace_id == context.scope.namespace_id,
    )
    row = (await context.connection.execute(query)).mappings().one_or_none()
    if row is None:
        return None
    try:
        return PendingWait.model_validate(dict(row))
    except ValidationError:
        return None


async def _finish(
    context: ExpiryContext,
    pending: PendingWait,
    now: datetime,
    payload: JsonObject | None,
) -> None:
    spec = pending.subscription
    status = "resolved" if payload is not None else "timed_out"
    node_status = (
        "succeeded"
        if payload is not None
        else ("skipped" if spec.on_expiry == "skip" else "failed")
    )
    await release_route(context.connection, context.scope.namespace_id, pending.wait_id)
    await context.connection.execute(
        update(wait)
        .where(wait.c.id == pending.wait_id, wait.c.kind == WAIT_KIND_EXTERNAL_EVENT)
        .values(
            status="resolved" if payload is not None else "expired",
            observation={"event": payload}
            if payload is not None
            else {"branch": "timeout"},
            wake_at=spec.deadline,
            updated_at=now,
        )
    )
    await context.connection.execute(
        update(node_instance)
        .where(node_instance.c.id == pending.node_id)
        .values(status=node_status, updated_at=now)
    )
    await context.event(
        f"wait.{status}",
        {"wait_id": pending.wait_id, "channel": spec.channel, "outcome": node_status},
        now,
        pending.node_id,
    )
    await context.mark(now)


async def activate_wait_event(context: ExpiryContext, wait_id: str) -> bool:
    pending = await _pending(context, wait_id)
    if pending is None:
        return False
    now = normalise_timestamp(context.clock())
    state = await _run_state(context, now)
    if state is not ExpiryState.ACTIVE:
        return state is ExpiryState.EXPIRED
    if pending.observation.current is not None or now >= pending.subscription.deadline:
        await _finish(context, pending, now, pending.observation.current)
    elif pending.observation.buffering:
        await context.connection.execute(
            update(wait)
            .where(wait.c.id == wait_id)
            .values(
                wake_at=pending.subscription.deadline,
                observation={"buffering": False},
                updated_at=now,
            )
        )
    else:
        return False
    return True


@dataclass(frozen=True, slots=True)
class WaitCorrelator:
    channels: WaitChannels
    clock: Clock
    identifiers: IdentifierGenerator
    limits: PromotionReadLimits
    attempt_bytes: int

    async def deliver(
        self, connection: AsyncConnection, delivery: WaitDelivery, signature: bytes
    ) -> bool:
        binding = self.channels.find(delivery.namespace_id, delivery.channel)
        if (
            binding is None
            or binding.source != delivery.source
            or not binding.allows(delivery.correlation_key, delivery.sender)
        ):
            return False
        try:
            payload = parse_json_object(delivery.payload, max_bytes=MAX_BYTES)
            encoded = delivery.signed_bytes()
        except ValueError:
            return False
        if not hmac.compare_digest(
            hmac.digest(binding.secret.get_secret_value(), encoded, "sha256"), signature
        ):
            return False
        digest = sha256(encoded).hexdigest()
        token_digest = _token_digest(
            delivery.source, delivery.sender, delivery.wait_token
        )
        route = inbound_event.c
        owner = (
            await connection.execute(
                select(
                    route.id,
                    run.c.id.label("run_id"),
                    run.c.graph_id,
                    run.c.graph_version_id,
                )
                .select_from(
                    inbound_event.join(wait, route.id == wait.c.id)
                    .join(node_instance, wait.c.node_instance_id == node_instance.c.id)
                    .join(run, run.c.id == node_instance.c.run_id)
                )
                .where(
                    route.namespace_id == delivery.namespace_id,
                    route.name == ROUTE + delivery.channel,
                    route.idempotency_key == _key(delivery.correlation_key),
                    route.auth_kind == "wait_route",
                    route.nonce == token_digest,
                    run.c.namespace_id == delivery.namespace_id,
                    wait.c.kind == WAIT_KIND_EXTERNAL_EVENT,
                )
            )
        ).one_or_none()
        context = None
        if owner is not None:
            locks = TransitionLocks(connection)
            await locks.acquire_run(owner.run_id)
            context = ExpiryContext(
                connection,
                locks,
                GraphResourceScope(
                    delivery.namespace_id, owner.graph_id, owner.graph_version_id
                ),
                owner.run_id,
                self.clock,
                self.identifiers,
                self.limits,
                self.attempt_bytes,
            )
        previous = await connection.scalar(
            select(route.nonce)
            .join(event_evaluation, event_evaluation.c.event_id == route.id)
            .join(wait, wait.c.id == event_evaluation.c.wait_id)
            .where(
                wait.c.kind == WAIT_KIND_EXTERNAL_EVENT,
                wait.c.status.in_(("open", "resolved")),
                route.namespace_id == delivery.namespace_id,
                route.name == DELIVERY + delivery.channel,
                route.idempotency_key == delivery.delivery_key,
                route.auth_kind == "hmac",
            )
        )
        if previous is not None:
            return previous == digest
        if owner is None or context is None:
            return False
        pending = await _pending(context, owner.id)
        if pending is None or pending.observation.current is not None:
            return False
        spec = pending.subscription
        if (
            spec.source != delivery.source
            or spec.sender != delivery.sender
            or spec.token_digest != token_digest
            or spec.channel != delivery.channel
            or spec.correlation_key != delivery.correlation_key
        ):
            return False
        now = normalise_timestamp(self.clock())
        if await _run_state(context, now) is not ExpiryState.ACTIVE:
            return False
        if now >= spec.deadline:
            await _finish(context, pending, now, None)
            return False
        if (
            validate_standard_schema(
                payload, _schema(spec.payload_schema), DOMAIN, POLICY
            ).outcome
            != "valid"
        ):
            return False
        receipt = self.identifiers.new()
        if not await reserve_key(
            connection,
            identity=receipt,
            namespace_id=delivery.namespace_id,
            name=DELIVERY + delivery.channel,
            key=delivery.delivery_key,
            digest=digest,
            now=now,
        ):
            return False
        await connection.execute(
            insert(event_evaluation).values(
                event_id=receipt,
                wait_id=pending.wait_id,
                evaluated_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        if pending.observation.buffering and now < pending.wake_at:
            await connection.execute(
                update(wait)
                .where(wait.c.id == pending.wait_id)
                .values(
                    observation={"buffering": True, "current": payload}, updated_at=now
                )
            )
        else:
            await _finish(context, pending, now, payload)
        return True

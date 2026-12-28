from datetime import datetime, timedelta

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.tables import attempt, event, node_instance, wait
from kora.db.types import normalise_timestamp
from kora.engine.expiry_context import ExpiryContext, bounded_json
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.personal_extensions import Signal, valid_extension_output
from kora.ir.structured_output import same_descriptor
from kora.protocols.authentication import Principal

MAX_SIGNAL = 16384
STORED_SIGNAL_BYTES = 6 * MAX_SIGNAL + 256


async def wait_for_signal(
    context: ExpiryContext,
    node_id: str,
    path: str,
    signal: Signal,
    wait_id: str | None,
    now: datetime,
) -> bool:
    timer = wait.c
    if wait_id is None:
        identity = context.identifiers.new()
        deadline = now + timedelta(seconds=signal.timeout_seconds)
        await context.connection.execute(
            insert(wait).values(
                id=identity,
                node_instance_id=node_id,
                kind="admission",
                status="open",
                wake_at=deadline,
                subscription=signal.model_dump(mode="json"),
                reason={"kind": "operator_event"},
                created_at=now,
                updated_at=now,
            )
        )
        await context.connection.execute(
            update(node_instance)
            .where(node_instance.c.id == node_id)
            .values(status="waiting", updated_at=now)
        )
        await context.event(
            "node.waiting",
            {"node_path": path, "reason": "operator_event"},
            now,
            node_id,
        )
        await context.event(
            "wait.opened",
            {
                "wait_id": identity,
                "channel": signal.event,
                "deadline": deadline.isoformat(),
            },
            now,
            node_id,
        )
        await context.mark(now)
        return True
    saved = (
        await context.connection.execute(
            select(
                bounded_json(timer.subscription, 131072),
                timer.wake_at,
                timer.observation.is_not(None),
            ).where(
                timer.id == wait_id,
                timer.node_instance_id == node_id,
                timer.status == "open",
                timer.kind == "admission",
            )
        )
    ).one()
    if Signal.model_validate(saved[0]) != signal:
        raise ValueError("signal subscription changed")
    if saved[2]:
        return False
    if now < saved.wake_at:
        return True
    await context.connection.execute(
        update(wait)
        .where(timer.id == wait_id)
        .values(observation={"timeout": True}, updated_at=now)
    )
    await context.event(
        "wait.timed_out",
        {"wait_id": wait_id, "channel": signal.event, "outcome": "failed"},
        now,
        node_id,
    )
    return False


async def deliver_signal(
    context: ExpiryContext,
    principal: Principal,
    path: str,
    name: str,
    payload: JsonObject,
) -> tuple[str, datetime | None] | None:
    timer, node = wait.c, node_instance.c
    saved = (
        await context.connection.execute(
            select(
                timer.id,
                node.id.label("node_id"),
                timer.wake_at,
                bounded_json(timer.subscription, 131072),
                bounded_json(timer.observation, STORED_SIGNAL_BYTES),
                timer.observation.is_(None),
            )
            .join(node_instance, timer.node_instance_id == node.id)
            .where(
                node.run_id == context.run_id,
                node.node_path == path,
                node.top_level.is_(True),
                node.kind == "command",
                node.status == "waiting",
                node.attempt_count == 0,
                node.current_attempt_id.is_(None),
                timer.status == "open",
                timer.kind == "admission",
                timer.attempt_id.is_(None),
                timer.subscription.is_not(None),
            )
        )
    ).one_or_none()
    if saved is None:
        return None
    spec = Signal.model_validate(saved[3])
    now = normalise_timestamp(context.clock())
    if spec.event != name or not valid_extension_output(spec, payload):
        return None
    if not saved[5]:
        return (
            (saved.id, None)
            if same_descriptor(
                parse_json_object(saved[4], max_depth=17, max_bytes=MAX_SIGNAL + 256),
                {"event": payload},
            )
            else None
        )
    if now >= saved.wake_at:
        return None
    await context.connection.execute(
        update(wait)
        .where(timer.id == saved.id)
        .values(observation={"event": payload}, wake_at=now, updated_at=now)
    )
    await context.connection.execute(
        insert(event).values(
            id=context.identifiers.new(),
            namespace_id=context.scope.namespace_id,
            run_id=context.run_id,
            node_instance_id=saved.node_id,
            kind="wait.resolved",
            actor={
                "kind": "user",
                "owner": principal.owner,
                "token_id": principal.token_id,
            },
            payload={"wait_id": saved.id, "channel": name, "outcome": "succeeded"},
            at=now,
            created_at=now,
            updated_at=now,
        )
    )
    await context.mark(now)
    return saved.id, saved.wake_at


async def signal_output(
    connection: AsyncConnection, attempt_id: str, spec: Signal
) -> JsonObject | None:
    timer, node = wait.c, node_instance.c
    saved = (
        await connection.execute(
            select(
                bounded_json(timer.subscription, 131072),
                bounded_json(timer.observation, STORED_SIGNAL_BYTES),
            )
            .join(node_instance, timer.node_instance_id == node.id)
            .join(attempt, attempt.c.node_instance_id == node.id)
            .where(
                attempt.c.id == attempt_id,
                node.current_attempt_id == attempt_id,
                timer.kind == "admission",
                timer.status == "satisfied",
                timer.subscription.is_not(None),
            )
        )
    ).one_or_none()
    if saved is None or Signal.model_validate(saved[0]) != spec:
        raise ValueError("signal subscription changed")
    if saved[1] == {"timeout": True}:
        return None
    return parse_json_object(
        parse_json_object(saved[1], max_depth=17)["event"], max_bytes=MAX_SIGNAL
    )

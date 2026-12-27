import asyncio
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

import pytest
from pydantic import SecretBytes, ValidationError
from sqlalchemy import select, update

from kora.db.connection import Database
from kora.db.tables import (
    attempt,
    event_evaluation,
    inbound_event,
    node_instance,
    run,
    wait,
)
from kora.db.wait_events import ROUTE, WAIT_KIND_EXTERNAL_EVENT
from kora.engine.expiry import finish_cancelled_run, record_run_expiry
from kora.engine.expiry_reads import read_expiry_run
from kora.engine.staging_maintenance import StagingMaintenance
from kora.engine.wait_events import (
    CIFinished,
    OpenedWait,
    TelegramReply,
    WaitBinding,
    WaitChannels,
    WaitCorrelator,
    WaitDelivery,
    WaitEventRejected,
    WaitEventSpec,
    activate_wait_event,
    open_wait_event,
    preflight_wait_event,
)
from kora.ir.json import JsonObjectField
from tests.db.seed import START
from tests.engine.expiry_support import expiry_context
from tests.engine.promotion_support import READ_LIMITS, PromotionCase, promotion_case


@dataclass(frozen=True)
class Case:
    run: PromotionCase
    node_id: str
    channels: WaitChannels
    spec: WaitEventSpec
    opened: OpenedWait
    delivery: WaitDelivery

    def status(self, nodes: list[dict[str, object]]) -> object:
        return next(row["status"] for row in nodes if row["id"] == self.node_id)

    async def send(
        self,
        database: Database,
        delivery: WaitDelivery | None = None,
        *,
        invalid: bool = False,
    ) -> bool:
        incoming = self.delivery if delivery is None else delivery
        key = self.channels.bindings[0].secret.get_secret_value()
        signature = hmac.digest(key, incoming.signed_bytes(), "sha256")
        correlator = WaitCorrelator(
            self.channels,
            self.run.clock.now,
            self.run.identifiers,
            READ_LIMITS,
            1_000_000,
        )
        async with database.transaction() as writer:
            return await correlator.deliver(
                writer, incoming, b"" if invalid else signature
            )

    async def tick(self, database: Database) -> bool:
        scheduler = StagingMaintenance(
            database,
            READ_LIMITS,
            1_000_000,
            self.run.clock.now,
            self.run.identifiers,
            "local",
        )
        return await scheduler.expire_running(
            self.run.run_id,
            deadline=asyncio.get_running_loop().time() + 10,
            stopped=lambda: False,
        )


def binding(namespace: str, *, ci: bool = False) -> WaitBinding:
    return WaitBinding(
        namespace_id=namespace,
        channel="build" if ci else "questions",
        provider="ci" if ci else "telegram",
        source="runner" if ci else "bot",
        targets=frozenset({"org/repo" if ci else "-42"}),
        senders=frozenset({"owner", "other"}),
        max_seconds=300,
        secret=SecretBytes(secrets.token_bytes(32)),
    )


def specification(
    channel: WaitBinding, on_expiry: Literal["fail", "skip"] = "fail"
) -> WaitEventSpec:
    ci = channel.provider == "ci"
    prop = "status" if ci else "answer"
    return WaitEventSpec(
        channel=channel.channel,
        correlation_key=CIFinished(kind="ci", repo="org/repo", pipeline_id="80")
        if ci
        else TelegramReply(kind="telegram", chat_id=-42, thread_id=8),
        sender="owner",
        payload_schema=JsonObjectField(
            {
                "type": "object",
                "additionalProperties": False,
                "required": [prop],
                "properties": {
                    prop: {"enum": ["success", "failure"]} if ci else {"type": "string"}
                },
            }
        ),
        deadline=START + timedelta(seconds=60),
        on_expiry=on_expiry,
    )


async def waiting(
    database: Database,
    *,
    ci: bool = False,
    buffer: bool = False,
    on_expiry: Literal["fail", "skip"] = "fail",
    timeout: str = "1h",
) -> Case:
    case = await promotion_case(database, timeout=timeout)
    await case.promote(database)
    channel = binding(case.scope.namespace_id, ci=ci)
    channels = WaitChannels(
        discovered=frozenset({channel.provider}), bindings=(channel,)
    )
    spec = specification(channel, on_expiry)
    async with database.transaction() as writer:
        context = await expiry_context(writer, case, False)
        node_id = (
            await writer.execute(
                update(node_instance)
                .where(
                    node_instance.c.run_id == case.run_id,
                    node_instance.c.node_path == "agent",
                )
                .values(kind="wait_event", status="ready")
                .returning(node_instance.c.id)
            )
        ).scalar_one()
        await writer.execute(
            update(run).where(run.c.id == case.run_id).values(needs_scheduling=False)
        )
        opened = await open_wait_event(
            context, node_id, spec, channels, buffer_early=buffer
        )
    delivery = WaitDelivery(
        namespace_id=channel.namespace_id,
        channel=channel.channel,
        source=channel.source,
        sender=spec.sender,
        correlation_key=spec.correlation_key,
        wait_token=opened.wait_token,
        delivery_key="delivery-1",
        payload=JsonObjectField({"status": "success"} if ci else {"answer": "orders"}),
    )
    return Case(case, node_id, channels, spec, opened, delivery)


@pytest.mark.asyncio
@pytest.mark.parametrize("ci", [False, True])
async def test_restart_and_concurrent_replay_continue_once(
    database: Database, ci: bool
) -> None:
    case = await waiting(database, ci=ci)
    before, nodes, _ = await case.run.snapshot(database)
    await database.close()
    reopened = Database(database.settings)

    try:
        results = await asyncio.gather(case.send(reopened), case.send(reopened))
        replay = await case.send(reopened)
        after, final, events = await case.run.snapshot(reopened)
        async with reopened.read_transaction() as reader:
            row = (await reader.execute(select(wait))).one()
            receipts = (await reader.execute(select(event_evaluation))).all()
            work = await reader.scalar(select(attempt.c.id))
    finally:
        await reopened.close()

    assert results == [True, True]
    assert replay
    assert before["id"] == after["id"] == case.run.run_id
    assert before["needs_scheduling"] is False
    assert after["needs_scheduling"] is True
    assert case.status(nodes) == "waiting"
    assert case.status(final) == "succeeded"
    assert work is None
    assert row.id == case.opened.wait_id
    assert row.kind == WAIT_KIND_EXTERNAL_EVENT
    assert row.status == "resolved"
    assert row.observation == {"event": case.delivery.payload}
    assert len(receipts) == 1
    assert receipts[0].wait_id == row.id
    assert [e["kind"] for e in events if str(e["kind"]).startswith("wait.")] == [
        "wait.opened",
        "wait.resolved",
    ]
    assert case.opened.wait_token not in repr(events) + repr(row)
    assert repr(case.delivery.payload) not in repr(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("activate", [False, True])
async def test_fast_ci_is_buffered_until_activation_or_recovery(
    database: Database, activate: bool
) -> None:
    case = await waiting(database, ci=True, buffer=True)
    second = case.delivery.model_copy(update={"delivery_key": "second"})

    accepted = await case.send(database)
    replay = await case.send(database)
    conflict = await case.send(database, second)
    before, nodes, _ = await case.run.snapshot(database)
    if activate:
        async with database.transaction() as writer:
            changed = await activate_wait_event(
                await expiry_context(writer, case.run, False), case.opened.wait_id
            )
    else:
        case.run.clock.advance(5)
        changed = await case.tick(database)
    after, final, events = await case.run.snapshot(database)

    assert accepted
    assert replay
    assert not conflict
    assert case.status(nodes) == "waiting"
    assert before["needs_scheduling"] is False
    assert changed
    assert case.status(final) == "succeeded"
    assert after["needs_scheduling"] is True
    assert [e["kind"] for e in events].count("wait.resolved") == 1


@pytest.mark.asyncio
async def test_untrusted_and_invalid_inputs_reveal_nothing_and_take_no_slot(
    database: Database,
) -> None:
    case = await waiting(database, buffer=True)
    changes: tuple[dict[str, object], ...] = (
        {"namespace_id": case.run.scope.graph_id},
        {"channel": "other"},
        {"source": "other"},
        {"sender": "stranger"},
        {"sender": "other"},
        {"correlation_key": TelegramReply(kind="telegram", chat_id=-42, thread_id=7)},
        {"correlation_key": TelegramReply(kind="telegram", chat_id=42, thread_id=8)},
        {"wait_token": "a" * 64},
        {"payload": JsonObjectField({"answer": 7})},
        {"payload": JsonObjectField({"answer": "text", "approved": True})},
        {"payload": JsonObjectField({"answer": "x" * 16384})},
    )
    before = await case.run.snapshot(database)

    invalid = await case.send(database, invalid=True)
    refusals = [
        await case.send(database, case.delivery.model_copy(update=change))
        for change in changes
    ]
    after = await case.run.snapshot(database)
    accepted = await case.send(database)

    assert not invalid
    assert refusals == [False] * len(changes)
    assert before == after
    assert accepted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("on_expiry", "expected"), [("fail", "failed"), ("skip", "skipped")]
)
async def test_scheduler_recovers_deadline_and_refuses_late_signal(
    database: Database, on_expiry: Literal["fail", "skip"], expected: str
) -> None:
    case = await waiting(database, on_expiry=on_expiry)
    await database.close()
    reopened = Database(database.settings)
    case.run.clock.advance(60)

    try:
        changed = await case.tick(reopened)
        late = await case.send(reopened)
        again = await case.tick(reopened)
        saved, nodes, events = await case.run.snapshot(reopened)
        async with reopened.read_transaction() as reader:
            timer = (await reader.execute(select(wait))).one()
    finally:
        await reopened.close()

    assert changed
    assert not late
    assert not again
    assert saved["needs_scheduling"] is True
    assert case.status(nodes) == expected
    assert timer.status == "expired"
    assert timer.observation == {"branch": "timeout"}
    assert [e["kind"] for e in events].count("wait.timed_out") == 1


@pytest.mark.asyncio
async def test_delivery_at_deadline_takes_timeout_without_a_scheduler_turn(
    database: Database,
) -> None:
    case = await waiting(database)
    case.run.clock.advance(60)

    accepted = await case.send(database)
    _, nodes, events = await case.run.snapshot(database)

    assert not accepted
    assert case.status(nodes) == "failed"
    assert [e["kind"] for e in events].count("wait.timed_out") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("buffered", [True, False])
async def test_cancel_drops_route_and_buffer_in_run_transaction(
    database: Database, buffered: bool
) -> None:
    case = await waiting(database, buffer=buffered)
    if buffered:
        assert await case.send(database)

    async with database.transaction() as writer:
        context = await expiry_context(writer, case.run)
        saved = await read_expiry_run(context)
        assert saved is not None
        await finish_cancelled_run(context, saved, timeout=False)
    async with database.read_transaction() as reader:
        timer = (await reader.execute(select(wait))).one()
        route = await reader.scalar(
            select(inbound_event.c.id).where(inbound_event.c.name.startswith(ROUTE))
        )
    late = await case.send(
        database, case.delivery.model_copy(update={"delivery_key": "later"})
    )
    replay = await case.send(database)
    parent, nodes, events = await case.run.snapshot(database)

    assert not late
    assert not replay
    assert route is None
    assert timer.status == "cancelled"
    assert timer.observation["current"] is None
    assert parent["status"] == "cancelled"
    assert case.status(nodes) == "cancelled"
    assert [e["kind"] for e in events].count("wait.cancelled") == 1
    assert "wait.resolved" not in [e["kind"] for e in events]


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [False, True])
async def test_tick_cancels_wait_once_at_run_deadline(
    database: Database, recorded: bool
) -> None:
    case = await waiting(database, timeout="30s")
    case.run.clock.advance(30)
    expired_at = case.run.clock.now()
    if recorded:
        async with database.transaction() as writer:
            context = await expiry_context(writer, case.run, False)
            await record_run_expiry(context, expired_at)
        case.run.clock.advance(1)

    changed = await case.tick(database)
    async with database.read_transaction() as reader:
        timer = (await reader.execute(select(wait))).one()
        route = await reader.scalar(
            select(inbound_event.c.id).where(inbound_event.c.name.startswith(ROUTE))
        )
    again = await case.tick(database)
    late = await case.send(database)
    parent, _, events = await case.run.snapshot(database)

    assert timer.status == "cancelled"
    assert route is None
    assert changed
    assert not again
    assert not late
    assert parent["deadline_expired_at"] == expired_at
    assert [e["kind"] for e in events].count("wait.cancelled") == 1
    assert "wait.timed_out" not in [e["kind"] for e in events]
    assert "wait.resolved" not in [e["kind"] for e in events]


@pytest.mark.asyncio
async def test_run_deadline_wins_over_delivery(database: Database) -> None:
    case = await waiting(database, timeout="30s")
    case.run.clock.advance(30)

    accepted = await case.send(database)
    parent, _, events = await case.run.snapshot(database)

    assert not accepted
    assert parent["deadline_expired_at"] == case.run.clock.now()
    assert "wait.cancelled" in [e["kind"] for e in events]
    assert "wait.resolved" not in [e["kind"] for e in events]


@pytest.mark.asyncio
async def test_rollback_releases_delivery_and_duplicate_cannot_change_payload(
    database: Database,
) -> None:
    case = await waiting(database)
    correlator = WaitCorrelator(
        case.channels, case.run.clock.now, case.run.identifiers, READ_LIMITS, 1_000_000
    )
    signature = hmac.digest(
        case.channels.bindings[0].secret.get_secret_value(),
        case.delivery.signed_bytes(),
        "sha256",
    )
    changed = case.delivery.model_copy(
        update={"payload": JsonObjectField({"answer": "different"})}
    )

    async def interrupted() -> None:
        async with database.transaction() as writer:
            assert await correlator.deliver(writer, case.delivery, signature)
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await interrupted()
    accepted = await case.send(database)
    conflict = await case.send(database, changed)
    _, _, events = await case.run.snapshot(database)

    assert accepted
    assert not conflict
    assert [e["kind"] for e in events].count("wait.resolved") == 1


def test_preflight_requires_discovery_binding_allowlists_and_bounded_deadline() -> None:
    channel = binding("ns")
    channels = WaitChannels(discovered=frozenset({"telegram"}), bindings=(channel,))
    spec = specification(channel)
    unavailable = (
        WaitChannels(discovered=frozenset(), bindings=(channel,)),
        WaitChannels(discovered=channels.discovered, bindings=()),
        WaitChannels(discovered=channels.discovered, bindings=(channel, channel)),
        WaitChannels(
            discovered=channels.discovered,
            bindings=(channel.model_copy(update={"senders": frozenset()}),),
        ),
        WaitChannels(
            discovered=channels.discovered,
            bindings=(channel.model_copy(update={"targets": frozenset()}),),
        ),
    )

    result = preflight_wait_event(channels, "ns", spec, START)

    assert result == channel
    for config in unavailable:
        with pytest.raises(WaitEventRejected):
            preflight_wait_event(config, "ns", spec, START)
    for instant in (spec.deadline, START - timedelta(seconds=241)):
        with pytest.raises(WaitEventRejected):
            preflight_wait_event(channels, "ns", spec, instant)
    for value in (None, "infinity", START.replace(tzinfo=None)):
        with pytest.raises(ValidationError):
            WaitEventSpec.model_validate(spec.model_dump() | {"deadline": value})
    with pytest.raises(ValidationError):
        WaitEventSpec.model_validate(
            spec.model_dump() | {"payload_schema": {"type": "object"}}
        )


@pytest.mark.asyncio
async def test_route_reuse_needs_a_fresh_token_and_delivery_key(
    database: Database,
) -> None:
    case = await waiting(database)
    async with database.transaction() as writer:
        second = (
            await writer.execute(
                update(node_instance)
                .where(
                    node_instance.c.run_id == case.run.run_id,
                    node_instance.c.id != case.node_id,
                )
                .values(kind="wait_event", status="ready")
                .returning(node_instance.c.id)
            )
        ).first()
        assert second is not None
        context = await expiry_context(writer, case.run, False)
        with pytest.raises(WaitEventRejected):
            await open_wait_event(context, second.id, case.spec, case.channels)

    first = await case.send(database)
    async with database.transaction() as writer:
        context = await expiry_context(writer, case.run, False)
        opened = await open_wait_event(context, second.id, case.spec, case.channels)
    stale = await case.send(
        database, case.delivery.model_copy(update={"delivery_key": "new"})
    )
    reused = case.delivery.model_copy(update={"wait_token": opened.wait_token})
    collision = await case.send(database, reused)
    fresh = await case.send(database, reused.model_copy(update={"delivery_key": "new"}))
    _, _, events = await case.run.snapshot(database)

    assert first
    assert opened.wait_id != case.opened.wait_id
    assert not stale
    assert not collision
    assert fresh
    assert [e["kind"] for e in events].count("wait.resolved") == 2


@pytest.mark.asyncio
async def test_empty_buffer_expires_without_losing_the_wait(database: Database) -> None:
    case = await waiting(database, buffer=True)
    case.run.clock.advance(5)

    activated = await case.tick(database)
    again = await case.tick(database)
    async with database.read_transaction() as reader:
        deadline = await reader.scalar(select(wait.c.wake_at))
    accepted = await case.send(database)

    assert activated
    assert not again
    assert deadline == case.spec.deadline
    assert accepted

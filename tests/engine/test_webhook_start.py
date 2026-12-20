import asyncio
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.run_trigger_limits import START_PREPARATION
from kora.cel_eval.thread import Evaluator
from kora.db.connection import Database
from kora.db.graph_defaults import save_graph_default
from kora.db.identifiers import IdentifierGenerator, encode
from kora.db.reads import events_of_run, node_instances_of_run, run_by_id
from kora.db.tables import (
    graph_version,
    idempotency_record,
    inbound_event,
    run,
    run_inputs,
)
from kora.db.transactions import writer_transaction
from kora.engine.expiry_reads import read_expiry_run_source
from kora.engine.graph_accounts import GraphAccountRejected
from kora.engine.graph_resource_references import GraphResourceScope
from kora.engine.promotion_admission import record_bound
from kora.engine.run_promotion import PromotionOutcome
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    ManualStartSelection,
    StartAcceptance,
    StartCandidate,
    accept_manual_start,
    acquire_manual_start,
    select_manual_start,
)
from kora.engine.start_facts import StartFactsResult, read_manual_start_facts
from kora.engine.start_records import (
    SkippedStart,
    StartRecordRejected,
    decode_start_receipt,
)
from kora.engine.webhook_start import WebhookStart, webhook_key
from kora.ir.json import JsonObject
from tests.api.deployment_cases import AT, SELECTION, evaluator
from tests.db.seed import FakeClock
from tests.engine.start_cases import (
    DeployedGraph,
    deploy,
    publish_version,
    request_for,
    start,
    start_read_deadline,
    start_rows,
)
from tests.engine.test_pending_promotion import pending_promotion
from tests.engine.test_start_acceptance import accepted, limit_backlog, with_graph

__all__ = ["evaluator"]

BINDING = encode(902)
DELIVERY = "private-delivery-id"


@dataclass
class Delivery:
    database: Database
    case: DeployedGraph
    at: datetime = AT
    checks: list[bool] = field(default_factory=list[bool])
    prepared: list[str] = field(default_factory=list[str])
    deny: str | None = None

    async def authorize(self, connection: AsyncConnection, lock: bool) -> None:
        self.checks.append(lock)
        if self.deny == ("write" if lock else "read"):
            raise GraphAccountRejected()
        if lock and self.deny == "commit":

            def revoke() -> None:
                raise GraphAccountRejected()

            writer_transaction(connection).before_commit(revoke)

    async def send(
        self,
        delivery_id: str = DELIVERY,
        params: JsonObject | None = None,
        *,
        binding: str = BINDING,
        ready: asyncio.Barrier | None = None,
    ) -> StartAcceptance:
        key = webhook_key(binding, delivery_id)
        request = request_for(self.case, params)

        async def prepare(
            candidate: StartCandidate, deadline: float
        ) -> StartAcceptance | StartFactsResult:
            self.prepared.append(candidate.version_id)
            selected = await acquire_manual_start(
                self.database,
                request,
                candidate,
                limits=START_PREPARATION,
                deadline=deadline,
            )
            if isinstance(selected, StartAcceptance):
                return selected
            facts = read_manual_start_facts(
                selected, request, SELECTION, key=key, limits=START_PREPARATION
            )
            if ready is not None:
                await ready.wait()
            return facts

        clock = FakeClock(self.at)
        result = await accept_manual_start(
            ManualStartSelection(self.database),
            self.case.user,
            request,
            key,
            prepare,
            deadline=start_read_deadline(),
            identifiers=IdentifierGenerator(clock.now),
            clock=clock.now,
            webhook=WebhookStart(binding, self.authorize),
        )
        assert isinstance(result, StartAcceptance)
        return result


@pytest.mark.asyncio
async def test_webhook_replays_original_pin_before_new_limits_and_materializes_it(
    database: Database, evaluator: Evaluator
) -> None:
    case = await deploy(database, evaluator)
    version = await publish_version(database, evaluator, case, with_graph(params={}))
    delivery = Delivery(database, case)
    first = accepted(await delivery.send(params={"count": 1, "enabled": True}))
    async with database.transaction() as writer:
        await save_graph_default(writer, case.graph_id, 1, AT)
    await limit_backlog(database, case.namespace_id, 1)
    before = await start_rows(database)
    promotion = pending_promotion(database)
    scope = GraphResourceScope(case.namespace_id, case.graph_id, version)

    repeated = await delivery.send(params={"enabled": True, "count": 1})
    changed = await delivery.send(params={"enabled": True, "count": 1.0})
    full = await delivery.send("another-delivery")
    after = await start_rows(database)
    outcome = await promotion.process(
        first.run_id, deadline=start_read_deadline(), stopped=lambda: False
    )
    async with database.read_transaction() as reader:
        current = await run_by_id(reader, case.namespace_id, first.run_id)
        events = await events_of_run(reader, case.namespace_id, first.run_id)
        nodes = await node_instances_of_run(reader, case.namespace_id, first.run_id)
        expiry = await read_expiry_run_source(
            reader, scope, first.run_id, promotion.limits
        )

    assert first.graph_version_id == version != case.version_id
    assert repeated == StartAcceptance(AcceptanceOutcome.REPLAYED, first)
    assert changed == StartAcceptance(AcceptanceOutcome.MISMATCHED)
    assert full == StartAcceptance(AcceptanceOutcome.FULL, None, 1, 1)
    assert delivery.checks == [False, True] * 4
    assert delivery.prepared == [version, case.version_id]
    assert after == before
    assert DELIVERY not in str(after)
    [saved], [receipt], [admission] = after["run"], after["receipt"], after["admission"]
    key = f"webhook: {BINDING}:{hashlib.sha256(DELIVERY.encode()).hexdigest()}"
    assert saved["idempotency_key"] == receipt["idempotency_key"] == key
    assert saved["allow_unenforced_secrets"] is False
    assert saved["trigger"] == {
        "kind": "webhook",
        "binding_id": BINDING,
        "overlap": "queue",
        "occurrence_key": receipt["id"],
    }
    assert receipt["auth_kind"] == "hmac"
    assert receipt["payload"] == {}
    assert decode_start_receipt(receipt["start_outcome"]).binding_id == BINDING
    assert admission["run_bytes"] == record_bound(saved, tuple(run.c.keys()))
    assert admission["receipt_bytes"] == record_bound(
        receipt, tuple(inbound_event.c.keys())
    )
    assert outcome is PromotionOutcome.APPLIED
    assert current is not None
    assert current.graph_version_id == version
    assert current.trigger == saved["trigger"]
    assert expiry is not None
    assert expiry.trigger.binding_id == BINDING
    assert {event.kind for event in events} == {"run.created", "run.started"}
    assert all(
        isinstance(event.payload, dict) and event.payload["trigger"] == current.trigger
        for event in events
    )
    assert {node.node_path for node in nodes} == {"approve", "agent", "gate"}


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["version", "secrets", "binding"])
async def test_webhook_rejects_request_overrides_before_selection(
    database: Database, evaluator: Evaluator, override: str
) -> None:
    case = await deploy(database, evaluator)
    delivery = Delivery(database, case)
    key = webhook_key(encode(903) if override == "binding" else BINDING, DELIVERY)
    request = request_for(
        case,
        version=case.version_id if override == "version" else None,
        allow_unenforced_secrets=override == "secrets",
    )

    result = await select_manual_start(
        database,
        case.user,
        request,
        key,
        deadline=start_read_deadline(),
        webhook=WebhookStart(BINDING, delivery.authorize),
    )

    assert result == StartAcceptance(AcceptanceOutcome.REFUSED)
    assert delivery.checks == []
    assert not any((await start_rows(database)).values())


@pytest.mark.asyncio
async def test_webhook_receipts_outlive_inputs_and_need_no_token_response_cache(
    database: Database, evaluator: Evaluator
) -> None:
    case = await deploy(database, evaluator, with_graph(overlap="skip", params={}))
    delivery = Delivery(database, case)
    params: JsonObject = {"message": "private-original-input"}
    first = accepted(await delivery.send(params=params))
    skipped = await delivery.send("second")
    assert skipped.outcome is AcceptanceOutcome.SKIPPED
    async with database.transaction() as writer:
        await writer.execute(update(run).values(status="succeeded", finished_at=AT))
        await writer.execute(update(graph_version).values(status="retired"))
        await writer.execute(delete(run_inputs))
        assert await writer.scalar(select(idempotency_record.c.key)) is None
    before = await start_rows(database)
    reopened = Database(database.settings)
    retry = Delivery(reopened, case, at=AT + timedelta(days=2))

    try:
        accepted_again = await retry.send(params=params)
        skipped_again = await retry.send("second")
        changed = await retry.send()
    finally:
        await reopened.close()
    after = await start_rows(database)

    assert accepted_again == StartAcceptance(AcceptanceOutcome.REPLAYED, first)
    assert skipped_again == StartAcceptance(
        AcceptanceOutcome.REPLAYED, skipped.response
    )
    assert changed == StartAcceptance(AcceptanceOutcome.MISMATCHED)
    assert not retry.prepared
    assert "private-original-input" not in str(after)
    assert after == before


@pytest.mark.asyncio
async def test_webhook_duplicate_waiting_to_commit_replays_before_capacity(
    database: Database, evaluator: Evaluator
) -> None:
    case = await deploy(database, evaluator)
    await limit_backlog(database, case.namespace_id, 1)
    delivery = Delivery(database, case)
    ready = asyncio.Barrier(2)

    async with asyncio.timeout_at(start_read_deadline()):
        first, second = await asyncio.gather(
            delivery.send(ready=ready), delivery.send(ready=ready)
        )
    rows = await start_rows(database)

    assert {first.outcome, second.outcome} == {
        AcceptanceOutcome.ACCEPTED,
        AcceptanceOutcome.REPLAYED,
    }
    assert first.response == second.response
    assert delivery.checks == [False, False, True, True]
    assert all(len(table) == 1 for table in rows.values())
    assert database.writer_is_free()


@pytest.mark.asyncio
@pytest.mark.parametrize("overlap", [None, "allow", "skip"])
async def test_webhook_overlap_with_manual_start_and_binding_scoped_receipt(
    database: Database, evaluator: Evaluator, overlap: str | None
) -> None:
    case = await deploy(
        database, evaluator, None if overlap is None else with_graph(overlap=overlap)
    )
    delivery = Delivery(database, case)
    manual = accepted(await start(database, case, key=DELIVERY))
    promotion = pending_promotion(database)
    assert (
        await promotion.process(
            manual.run_id, deadline=start_read_deadline(), stopped=lambda: False
        )
        is PromotionOutcome.APPLIED
    )

    first = await delivery.send()
    again = await delivery.send()
    other = await delivery.send(binding=encode(903))
    rows = await start_rows(database)
    with pytest.raises(StartRecordRejected):
        await start(database, case, key=webhook_key(BINDING, DELIVERY))
    outcome = None
    if overlap != "skip":
        outcome = await promotion.process(
            accepted(first).run_id,
            deadline=start_read_deadline(),
            stopped=lambda: False,
        )

    assert again == StartAcceptance(AcceptanceOutcome.REPLAYED, first.response)
    assert other.outcome is first.outcome
    assert len(rows["receipt"]) == 3
    if overlap == "skip":
        assert first == StartAcceptance(
            AcceptanceOutcome.SKIPPED,
            SkippedStart(outcome="skipped", reason="overlap", run_id=None),
        )
        assert len(rows["run"]) == len(rows["admission"]) == 1
    else:
        assert len(rows["run"]) == len(rows["admission"]) == 3
        assert outcome is (
            PromotionOutcome.APPLIED if overlap == "allow" else PromotionOutcome.REFUSED
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("deny", ["read", "write", "commit"])
async def test_webhook_access_loss_withholds_receipt_and_rolls_back(
    database: Database, evaluator: Evaluator, replay: bool, deny: str
) -> None:
    case = await deploy(database, evaluator)
    if replay:
        accepted(await Delivery(database, case).send())
    delivery = Delivery(database, case, deny=deny)
    before = await start_rows(database)

    result = await delivery.send()
    after = await start_rows(database)

    assert result == StartAcceptance(AcceptanceOutcome.REFUSED)
    assert delivery.checks == ([False] if deny == "read" else [False, True])
    assert after == before
    assert database.writer_is_free()
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["binding", "receipt", "auth", "overlap"])
async def test_webhook_promotion_rejects_changed_authority_or_overlap(
    database: Database, evaluator: Evaluator, fault: str
) -> None:
    case = await deploy(database, evaluator)
    first = accepted(await Delivery(database, case).send())
    promotion = pending_promotion(database)
    async with database.transaction() as writer:
        if fault == "auth":
            await writer.execute(update(inbound_event).values(auth_kind="bearer"))
        elif fault == "receipt":
            receipt = await writer.scalar(select(inbound_event.c.start_outcome))
            assert receipt is not None
            receipt["binding_id"] = encode(903)
            await writer.execute(update(inbound_event).values(start_outcome=receipt))
        else:
            trigger = await writer.scalar(select(run.c.trigger))
            assert trigger is not None
            if fault == "binding":
                trigger["binding_id"] = encode(903)
            else:
                trigger["overlap"] = "allow"
            await writer.execute(update(run).values(trigger=trigger))
    before = await start_rows(database)

    if fault in ("auth", "receipt"):
        with pytest.raises(StartRecordRejected):
            await Delivery(database, case).send()
    outcome = await promotion.process(
        first.run_id, deadline=start_read_deadline(), stopped=lambda: False
    )
    after = await start_rows(database)

    assert outcome is PromotionOutcome.REFUSED
    assert after == before

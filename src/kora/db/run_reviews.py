from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import (
    ColumnElement,
    delete,
    exists,
    insert,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text, required_text
from kora.db.identifiers import is_identifier
from kora.db.retention_reads import PayloadRetention, read_payload_retentions
from kora.db.run_event_reads import RunGraph, read_event_graph, read_result_status
from kora.db.tables import (
    eval_observation,
    experiment_ticket,
    graph_default,
    graph_version,
    run,
    run_review,
)
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import decode_strict_json

ENTRY_LIMIT = 16


@dataclass(frozen=True)
class ReviewSource:
    id: str
    graph: RunGraph
    status: str
    origin: Literal["production", "evaluation", "experiment", "unknown"]
    deployment_digest: str
    contract_digest: str
    retention: PayloadRetention | None
    legacy_encoding: bool

    @property
    def expires_at(self) -> datetime | None:
        if not self.retention:
            return None
        policy = self.retention.policy
        ends: list[datetime] = []
        for period in (policy.transcripts, policy.artifact_payloads):
            if period != "forever" and len(period) <= 8:
                try:
                    ends.append(
                        self.retention.finished_at + timedelta(days=int(period[:-1]))
                    )
                except OverflowError:
                    continue
        return min(ends, default=None)

    def eligible(self, now: datetime) -> bool:
        end = self.expires_at
        return (
            self.origin == "production"
            and self.retention is not None
            and (end is None or now < end)
        )


def _production(trigger: JsonObject) -> bool:
    kind = trigger.get("kind")
    if trigger == {"kind": "manual"}:
        return True
    keys = {"kind", "overlap", "occurrence_key"}
    if kind == "webhook":
        binding = trigger.get("binding_id")
        if not isinstance(binding, str) or not is_identifier(binding):
            return False
        keys.add("binding_id")
    occurrence = trigger.get("occurrence_key")
    return (
        kind in ("manual", "cron", "webhook")
        and set(trigger) == keys
        and isinstance(occurrence, str)
        and is_identifier(occurrence)
        and trigger.get("overlap") in ("allow", "skip", "queue")
    )


async def source_record(
    connection: AsyncConnection, namespace: str, identity: str
) -> ReviewSource:
    graph = await read_event_graph(connection, namespace, identity)
    status = await read_result_status(connection, namespace, identity)
    statement = (
        select(
            bounded_text(connection, run.c.trigger, 2048),
            bounded_text(connection, graph_version.c.status, 64),
            bounded_text(connection, graph_version.c.deployment_digest, 64),
            bounded_text(connection, graph_version.c.execution_contract_digest, 64),
            graph_version.c.value_encoding_version.is_(None),
            exists().where(eval_observation.c.run_id == run.c.id),
            exists().where(experiment_ticket.c.run_id == run.c.id),
            run.c.rerun_of_run_id.is_not(None),
            or_(
                run.c.idempotency_key.startswith("evaluation "),
                run.c.idempotency_key.startswith("experiment "),
                run.c.idempotency_key.startswith("kora/improvement/"),
                run.c.idempotency_key.startswith("improvement "),
            ),
        )
        .select_from(run)
        .join(graph_version, graph_version.c.id == run.c.graph_version_id)
        .where(run.c.namespace_id == namespace, run.c.id == identity)
    )
    raw, state, digest, contract, legacy, evaluation, experiment, rerun, reserved = (
        await connection.execute(statement)
    ).one()
    trigger = decode_strict_json(required_text(raw).encode(), 2048, 3)
    origin: Literal["production", "evaluation", "experiment", "unknown"] = "unknown"
    if experiment:
        origin = "experiment"
    elif evaluation or state == "trial":
        origin = "evaluation"
    elif (
        not rerun
        and not reserved
        and state == "active"
        and isinstance(trigger, dict)
        and _production(trigger)
    ):
        origin = "production"
    policies = await read_payload_retentions(connection, namespace, {identity})
    return ReviewSource(
        identity,
        graph,
        required_text(status),
        origin,
        required_text(digest),
        required_text(contract),
        policies.get(identity),
        legacy,
    )


async def recent(
    connection: AsyncConnection, namespace: str, selected: ReviewSource
) -> tuple[str, ...]:
    peers = await connection.scalars(
        select(run.c.id)
        .where(
            run.c.namespace_id == namespace,
            run.c.graph_id == selected.graph.graph_id,
            run.c.graph_version_id == selected.graph.version_id,
            run.c.id != selected.id,
        )
        .order_by(run.c.id.desc())
        .limit(7)
    )
    return selected.id, *tuple(required_text(row) for row in peers)


@dataclass(frozen=True)
class SavedReview:
    key: str
    digest: str
    document: str | None
    expires_at: datetime | None


def _live(now: datetime) -> ColumnElement[bool]:
    return or_(run_review.c.expires_at.is_(None), run_review.c.expires_at > now)


def _document(value: object) -> str | None:
    return required_text(value) if value is not None else None


def judge_key(delivery_id: str) -> str:
    return ":" + urlsafe_b64encode(bytes.fromhex(delivery_id)).decode("ascii")


def _visible() -> ColumnElement[bool]:
    c = run_review.c
    return c.document.is_not(None) & ~c.request_key.startswith("!")


async def history_truncated(
    connection: AsyncConnection, identity: str, now: datetime
) -> bool:
    c = run_review.c
    extra = await connection.scalar(
        select(c.request_key)
        .where(c.run_id == identity, _live(now), _visible())
        .offset(ENTRY_LIMIT)
        .limit(1)
    )
    return extra is not None


async def entries(
    connection: AsyncConnection, identity: str, now: datetime, *, key: str | None = None
) -> tuple[SavedReview, ...]:
    c = run_review.c
    query = (
        select(
            c.request_key,
            c.request_digest,
            bounded_text(connection, c.document, 65536),
            c.expires_at,
        )
        .where(c.run_id == identity, _live(now))
        .order_by(c.created_at.desc(), c.request_key.desc())
        .limit(ENTRY_LIMIT)
    )
    if key is not None:
        query = query.where(c.request_key == key)
    else:
        query = query.where(_visible())
    rows = await connection.execute(query)
    return tuple(
        SavedReview(
            required_text(k),
            required_text(d),
            _document(doc),
            end,
        )
        for k, d, doc, end in rows
    )


async def reserve(
    connection: AsyncConnection,
    identity: str,
    key: str,
    digest: str,
    now: datetime,
    expires_at: datetime | None,
    document: str | None,
) -> None:
    c = run_review.c
    await connection.execute(
        delete(run_review).where(
            c.run_id == identity, c.request_key == key, c.expires_at <= now
        )
    )
    await connection.execute(
        delete(run_review).where(
            tuple_(c.run_id, c.request_key).in_(
                select(c.run_id, c.request_key).where(c.expires_at <= now).limit(32)
            )
        )
    )
    await connection.execute(
        insert(run_review).values(
            run_id=identity,
            request_key=key,
            request_digest=digest,
            created_at=now,
            expires_at=expires_at,
            document=document,
        )
    )


async def replace_entry(
    connection: AsyncConnection,
    identity: str,
    key: str,
    previous: str | None,
    document: str,
    now: datetime,
) -> bool:
    c = run_review.c
    result = await connection.execute(
        update(run_review)
        .where(
            c.run_id == identity,
            c.request_key == key,
            c.document == previous,
            _live(now),
        )
        .values(document=document)
    )
    return result.rowcount == 1


@dataclass(frozen=True)
class PinnedSample:
    version: str
    pinned: datetime
    runs: tuple[tuple[str, datetime], ...]


async def pinned_sample(
    reader: AsyncConnection, ns: str, item: ReviewSource
) -> PinnedSample | None:
    pin = graph_default.c
    version = graph_version.c
    selected = (
        await reader.execute(
            select(version.id, pin.updated_at)
            .select_from(graph_default)
            .join(
                graph_version,
                (version.graph_id == pin.graph_id) & (version.number == pin.number),
            )
            .where(
                pin.graph_id == item.graph.graph_id,
                version.status == "active",
                version.id != item.graph.version_id,
            )
        )
    ).one_or_none()
    if not selected:
        return None
    identity, pinned = selected
    rows = await reader.execute(
        select(run.c.id, run.c.created_at)
        .where(
            run.c.namespace_id == ns,
            run.c.graph_id == item.graph.graph_id,
            run.c.graph_version_id == identity,
            run.c.created_at >= pinned,
        )
        .order_by(run.c.created_at.desc(), run.c.id.desc())
        .limit(8)
    )
    return PinnedSample(identity, pinned, tuple((name, at) for name, at in rows))


async def claim_improvement(
    writer: AsyncConnection,
    selected: ReviewSource,
    improvement_id: str,
    stage: Literal["propose", "graph_draft"],
    now: datetime,
    expires_at: datetime | None,
) -> None:
    marker = "!" + stage + "." + improvement_id[:48]
    taken = await writer.scalar(
        select(run_review.c.run_id)
        .join(run, run.c.id == run_review.c.run_id)
        .where(
            run.c.graph_version_id == selected.graph.version_id,
            run_review.c.request_key == marker,
            _live(now),
        )
        .limit(1)
    )
    if taken is not None:
        raise ValueError("improvement already reserved")
    await reserve(writer, selected.id, marker, improvement_id, now, expires_at, None)

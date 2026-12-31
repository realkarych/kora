from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.cost_reads import bounded_text
from kora.db.retention import (
    INVALID_RETENTION,
    RetentionSnapshot,
    RetentionSnapshotError,
    classify_retention_snapshot,
)
from kora.db.tables import artifact_version, run
from kora.db.types import normalise_timestamp
from kora.ir.vcs_ref_json import decode_strict_json

SNAPSHOT_BYTES = 64 * 1024


def _elapsed(period: str, days: int) -> bool:
    if period == "forever" or days < 0:
        return False
    required = period[:-1]
    age = str(days)
    return (len(age), age) >= (len(required), required)


@dataclass(frozen=True, slots=True)
class PayloadRetention:
    finished_at: datetime
    policy: RetentionSnapshot
    has_session: bool

    def artifact_expired(self, type_name: str, now: datetime) -> bool:
        if type_name == "VcsRef":
            return False
        period = (
            self.policy.transcripts
            if type_name == "AgentSession"
            else self.policy.artifact_payloads
        )
        return _elapsed(period, (now - self.finished_at).days)

    def result_expired(self, now: datetime) -> bool:
        days = (now - self.finished_at).days
        return _elapsed(self.policy.artifact_payloads, days) or (
            self.has_session and _elapsed(self.policy.transcripts, days)
        )


async def read_payload_retentions(
    connection: AsyncConnection,
    namespace_id: str,
    run_ids: set[str],
    *,
    for_result: bool = False,
    require_version: bool = False,
) -> dict[str, PayloadRetention]:
    """Read finished runs' policies, optionally rejecting unversioned runs."""
    if not run_ids:
        return {}
    fields = run.c
    statement = select(
        fields.id,
        fields.retention_version,
        bounded_text(connection, fields.status, 32),
        bounded_text(connection, fields.retention, SNAPSHOT_BYTES),
        bounded_text(connection, fields.finished_at, 128),
    ).where(
        fields.namespace_id == namespace_id,
        fields.id.in_(run_ids),
        or_(
            fields.status.not_in(("pending", "running")),
            fields.finished_at.is_not(None),
        ),
    )
    if not require_version:
        statement = statement.where(fields.retention_version.is_not(None))
    if for_result:
        saved = artifact_version.c
        statement = statement.add_columns(
            exists()
            .where(
                saved.run_id == fields.id,
                saved.status == "published",
                saved.type_name == "AgentSession",
            )
            .label("has_session")
        )
    rows = (await connection.execute(statement)).mappings()
    policies: dict[str, PayloadRetention] = {}
    for row in rows:
        raw, finished = row["retention"], row["finished_at"]
        if (
            row["status"] not in ("succeeded", "failed", "cancelled")
            or not isinstance(raw, str)
            or not isinstance(finished, str)
        ):
            raise RetentionSnapshotError(INVALID_RETENTION)
        try:
            snapshot = classify_retention_snapshot(
                row["retention_version"],
                decode_strict_json(raw.encode(), SNAPSHOT_BYTES, 1),
            )
            instant = normalise_timestamp(datetime.fromisoformat(finished))
        except (ValueError, RecursionError, OverflowError):
            raise RetentionSnapshotError(INVALID_RETENTION) from None
        if not isinstance(snapshot, RetentionSnapshot):
            raise RetentionSnapshotError(INVALID_RETENTION)
        policies[row["id"]] = PayloadRetention(
            instant, snapshot, row.get("has_session", True)
        )
    return policies

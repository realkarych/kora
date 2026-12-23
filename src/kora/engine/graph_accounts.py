from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import (
    ColumnElement,
    Table,
    Text,
    and_,
    case,
    cast,
    func,
    insert,
    select,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.evaluations_v1 import EVALUATIONS_REVISION
from kora.db.experiments_v1 import EXPERIMENTS_REVISION
from kora.db.first_claim_basis import claim_basis_revision
from kora.db.identifiers import is_identifier
from kora.db.tables import (
    eval_observation,
    experiment_ticket,
    graph,
    graph_account_revision,
    graph_version,
    run,
    run_account,
)
from kora.db.team_authorization_schema import team_authorization_available
from kora.db.transactions import writer_transaction
from kora.db.types import POSTGRESQL, SQLITE, normalise_timestamp
from kora.ir.vcs_ref_json import decode_strict_json

PERMISSIONS_BYTES = 256
MAX_REVISION = 2**31 - 1


class GraphAccountRejected(ValueError):
    def __init__(self) -> None:
        super().__init__("The graph account is unavailable.")


def _identifier(value: object) -> str:
    if type(value) is not str or not is_identifier(value):
        raise GraphAccountRejected()
    return value


def _supported(text: object) -> bool:
    if type(text) is not str:
        return False
    value = decode_strict_json(text.encode("utf-8"), PERMISSIONS_BYTES, 2)
    return (
        isinstance(value, dict)
        and type(value.get("version")) is int
        and value == {"version": 1, "tools": [], "secrets": []}
    )


async def _require_graph(
    connection: AsyncConnection,
    namespace_id: str,
    graph_id: str,
    *,
    lock: Literal["shared", "exclusive"] | None,
) -> None:
    lease = writer_transaction(connection) if lock is not None else None
    statement = select(graph.c.id).where(
        graph.c.id == _identifier(graph_id),
        graph.c.namespace_id == _identifier(namespace_id),
    )
    if lock is not None:
        statement = statement.with_for_update(read=lock == "shared")
    if await connection.scalar(statement) != graph_id:
        raise GraphAccountRejected()
    if lease is not None:
        lease.require_active()


@dataclass(frozen=True, slots=True)
class GraphAccounts:
    revisions: Table = graph_account_revision
    bindings: Table = run_account

    def current_run_binding(self) -> ColumnElement[bool]:
        fields = self.revisions.c
        binding = self.bindings.c
        latest = (
            select(case((fields.enabled.is_(True), fields.revision)))
            .where(fields.graph_id == run.c.graph_id)
            .order_by(fields.revision.desc())
            .limit(1)
            .correlate(run)
            .scalar_subquery()
        )
        return (
            select(binding.run_id)
            .where(
                binding.run_id == run.c.id,
                binding.graph_id == run.c.graph_id,
                binding.revision == latest,
            )
            .exists()
        )

    async def set_enabled(
        self,
        writer: AsyncConnection,
        namespace_id: str,
        graph_id: str,
        enabled: bool,
        now: datetime,
    ) -> int:
        if type(enabled) is not bool:
            raise GraphAccountRejected()
        await _require_graph(writer, namespace_id, graph_id, lock="exclusive")
        fields = self.revisions.c
        latest: object = await writer.scalar(
            select(fields.revision)
            .where(fields.graph_id == graph_id)
            .order_by(fields.revision.desc())
            .limit(1)
        )
        if latest is not None and (
            type(latest) is not int or not 1 <= latest < MAX_REVISION
        ):
            raise GraphAccountRejected()
        revision = 1 if latest is None else latest + 1
        at = normalise_timestamp(now)
        await writer.execute(
            insert(self.revisions).values(
                graph_id=graph_id,
                revision=revision,
                enabled=enabled,
                permissions={"version": 1, "tools": [], "secrets": []},
                created_at=at,
                updated_at=at,
            )
        )
        return revision

    async def _revision(
        self,
        connection: AsyncConnection,
        graph_id: str,
        *,
        number: int | None = None,
        allow_disabled: bool = False,
    ) -> int:
        fields = self.revisions.c
        value = fields.permissions
        if connection.dialect.name == POSTGRESQL:
            fits = and_(
                func.pg_catalog.pg_column_compression(value).is_(None),
                func.pg_catalog.pg_column_size(value) <= PERMISSIONS_BYTES,
            )
        elif connection.dialect.name == SQLITE:
            fits = and_(
                func.typeof(value) == "text",
                func.octet_length(value) <= PERMISSIONS_BYTES * 2,
            )
        else:
            raise GraphAccountRejected()
        statement = (
            select(
                fields.revision,
                fields.enabled,
                case((fits, cast(value, Text()))),
            )
            .where(fields.graph_id == graph_id)
            .order_by(fields.revision.desc())
            .limit(1)
        )
        if number is not None:
            statement = statement.where(fields.revision == number)
        row = (await connection.execute(statement)).one_or_none()
        if (
            row is None
            or type(row[0]) is not int
            or not 1 <= row[0] <= MAX_REVISION
            or not (row[1] is True or (allow_disabled and row[1] is False))
            or not _supported(row[2])
        ):
            raise GraphAccountRejected()
        return row[0]

    async def has_newer_revision(
        self,
        connection: AsyncConnection,
        namespace_id: str,
        graph_id: str,
        revision: int,
        *,
        lock: bool,
    ) -> bool:
        await _require_graph(
            connection, namespace_id, graph_id, lock="shared" if lock else None
        )
        latest = await self._revision(connection, graph_id, allow_disabled=True)
        return latest > revision

    async def require_for_skip(
        self,
        connection: AsyncConnection,
        namespace_id: str,
        graph_id: str,
        *,
        lock: bool,
    ) -> int:
        await _require_graph(
            connection, namespace_id, graph_id, lock="shared" if lock else None
        )
        return await self._revision(connection, graph_id)

    async def insert_run(
        self, writer: AsyncConnection, values: dict[str, object]
    ) -> None:
        values = values.copy()
        namespace_id = _identifier(values.get("namespace_id"))
        graph_id = _identifier(values.get("graph_id"))
        version_id = _identifier(values.get("graph_version_id"))
        run_id = _identifier(values.get("id"))
        created = values.get("created_at")
        if type(created) is not datetime:
            raise GraphAccountRejected()
        await _require_graph(writer, namespace_id, graph_id, lock="shared")
        version = await writer.scalar(
            select(graph_version.c.id).where(
                graph_version.c.id == version_id,
                graph_version.c.graph_id == graph_id,
            )
        )
        if version != version_id:
            raise GraphAccountRejected()
        revision = await self._revision(writer, graph_id)
        await writer.execute(insert(run).values(**values))
        await writer.execute(
            insert(self.bindings).values(
                run_id=run_id,
                graph_id=graph_id,
                revision=revision,
                created_at=created,
                updated_at=created,
            )
        )

    async def _pinned(
        self, connection: AsyncConnection, namespace_id: str, graph_id: str, run_id: str
    ) -> int:
        binding = self.bindings.c
        statement = (
            select(binding.revision)
            .select_from(
                self.bindings.join(run, binding.run_id == run.c.id)
                .join(graph, graph.c.id == run.c.graph_id)
                .join(graph_version, graph_version.c.id == run.c.graph_version_id)
            )
            .where(
                binding.run_id == _identifier(run_id),
                binding.graph_id == _identifier(graph_id),
                run.c.graph_id == graph_id,
                graph_version.c.graph_id == graph_id,
                run.c.namespace_id == _identifier(namespace_id),
                graph.c.namespace_id == namespace_id,
            )
        )
        pinned: object = await connection.scalar(statement)
        if type(pinned) is not int or not 1 <= pinned <= MAX_REVISION:
            raise GraphAccountRejected()
        return pinned

    async def require_current(
        self, connection: AsyncConnection, namespace_id: str, graph_id: str, run_id: str
    ) -> None:
        pinned = await self._pinned(connection, namespace_id, graph_id, run_id)
        if pinned != await self._revision(connection, graph_id):
            raise GraphAccountRejected()

    async def superseded(
        self, writer: AsyncConnection, namespace_id: str, graph_id: str, run_id: str
    ) -> bool:
        try:
            if not await team_authorization_available(writer):
                return False
            await _require_graph(writer, namespace_id, graph_id, lock="shared")
            pinned = await self._pinned(writer, namespace_id, graph_id, run_id)
            latest = await self._revision(writer, graph_id, allow_disabled=True)
            return (
                latest > pinned
                and await self._revision(writer, graph_id, number=pinned) == pinned
            )
        except (ClaimSourcesRejected, GraphAccountRejected):
            return False

    async def guard_claim(
        self, writer: AsyncConnection, namespace_id: str, graph_id: str, run_id: str
    ) -> None:
        await _require_graph(writer, namespace_id, graph_id, lock="shared")
        await self.require_current(writer, namespace_id, graph_id, run_id)

    async def permits_claim(
        self,
        connection: AsyncConnection,
        namespace_id: str,
        graph_id: str,
        run_id: str,
        *,
        team: bool,
        lock: bool,
        recorded: Callable[[AsyncConnection, str], Awaitable[bool]] | None = None,
    ) -> bool:
        if not await team_authorization_available(connection):
            return not team
        revision = await claim_basis_revision(connection)
        if revision in (EVALUATIONS_REVISION, EXPERIMENTS_REVISION):
            pilot = (
                select(eval_observation.c.run_id)
                .where(eval_observation.c.run_id == run.c.id)
                .exists()
            )
            if revision == EXPERIMENTS_REVISION:
                pilot = (
                    pilot
                    | select(experiment_ticket.c.run_id)
                    .where(experiment_ticket.c.run_id == run.c.id)
                    .exists()
                )
            binding = (
                await connection.execute(
                    select(run.c.idempotency_key, graph_version.c.status, pilot)
                    .join(graph_version, graph_version.c.id == run.c.graph_version_id)
                    .where(run.c.id == run_id)
                )
            ).one_or_none()
            if binding is None:
                return False
            key, status, assigned = binding
            reserved = isinstance(key, str) and key.startswith(
                ("evaluation ", "experiment ")
            )
            if assigned or reserved or status == "trial":
                if (
                    not team
                    or not assigned
                    or not reserved
                    or recorded is None
                    or status not in ("active", "trial")
                ):
                    return False
                if not await recorded(connection, run_id):
                    return False
        if not team:
            return (
                await connection.scalar(
                    select(self.bindings.c.run_id).where(
                        self.bindings.c.run_id == _identifier(run_id)
                    )
                )
                is None
            )
        try:
            if lock:
                await self.guard_claim(connection, namespace_id, graph_id, run_id)
            else:
                await self.require_current(connection, namespace_id, graph_id, run_id)
        except GraphAccountRejected:
            return False
        return True

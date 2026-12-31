from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Connection, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.db.artifact_reads_schema import artifact_reads_available
from kora.db.claim_source_values import ClaimSourcesRejected
from kora.db.first_claim_basis import claim_basis_revision
from kora.db.graph_default_schema import graph_default_available
from kora.db.maintenance import PostgreSQLBackend, postgresql_backend
from kora.db.run_list_schema import run_list_available
from kora.db.team_authorization_schema import (
    attempt_patches_available,
    attempt_traces_available,
    evaluations_available,
    experiments_available,
    judge_preferences_available,
    personal_publication_available,
    protection_available,
    run_reviews_available,
    run_revisions_available,
    state_rotation_available,
    team_authorization_available,
)
from kora.db.webhook_binding_schema import webhook_binding_available

SHARED_LEASE = "kora_shared_migration_lease"
_STATE = text("""
    SELECT pg_catalog.pg_backend_pid(), pg_catalog.pg_is_in_recovery(),
           pg_catalog.count(*),
           pg_catalog.count(*) FILTER (WHERE mode = 'ShareLock' AND granted)
    FROM pg_catalog.pg_locks
    WHERE pid = pg_catalog.pg_backend_pid() AND locktype = 'advisory'
      AND classid = 0 AND objid = CAST(:key AS pg_catalog.oid) AND objsubid = 1
    """)
_ACQUIRE = text(
    "SELECT pg_catalog.pg_try_advisory_lock_shared(CAST(:key AS pg_catalog.int8))"
)
_RELEASE = text(
    "SELECT pg_catalog.pg_advisory_unlock_shared(CAST(:key AS pg_catalog.int8))"
)


class MigrationLeaseUnavailable(SQLAlchemyError):
    def __init__(self) -> None:
        super().__init__("installed database schema is unavailable")


@dataclass(slots=True)
class SharedMigrationLease:
    connection: AsyncConnection
    key: int
    revision: str
    pid: int | None = None
    backend: PostgreSQLBackend | None = None
    acquired: bool = False
    uncertain: bool = False

    async def _verify(self, held: bool) -> None:
        connection = self.connection
        if connection.closed or connection.invalidated:
            raise MigrationLeaseUnavailable()
        if (
            self.backend is None
            or await postgresql_backend(connection) is not self.backend
        ):
            raise MigrationLeaseUnavailable()
        row = (await connection.execute(_STATE, {"key": self.key})).one()
        if tuple(row) != (self.pid, False, int(held), int(held)):
            raise MigrationLeaseUnavailable()

    async def acquire(self, check: Callable[[], None]) -> None:
        def before_statement(connection: Connection, *arguments: object) -> None:
            check()

        native = self.connection.sync_connection
        event.listen(native, "before_cursor_execute", before_statement)
        try:
            await self._acquire()
        finally:
            event.remove(native, "before_cursor_execute", before_statement)

    async def _acquire(self) -> None:
        connection = self.connection
        self.uncertain = True
        connection.info[SHARED_LEASE] = True
        backend = await postgresql_backend(connection)
        if backend is None:
            raise MigrationLeaseUnavailable()
        self.backend = backend
        self.pid = backend.get_server_pid()
        await self._verify(False)
        acquired: object = await connection.scalar(_ACQUIRE, {"key": self.key})
        if type(acquired) is not bool:
            raise MigrationLeaseUnavailable()
        self.acquired = acquired
        self.uncertain = False
        if not acquired:
            raise MigrationLeaseUnavailable()
        await self._verify(True)
        try:
            if await claim_basis_revision(connection) != self.revision:
                raise MigrationLeaseUnavailable()
            if not await team_authorization_available(connection):
                raise MigrationLeaseUnavailable()
            if not await graph_default_available(connection):
                raise MigrationLeaseUnavailable()
            if not await connection.run_sync(webhook_binding_available):
                raise MigrationLeaseUnavailable()
            if not await connection.run_sync(artifact_reads_available):
                raise MigrationLeaseUnavailable()
            if (
                not await connection.run_sync(evaluations_available)
                or not await connection.run_sync(protection_available)
                or not await connection.run_sync(experiments_available)
                or not await connection.run_sync(attempt_traces_available)
                or not await connection.run_sync(run_reviews_available)
                or not await connection.run_sync(judge_preferences_available)
                or not await connection.run_sync(attempt_patches_available)
                or not await connection.run_sync(run_revisions_available)
                or not await connection.run_sync(personal_publication_available)
                or not await connection.run_sync(state_rotation_available)
            ):
                raise MigrationLeaseUnavailable()
            if not await connection.run_sync(run_list_available):
                raise MigrationLeaseUnavailable()
        except ClaimSourcesRejected:
            raise MigrationLeaseUnavailable() from None
        await connection.commit()
        await self._verify(True)
        await connection.commit()

    async def release(self) -> None:
        connection = self.connection
        if self.backend is None and not self.uncertain:
            return
        if self.uncertain:
            raise MigrationLeaseUnavailable()
        await connection.rollback()
        await self._verify(self.acquired)
        if self.acquired:
            if await connection.scalar(_RELEASE, {"key": self.key}) is not True:
                raise MigrationLeaseUnavailable()
            await self._verify(False)
        await connection.commit()
        connection.info.pop(SHARED_LEASE, None)

    async def retire(self) -> None:
        connection = self.connection
        if connection.closed:
            raise MigrationLeaseUnavailable()
        await connection.invalidate()
        await connection.rollback()
        if self.pid is None:
            raise MigrationLeaseUnavailable()
        retired = await connection.scalar(
            text("""
                SELECT NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_stat_activity WHERE pid = :pid
                ) AND NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_locks WHERE pid = :pid
                      AND locktype = 'advisory' AND classid = 0
                      AND objid = CAST(:key AS pg_catalog.oid) AND objsubid = 1
                )
                """),
            {"pid": self.pid, "key": self.key},
        )
        if retired is not True:
            raise MigrationLeaseUnavailable()

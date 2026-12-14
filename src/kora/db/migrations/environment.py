from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext, MigrationInfo
from alembic.script import ScriptDirectory
from sqlalchemy import Column, Connection, RootTransaction, inspect, text
from sqlalchemy.schema import SchemaItem
from sqlalchemy.types import TypeDecorator, TypeEngine
from sqlalchemy.util import await_

from kora.db import run_event_position_reads as position_reads
from kora.db.admission_wait_v1 import SQLITE_OWNER_INDEX
from kora.db.attempt_capacity_v1 import SQLITE_DEPLOYED_INDEX
from kora.db.claim_sources_v1 import LOCATORS
from kora.db.connection import (
    MIGRATION_LEASE,
    MIGRATION_LOCK_TIMEOUT,
    POSTGRESQL_MIGRATION_TIMEOUT_QUERY,
    is_ordinary_sqlite_driver,
)
from kora.db.custody_models import CustodyUnavailable
from kora.db.custody_schema import (
    ISOLATED_FRONTIER_REVISION,
    ISOLATED_PARTICIPANT_REVISION,
)
from kora.db.first_claim_catalog_v1 import CATALOG_TABLE_NAMES
from kora.db.graph_publication_digest_v1 import INVALID_ID_INDEX
from kora.db.graph_publication_ordinal_v1 import (
    ORDINAL_INVALID_INDEX,
    ORDINAL_VALID_INDEX,
)
from kora.db.run_event_maintenance_admission import (
    POSITION_AUTHORITY,
    POSITION_TARGET,
    PREDECESSOR_REVISION,
    PositionMaintenanceRefused,
    PositionMigrationAuthority,
    earlier_position_target,
    fresh_position_authority,
    predecessor_shape,
)
from kora.db.run_event_page_v1 import SQLITE_EVENT_PAGE_INDEX
from kora.db.run_event_position_schema import position_schema_available
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.db.run_input_locator_v1 import (
    SQLITE_RUN_INPUT_LOCATOR_INDEX,
    SQLITE_RUN_LOCATOR_INDEX,
)
from kora.db.run_queue_index_v1 import POSTGRES_QUEUE_INDEX, SQLITE_QUEUE_INDEX
from kora.db.tables import GRAPH_VERSION_SCOPE_INDEX, metadata
from kora.db.types import POSTGRESQL, SQLITE
from kora.sqlite.driver import Connection as NativeConnection

if TYPE_CHECKING:
    from kora.db.custody_writer import CustodyDriverConnection

MIGRATIONS_DIRECTORY: Path = Path(__file__).resolve().parent
HEAD: str = "head"
CONNECTION_ATTRIBUTE: str = "connection"
ISOLATED_ANCESTRY: str = "isolated_sqlite_ancestry"
SQLITE_STAMPS = text(
    "SELECT CASE WHEN octet_length(version_num) <= 64 THEN version_num END "
    "FROM main.alembic_version LIMIT 2"
)
POSTGRES_STAMPS = text(
    "SELECT CASE WHEN pg_catalog.octet_length(version_num) <= 64 THEN version_num END "
    "FROM alembic_version LIMIT 2"
)


@dataclass(frozen=True)
class MigrationReport:
    dialect: str
    from_revision: str | None
    to_revision: str
    steps: int


def alembic_config(connection: Connection | None = None) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
    config.set_main_option("prepend_sys_path", "")
    if connection is not None:
        config.attributes[CONNECTION_ATTRIBUTE] = connection
    return config


def head_revision(config: Config) -> str:
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("the migration directory has no head revision")
    return head


def current_revision(connection: Connection) -> str | None:
    schema = "main" if connection.dialect.name == SQLITE else None
    if not inspect(connection).has_table("alembic_version", schema=schema):
        return None
    stamps = connection.scalars(SQLITE_STAMPS if schema else POSTGRES_STAMPS).all()
    match stamps:
        case []:
            return None
        case [str(stamp)] if stamp != "base" and (
            earlier_position_target(stamp) or stamp == POSITION_REVISION
        ):
            return stamp
        case _:
            raise PositionMaintenanceRefused


def admitted_position_state(
    connection: Connection,
) -> position_reads.PositionTransition:
    if not predecessor_shape(connection) or not position_schema_available(connection):
        raise PositionMaintenanceRefused
    return position_reads.read_position_transition_sync(connection)


def prepared_position_catalog(
    connection: Connection, binding: tuple[str, str] | None = None
) -> bool:
    state = admitted_position_state(connection)
    return state.ready if binding is None else binding == (state.operation, state.proof)


def pending_steps(config: Config, from_revision: str | None, head: str) -> int:
    script = ScriptDirectory.from_config(config)
    lower = from_revision if from_revision is not None else "base"
    return sum(1 for _ in script.iterate_revisions(head, lower))


def bound_lock_waits(connection: Connection) -> None:
    if connection.dialect.name == POSTGRESQL:
        connection.execute(
            POSTGRESQL_MIGRATION_TIMEOUT_QUERY,
            {"value": MIGRATION_LOCK_TIMEOUT, "local": True},
        )


ManagedPosition = tuple[tuple[str, str], Callable[[Connection], None]]


def sqlite_custody_checkout(connection: Connection) -> bool:
    if connection.dialect.name != SQLITE or is_ordinary_sqlite_driver(connection):
        return False

    from kora.db.custody_writer import CustodyDriverConnection

    return isinstance(connection.connection.driver_connection, CustodyDriverConnection)


def upgrade_to_head(
    connection: Connection,
    target: str = HEAD,
    managed: ManagedPosition | None = None,
) -> MigrationReport:
    if sqlite_custody_checkout(connection):
        raise PositionMaintenanceRefused
    bound_lock_waits(connection)
    config = alembic_config(connection)
    head = head_revision(config) if target == HEAD else target
    from_revision = current_revision(connection)
    positioned = not earlier_position_target(target)
    if positioned:
        if connection.info.get(POSITION_TARGET) != target:
            raise PositionMaintenanceRefused
        if managed is not None:
            managed[1](connection)
        binding = None if managed is None else managed[0]
        if from_revision == POSITION_REVISION and prepared_position_catalog(
            connection, binding
        ):
            return MigrationReport(connection.dialect.name, from_revision, head, 0)
        if managed is None and from_revision is None:
            authority = fresh_position_authority(connection)
        elif managed is not None and from_revision == PREDECESSOR_REVISION:
            authority = PositionMigrationAuthority(connection, managed[1], managed[0])
        else:
            raise PositionMaintenanceRefused
        connection.info[POSITION_AUTHORITY] = authority
    steps = pending_steps(config, from_revision, head)
    try:
        if connection.info.get(MIGRATION_LEASE):
            connection.commit()
        elif connection.dialect.name == POSTGRESQL and steps:
            raise RuntimeError(
                "PostgreSQL upgrades require a dedicated migration lease"
            )
        command.upgrade(config, target)
    finally:
        if positioned:
            connection.info.pop(POSITION_AUTHORITY, None)
    return MigrationReport(
        dialect=connection.dialect.name,
        from_revision=from_revision,
        to_revision=head,
        steps=steps,
    )


@dataclass
class IsolatedAncestry:
    connection: Connection
    original: "CustodyDriverConnection"
    attempt: NativeConnection
    transaction: RootTransaction
    expected: tuple[str, ...]
    applied: int = 0

    def require_checkout(self, connection: Connection) -> None:
        if (
            connection is not self.connection
            or connection.get_transaction() is not self.transaction
            or not self.transaction.is_active
            or connection.connection.driver_connection is not self.original
            or self.original.native_candidate is not self.attempt
            or not await_(
                self.original.custody_worker(
                    lambda: self.attempt.isolated_migration_active
                )
            )
        ):
            raise CustodyUnavailable

    def observe(
        self,
        ctx: MigrationContext,
        step: MigrationInfo,
        heads: Collection[str],
        run_args: Mapping[str, object],
    ) -> None:
        if self.applied >= len(self.expected) or ctx.connection is not self.connection:
            raise CustodyUnavailable
        revision = self.expected[self.applied]
        if (
            not step.is_upgrade
            or step.is_stamp
            or step.up_revision_id != revision
            or set(heads) != {revision}
        ):
            raise CustodyUnavailable
        self.applied += 1


def upgrade_isolated_sqlite(
    connection: Connection,
    scripts: Path,
    original: "CustodyDriverConnection",
    attempt: NativeConnection,
    revision: str,
) -> None:
    transaction = connection.get_transaction()
    if (
        revision not in (ISOLATED_FRONTIER_REVISION, ISOLATED_PARTICIPANT_REVISION)
        or connection.dialect.name != SQLITE
        or transaction is None
    ):
        raise CustodyUnavailable
    config = alembic_config(connection)
    prefix = "run_event_metadata_0034"
    ordinary = ScriptDirectory.from_config(config)
    config.set_main_option("path_separator", "newline")
    config.set_main_option(
        "version_locations", f"{MIGRATIONS_DIRECTORY / 'versions'}\n{scripts}"
    )
    graph = ScriptDirectory.from_config(config)
    private = (
        (revision, ISOLATED_FRONTIER_REVISION)
        if revision == ISOLATED_PARTICIPANT_REVISION
        else (revision,)
    )
    for name, parent in zip(private, (*private[1:], prefix), strict=True):
        script = graph.get_revision(name)
        if (
            script.down_revision != parent
            or Path(script.path) != scripts / f"{name}.py"
        ):
            raise CustodyUnavailable
    selected = tuple(
        script.revision for script in graph.iterate_revisions(revision, "base")
    )
    if (
        selected
        != (
            *private,
            *(script.revision for script in ordinary.iterate_revisions(prefix, "base")),
        )
        or current_revision(connection) is not None
    ):
        raise CustodyUnavailable
    proof = IsolatedAncestry(connection, original, attempt, transaction, selected[::-1])
    config.attributes[ISOLATED_ANCESTRY] = proof
    command.upgrade(config, revision)
    stamps = connection.scalars(SQLITE_STAMPS).all()
    if proof.applied != len(proof.expected) or stamps != [revision]:
        raise CustodyUnavailable


def column_types_differ(
    context: MigrationContext,
    inspected_column: Column[object],
    metadata_column: Column[object],
    inspected_type: TypeEngine[object],
    metadata_type: TypeEngine[object],
) -> bool | None:
    if isinstance(metadata_type, TypeDecorator):
        effective = metadata_type.load_dialect_impl(context.dialect)
        inspected = str(inspected_type.compile(dialect=context.dialect))
        expected = str(effective.compile(dialect=context.dialect))
        return inspected.upper() != expected.upper()
    return None


def include_schema_object(
    dialect: str,
    _item: SchemaItem,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    if (
        dialect == POSTGRESQL
        and type_ == "table"
        and name in CATALOG_TABLE_NAMES
        and not reflected
        and compare_to is None
    ):
        return False
    if (
        type_ == "index"
        and not reflected
        and compare_to is None
        and (
            (name == POSTGRES_QUEUE_INDEX and dialect == SQLITE)
            or (name == SQLITE_QUEUE_INDEX and dialect == POSTGRESQL)
        )
    ):
        return False
    return not (
        dialect == POSTGRESQL
        and type_ == "index"
        and name
        in (
            GRAPH_VERSION_SCOPE_INDEX,
            INVALID_ID_INDEX,
            ORDINAL_VALID_INDEX,
            ORDINAL_INVALID_INDEX,
            SQLITE_RUN_LOCATOR_INDEX,
            SQLITE_RUN_INPUT_LOCATOR_INDEX,
            SQLITE_DEPLOYED_INDEX,
            SQLITE_OWNER_INDEX,
            SQLITE_EVENT_PAGE_INDEX,
            *(index for _, _, index in LOCATORS),
        )
        and not reflected
        and compare_to is None
    )


def schema_differences(connection: Connection) -> Sequence[str]:
    context = MigrationContext.configure(
        connection,
        opts={
            "compare_type": column_types_differ,
            "include_object": partial(include_schema_object, connection.dialect.name),
        },
    )
    return [str(difference) for difference in compare_metadata(context, metadata)]

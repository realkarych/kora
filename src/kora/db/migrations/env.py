from functools import partial
from typing import Literal

from alembic import context
from alembic.autogenerate.api import AutogenContext
from sqlalchemy import Connection

from kora.db.connection import SQLITE_ORDINARY_UPGRADE_LEASE
from kora.db.custody_schema import (
    ISOLATED_FRONTIER_REVISION,
    ISOLATED_PARTICIPANT_REVISION,
)
from kora.db.migrations.environment import (
    CONNECTION_ATTRIBUTE,
    HEAD,
    ISOLATED_ANCESTRY,
    IsolatedAncestry,
    column_types_differ,
    include_schema_object,
    sqlite_custody_checkout,
)
from kora.db.run_event_maintenance_admission import (
    POSITION_AUTHORITY,
    POSITION_TARGET,
    PREDECESSOR_REVISION,
    PositionMaintenanceRefused,
    earlier_position_target,
    position_migration_authority,
)
from kora.db.run_event_position_v1 import POSITION_REVISION
from kora.db.tables import metadata
from kora.db.types import (
    SQLITE,
    CollatedText,
    JsonDocument,
    OutcomePayloadText,
    UsdAmount,
    UtcTimestamp,
)
from kora.db.usage_source import UsageSourceText

TYPES_MODULE: str = "kora.db.types"
RENDERED_TYPES: tuple[
    type[CollatedText],
    type[JsonDocument],
    type[OutcomePayloadText],
    type[UsageSourceText],
    type[UsdAmount],
    type[UtcTimestamp],
] = (
    CollatedText,
    JsonDocument,
    OutcomePayloadText,
    UsageSourceText,
    UsdAmount,
    UtcTimestamp,
)


def render_item(
    type_: str, obj: object, autogen_context: AutogenContext
) -> str | Literal[False]:
    if type_ != "type" or not isinstance(obj, RENDERED_TYPES):
        return False
    module = (
        "kora.db.usage_source" if isinstance(obj, UsageSourceText) else TYPES_MODULE
    )
    autogen_context.imports.add(f"import {module}")
    if isinstance(obj, CollatedText):
        length = (
            f", postgresql_length={obj.postgresql_length}"
            if obj.postgresql_length is not None
            else ""
        )
        return f"{TYPES_MODULE}.CollatedText({obj.length}{length})"
    return f"{module}.{type(obj).__name__}()"


def run_migrations() -> None:
    connection: Connection = context.config.attributes[CONNECTION_ATTRIBUTE]
    proof: object = context.config.attributes.get(ISOLATED_ANCESTRY)
    if (
        connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is True
        and not connection.in_transaction()
    ):
        connection.begin()
    context.configure(
        connection=connection,
        target_metadata=metadata,
        compare_type=column_types_differ,
        include_object=partial(include_schema_object, connection.dialect.name),
        render_item=render_item,
        transaction_per_migration=connection.dialect.name == "postgresql",
        on_version_apply=proof.observe if isinstance(proof, IsolatedAncestry) else None,
    )
    destination: object = context.get_context().opts.get("destination_rev")
    private_destination = destination in (
        ISOLATED_FRONTIER_REVISION,
        ISOLATED_PARTICIPANT_REVISION,
    )
    if proof is not None or private_destination or sqlite_custody_checkout(connection):
        if (
            not isinstance(proof, IsolatedAncestry)
            or not private_destination
            or proof.expected[-1:] != (destination,)
            or POSITION_AUTHORITY in connection.info
            or context.is_offline_mode()
        ):
            raise PositionMaintenanceRefused
        proof.require_checkout(connection)
    elif connection.dialect.name == SQLITE and destination == PREDECESSOR_REVISION:
        if (
            connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True
            or connection.info.get(POSITION_TARGET) != PREDECESSOR_REVISION
        ):
            raise PositionMaintenanceRefused
    elif destination is not None and not (
        isinstance(destination, str) and earlier_position_target(destination)
    ):
        if context.is_offline_mode() or not (
            destination == POSITION_REVISION
            or destination == HEAD
            and context.script.get_heads() == [POSITION_REVISION]
        ):
            raise PositionMaintenanceRefused
        position_migration_authority(connection)
    with context.begin_transaction():
        context.run_migrations()


run_migrations()

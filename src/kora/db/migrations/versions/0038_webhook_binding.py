from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.graph_default_schema import graph_default_matches
from kora.db.graph_default_v1 import GRAPH_DEFAULT_REVISION
from kora.db.types import POSTGRESQL, SQLITE
from kora.db.webhook_binding_schema import webhook_binding_available
from kora.db.webhook_binding_v1 import (
    WEBHOOK_BINDING_REVISION,
    WEBHOOK_NAME_INDEX,
    webhook_name_column,
)

revision: str = WEBHOOK_BINDING_REVISION
down_revision: str | None = GRAPH_DEFAULT_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported webhook binding migration backend")
    if not graph_default_matches(connection) or not webhook_binding_available(
        connection, previous=True
    ):
        raise RuntimeError("incompatible webhook binding predecessor")
    op.add_column("trigger_binding", webhook_name_column())
    op.create_index(
        WEBHOOK_NAME_INDEX, "trigger_binding", ["graph_id", "webhook_name"], unique=True
    )
    if not webhook_binding_available(connection):
        raise RuntimeError("incompatible webhook binding schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade webhook bindings")

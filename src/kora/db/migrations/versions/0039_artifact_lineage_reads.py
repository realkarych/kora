from collections.abc import Sequence

from alembic import op

from kora.db.artifact_reads_schema import artifact_reads_available
from kora.db.artifact_reads_v1 import (
    ARTIFACT_READS_INDEXES,
    ARTIFACT_READS_REVISION,
)
from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.types import POSTGRESQL, SQLITE
from kora.db.webhook_binding_schema import webhook_binding_available
from kora.db.webhook_binding_v1 import WEBHOOK_BINDING_REVISION

revision: str = ARTIFACT_READS_REVISION
down_revision: str | None = WEBHOOK_BINDING_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported artifact reads migration backend")
    if not webhook_binding_available(connection) or not artifact_reads_available(
        connection, previous=True
    ):
        raise RuntimeError("incompatible artifact reads predecessor")
    for name, table_name, columns in ARTIFACT_READS_INDEXES:
        op.create_index(name, table_name, list(columns), unique=False)
    if not artifact_reads_available(connection):
        raise RuntimeError("incompatible artifact reads schema")


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name not in (SQLITE, POSTGRESQL):
        raise RuntimeError("unsupported artifact reads migration backend")
    if not artifact_reads_available(connection):
        raise RuntimeError("incompatible artifact reads schema")
    for name, table_name, _ in reversed(ARTIFACT_READS_INDEXES):
        op.drop_index(name, table_name=table_name)
    if not artifact_reads_available(connection, previous=True):
        raise RuntimeError("incompatible artifact reads predecessor")

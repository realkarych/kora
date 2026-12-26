from collections.abc import Sequence

from alembic import op

from kora.db.attempt_traces_v1 import ATTEMPT_TRACES_REVISION, attempt_trace_elements
from kora.db.connection import (
    MIGRATION_LEASE,
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.experiments_v1 import EXPERIMENTS_REVISION
from kora.db.team_authorization_schema import (
    attempt_traces_available,
    evaluations_available,
    experiments_available,
    protection_available,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = ATTEMPT_TRACES_REVISION
down_revision: str | None = EXPERIMENTS_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name == POSTGRESQL:
        if connection.info.get(MIGRATION_LEASE) is not True:
            raise RuntimeError(
                "PostgreSQL upgrades require a dedicated migration lease"
            )
    else:
        raise RuntimeError("unsupported attempt trace migration backend")
    if (
        not protection_available(connection)
        or not evaluations_available(connection)
        or not experiments_available(connection)
        or not attempt_traces_available(connection, previous=True)
    ):
        raise RuntimeError("incompatible attempt trace predecessor")
    op.create_table("attempt_trace", *attempt_trace_elements())
    if not attempt_traces_available(connection):
        raise RuntimeError("incompatible attempt trace schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade attempt traces")

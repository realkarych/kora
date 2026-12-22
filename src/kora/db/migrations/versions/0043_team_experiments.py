from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.evaluations_v1 import EVALUATIONS_REVISION
from kora.db.experiments_v1 import EXPERIMENTS_REVISION, TABLES
from kora.db.team_authorization_schema import (
    evaluations_available,
    experiments_available,
    protection_available,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = EXPERIMENTS_REVISION
down_revision: str | None = EVALUATIONS_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported experiment migration backend")
    if not protection_available(connection) or not evaluations_available(connection):
        raise RuntimeError("incompatible experiment predecessor")
    for name, elements in TABLES:
        op.create_table(name, *elements())
    if not experiments_available(connection):
        raise RuntimeError("incompatible experiment schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade team experiments")

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.evaluations_v1 import (
    EVALUATIONS_REVISION,
    RELEASE_FILTER,
    RELEASE_INDEX,
    TABLES,
)
from kora.db.protection_v1 import PROTECTION_REVISION
from kora.db.team_authorization_schema import (
    evaluations_available,
    protection_available,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = EVALUATIONS_REVISION
down_revision: str | None = PROTECTION_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported evaluation migration backend")
    if not protection_available(connection):
        raise RuntimeError("incompatible evaluation predecessor")
    op.create_index(
        RELEASE_INDEX,
        "graph_version",
        ["graph_id", "number", "id"],
        sqlite_where=text(RELEASE_FILTER),
        postgresql_where=text(RELEASE_FILTER),
    )
    for name, elements in TABLES:
        op.create_table(name, *elements())
    if not evaluations_available(connection):
        raise RuntimeError("incompatible evaluation schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade team evaluations")

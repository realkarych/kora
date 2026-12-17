from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.team_authorization_v1 import (
    TABLES,
    TEAM_AUTHORIZATION_REVISION,
    TEAM_OWNER_INDEX,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = TEAM_AUTHORIZATION_REVISION
down_revision: str | None = FIRST_CLAIM_CATALOG_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported team authorization migration backend")
    for name, elements in TABLES:
        op.create_table(name, *elements())
    op.create_index(TEAM_OWNER_INDEX, "team_token", ["owner_id"])


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade team authorization")

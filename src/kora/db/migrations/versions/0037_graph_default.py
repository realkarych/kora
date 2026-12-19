from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.graph_default_v1 import GRAPH_DEFAULT_REVISION, graph_default_elements
from kora.db.team_authorization_v1 import TEAM_AUTHORIZATION_REVISION
from kora.db.types import POSTGRESQL, SQLITE

revision: str = GRAPH_DEFAULT_REVISION
down_revision: str | None = TEAM_AUTHORIZATION_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported graph default migration backend")
    op.create_table("graph_default", *graph_default_elements())


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade graph defaults")

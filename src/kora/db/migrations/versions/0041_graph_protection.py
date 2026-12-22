from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.protection_v1 import (
    PROTECTION_REVISION,
    candidate_elements,
    protection_elements,
)
from kora.db.run_list_schema import run_list_available
from kora.db.run_list_v1 import RUN_LIST_REVISION
from kora.db.team_authorization_schema import protection_available
from kora.db.types import POSTGRESQL, SQLITE

revision: str = PROTECTION_REVISION
down_revision: str | None = RUN_LIST_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported graph protection migration backend")
    if not run_list_available(connection):
        raise RuntimeError("incompatible graph protection predecessor")
    op.create_table("graph_protection", *protection_elements())
    op.create_table("release_candidate", *candidate_elements())
    if not protection_available(connection):
        raise RuntimeError("incompatible graph protection schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade graph protection")

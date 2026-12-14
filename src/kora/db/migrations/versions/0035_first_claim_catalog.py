from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION, TABLES
from kora.db.run_event_page_v1 import RUN_EVENT_REVISION
from kora.db.types import POSTGRESQL, SQLITE

revision: str = FIRST_CLAIM_CATALOG_REVISION
down_revision: str | None = RUN_EVENT_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    dialect = connection.dialect.name
    if dialect == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
        for name, elements in TABLES:
            op.create_table(name, *elements(), sqlite_with_rowid=False)
    elif dialect != POSTGRESQL:
        raise RuntimeError("unsupported first-Claim catalog migration backend")


def downgrade() -> None:
    raise RuntimeError(
        "restore a compatible backup to downgrade the first-Claim catalog"
    )

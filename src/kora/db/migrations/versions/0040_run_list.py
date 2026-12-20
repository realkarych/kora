from collections.abc import Sequence

from alembic import op

from kora.db.artifact_reads_schema import artifact_reads_available
from kora.db.artifact_reads_v1 import ARTIFACT_READS_REVISION
from kora.db.connection import (
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.run_list_schema import run_list_available
from kora.db.run_list_v1 import RUN_LIST_COLUMNS, RUN_LIST_INDEX, RUN_LIST_REVISION
from kora.db.types import POSTGRESQL, SQLITE

revision: str = RUN_LIST_REVISION
down_revision: str | None = ARTIFACT_READS_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == SQLITE:
        if connection.info.get(SQLITE_ORDINARY_UPGRADE_LEASE) is not True:
            raise SqliteOrdinaryUpgradeRefused
    elif connection.dialect.name != POSTGRESQL:
        raise RuntimeError("unsupported run list migration backend")
    if not artifact_reads_available(connection) or not run_list_available(
        connection, previous=True
    ):
        raise RuntimeError("incompatible run list predecessor")
    op.create_index(RUN_LIST_INDEX, "run", list(RUN_LIST_COLUMNS), unique=False)
    if not run_list_available(connection):
        raise RuntimeError("incompatible run list schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade run lists")

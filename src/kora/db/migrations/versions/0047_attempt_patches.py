from collections.abc import Sequence

from alembic import op

from kora.db.attempt_patches_v1 import (
    ATTEMPT_PATCHES_REVISION,
    DUE_COLUMNS,
    DUE_INDEX,
    attempt_patch_elements,
    attempt_patch_payload_elements,
)
from kora.db.connection import (
    MIGRATION_LEASE,
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.judge_preferences_v1 import JUDGE_PREFERENCES_REVISION
from kora.db.team_authorization_schema import (
    attempt_patches_available,
    attempt_traces_available,
    evaluations_available,
    experiments_available,
    judge_preferences_available,
    protection_available,
    run_reviews_available,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = ATTEMPT_PATCHES_REVISION
down_revision: str | None = JUDGE_PREFERENCES_REVISION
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
        raise RuntimeError("unsupported attempt patch migration backend")
    if (
        not protection_available(connection)
        or not evaluations_available(connection)
        or not experiments_available(connection)
        or not attempt_traces_available(connection)
        or not run_reviews_available(connection)
        or not judge_preferences_available(connection)
        or not attempt_patches_available(connection, previous=True)
    ):
        raise RuntimeError("incompatible attempt patch predecessor")
    op.create_table("attempt_patch", *attempt_patch_elements())
    op.create_index(DUE_INDEX, "attempt_patch", list(DUE_COLUMNS))
    op.create_table("attempt_patch_payload", *attempt_patch_payload_elements())
    if not attempt_patches_available(connection):
        raise RuntimeError("incompatible attempt patch schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade attempt patches")

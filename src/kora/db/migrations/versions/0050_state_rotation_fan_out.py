from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    MIGRATION_LEASE,
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.personal_publication_v1 import PERSONAL_PUBLICATION_REVISION
from kora.db.state_rotation_v1 import STATE_ROTATION_REVISION, TABLES
from kora.db.team_authorization_schema import (
    attempt_patches_available,
    attempt_traces_available,
    evaluations_available,
    experiments_available,
    judge_preferences_available,
    personal_publication_available,
    protection_available,
    run_reviews_available,
    run_revisions_available,
    state_rotation_available,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = STATE_ROTATION_REVISION
down_revision: str | None = PERSONAL_PUBLICATION_REVISION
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
        raise RuntimeError("unsupported state rotation migration backend")
    if (
        not protection_available(connection)
        or not evaluations_available(connection)
        or not experiments_available(connection)
        or not attempt_traces_available(connection)
        or not run_reviews_available(connection)
        or not judge_preferences_available(connection)
        or not attempt_patches_available(connection)
        or not run_revisions_available(connection)
        or not personal_publication_available(connection)
        or not state_rotation_available(connection, previous=True)
    ):
        raise RuntimeError("incompatible state rotation predecessor")
    for name, elements in TABLES:
        op.create_table(name, *elements())
    if not state_rotation_available(connection):
        raise RuntimeError("incompatible state rotation schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade state rotation")

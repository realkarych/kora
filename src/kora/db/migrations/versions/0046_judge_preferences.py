from collections.abc import Sequence

from alembic import op

from kora.db.connection import (
    MIGRATION_LEASE,
    SQLITE_ORDINARY_UPGRADE_LEASE,
    SqliteOrdinaryUpgradeRefused,
)
from kora.db.judge_preferences_v1 import (
    JUDGE_PREFERENCES_REVISION,
    judge_preference_elements,
)
from kora.db.run_reviews_v1 import RUN_REVIEWS_REVISION
from kora.db.team_authorization_schema import (
    attempt_traces_available,
    evaluations_available,
    experiments_available,
    judge_preferences_available,
    protection_available,
    run_reviews_available,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = JUDGE_PREFERENCES_REVISION
down_revision: str | None = RUN_REVIEWS_REVISION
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
        raise RuntimeError("unsupported judge preference migration backend")
    if (
        not protection_available(connection)
        or not evaluations_available(connection)
        or not experiments_available(connection)
        or not attempt_traces_available(connection)
        or not run_reviews_available(connection)
        or not judge_preferences_available(connection, previous=True)
    ):
        raise RuntimeError("incompatible judge preference predecessor")
    op.create_table("judge_preference", *judge_preference_elements())
    if not judge_preferences_available(connection):
        raise RuntimeError("incompatible judge preference schema")


def downgrade() -> None:
    raise RuntimeError("restore a compatible backup to downgrade judge preferences")

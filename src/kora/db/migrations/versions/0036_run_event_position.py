from collections.abc import Sequence

from alembic import op
from sqlalchemy import insert

from kora.db.first_claim_catalog_v1 import FIRST_CLAIM_CATALOG_REVISION
from kora.db.run_event_maintenance_admission import (
    PositionMaintenanceRefused,
    position_migration_authority,
    predecessor_shape,
)
from kora.db.run_event_position_v1 import (
    POSITION_REVISION,
    POSITION_TABLE,
    POSITION_TRANSITION,
    RUN_POSITION_STATE,
    position_elements,
    position_state_elements,
    position_transition_elements,
)
from kora.db.types import POSTGRESQL, SQLITE

revision: str = POSITION_REVISION
down_revision: str | None = FIRST_CLAIM_CATALOG_REVISION
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    authority = position_migration_authority(connection)
    dialect = connection.dialect.name
    if dialect not in (POSTGRESQL, SQLITE):
        raise RuntimeError("unsupported run-event position migration backend")
    if not predecessor_shape(connection, pristine=True):
        raise PositionMaintenanceRefused
    op.create_table(POSITION_TABLE, *position_elements(dialect))
    op.create_table(RUN_POSITION_STATE, *position_state_elements(dialect))
    transition = op.create_table(POSITION_TRANSITION, *position_transition_elements())
    operation, proof = (None, None) if authority is None else authority
    connection.execute(
        insert(transition).values(
            id=1, operation=operation, proof=proof, ready=authority is None
        )
    ).close()


def downgrade() -> None:
    raise RuntimeError("restore the matching backup to downgrade event positions")

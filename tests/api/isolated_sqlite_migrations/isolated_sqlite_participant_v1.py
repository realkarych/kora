from alembic import op

from kora.db.custody_schema import (
    CONTENT_ISSUER,
    ISOLATED_FRONTIER_REVISION,
    ISOLATED_PARTICIPANT_REVISION,
)
from kora.db.types import SQLITE

revision: str = ISOLATED_PARTICIPANT_REVISION
down_revision: str = ISOLATED_FRONTIER_REVISION


def upgrade() -> None:
    if op.get_bind().dialect.name != SQLITE:
        raise RuntimeError("The isolated custody participant requires SQLite.")
    op.execute(CONTENT_ISSUER.create)
    op.create_index(
        "uq_content_issuer_slot",
        CONTENT_ISSUER.name,
        ["journal_id", "generation", "issuer_sequence"],
        unique=True,
    )


def downgrade() -> None:
    raise RuntimeError("The isolated custody participant has no downgrade.")

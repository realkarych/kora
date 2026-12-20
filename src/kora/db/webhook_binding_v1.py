from sqlalchemy import Column

from kora.db.types import collated_text

WEBHOOK_BINDING_REVISION = "webhook_binding_0038"
WEBHOOK_NAME_INDEX = "ix_trigger_binding_webhook_name"


def webhook_name_column() -> Column[str]:
    return Column("webhook_name", collated_text(64), nullable=True)

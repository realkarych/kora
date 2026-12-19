import os
from pathlib import Path

from kora.api.serving import ServingFailure, ServingRefusal
from kora.api.webhook_auth import WebhookKey
from kora.db.identifiers import is_identifier
from kora.plugins.secrets.file import open_directory, read_file
from kora.protocols.secret_value import SecretScope, SecretValue


def webhook_keys(directory: Path | None) -> WebhookKey | None:
    if directory is None:
        return None
    if not directory.is_absolute():
        raise ServingFailure(ServingRefusal.CONSOLE_CONFIGURATION)
    try:
        os.close(open_directory(str(directory)))
    except (OSError, ValueError):
        raise ServingFailure(ServingRefusal.CONSOLE_CONFIGURATION) from None

    def resolve(binding_id: str, scope: SecretScope) -> SecretValue | None:
        if not is_identifier(binding_id):
            return None
        value = read_file(str(directory), "WEBHOOK_" + binding_id)
        return scope.admit(value) if isinstance(value, str) else None

    return resolve

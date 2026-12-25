from enum import StrEnum

from pydantic import ValidationError

from kora.ir.structured_json import (
    MAX_JSON_BYTES,
    StructuredOutputValidationError,
    decode_json,
)
from kora.ir.validation_diagnosis import ValidationDiagnosis
from kora.plugins.harness.codex.app_server_messages import CompletedMessage
from kora.protocols.harness import OutputCandidate


class OutputFailure(StrEnum):
    INVALID_JSON = "output_invalid_json"
    IDENTITY_MISMATCH = "output_identity_mismatch"
    TEXT_LIMIT = "output_text_limit"


class OutputRefused(Exception):
    def __init__(
        self, reason: OutputFailure, diagnosis: ValidationDiagnosis | None = None
    ) -> None:
        self.diagnosis = diagnosis
        self.reason = reason
        super().__init__(reason.value)


def final_message_candidate(
    message: CompletedMessage, *, thread_id: str, turn_id: str
) -> OutputCandidate:
    if message.thread_id != thread_id or message.turn_id != turn_id:
        raise OutputRefused(OutputFailure.IDENTITY_MISMATCH)
    if len(message.text) > MAX_JSON_BYTES:
        raise OutputRefused(OutputFailure.TEXT_LIMIT)
    try:
        payload = message.text.encode("utf-8")
    except UnicodeEncodeError:
        raise OutputRefused(OutputFailure.INVALID_JSON) from None
    if len(payload) > MAX_JSON_BYTES:
        raise OutputRefused(OutputFailure.TEXT_LIMIT)
    try:
        value = decode_json(payload)
        return OutputCandidate(source="result_text", value=value)
    except StructuredOutputValidationError as error:
        raise OutputRefused(OutputFailure.INVALID_JSON, error.diagnosis) from None
    except ValidationError:
        raise OutputRefused(OutputFailure.INVALID_JSON) from None

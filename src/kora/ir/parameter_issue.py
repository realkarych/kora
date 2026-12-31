from dataclasses import dataclass, field
from enum import StrEnum

from kora.ir.validation_diagnosis import ValidationDiagnosis

MAX_EXPECTED_LENGTH = 128


class ParameterRule(StrEnum):
    SCHEMA = "schema"
    TYPE = "type"
    REQUIRED = "required"
    ADDITIONAL_PROPERTIES = "additionalProperties"
    MIN_PROPERTIES = "minProperties"
    MAX_PROPERTIES = "maxProperties"
    MIN_ITEMS = "minItems"
    MAX_ITEMS = "maxItems"
    UNIQUE_ITEMS = "uniqueItems"
    MIN_LENGTH = "minLength"
    MAX_LENGTH = "maxLength"
    MINIMUM = "minimum"
    MAXIMUM = "maximum"
    EXCLUSIVE_MINIMUM = "exclusiveMinimum"
    EXCLUSIVE_MAXIMUM = "exclusiveMaximum"
    MULTIPLE_OF = "multipleOf"
    ENUM = "enum"
    CONST = "const"
    ANY_OF = "anyOf"
    ONE_OF = "oneOf"
    INVALID_ID = "invalid_id"
    DUPLICATE_MESSAGE_ID = "duplicate_message_id"
    DUPLICATE_ITEM_ID = "duplicate_item_id"
    INVALID_TEXT = "invalid_text"
    BYTE_LIMIT = "byte_limit"
    NUMBER_PRECISION = "number_precision"
    NUMBER_RANGE = "number_range"
    INVALID_CURSOR = "invalid_cursor"
    INVALID_LIMIT = "invalid_limit"
    INVALID_TIMESTAMP = "invalid_timestamp"
    INVALID_INTERVAL = "invalid_interval"
    UNSUPPORTED_OPTION = "unsupported_option"
    INVALID_CRON = "invalid_cron"
    INVALID_TIMEZONE = "invalid_timezone"


@dataclass(frozen=True, slots=True)
class ParameterIssue:
    field_path: str
    rule: ParameterRule
    expected: str | None = None
    diagnosis: ValidationDiagnosis | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.expected is not None and (
            not 1 <= len(self.expected) <= MAX_EXPECTED_LENGTH
            or not self.expected.isascii()
            or not self.expected.isprintable()
        ):
            raise ValueError("Invalid parameter expectation")

from dataclasses import dataclass
from enum import StrEnum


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


@dataclass(frozen=True, slots=True)
class ParameterIssue:
    field_path: str
    rule: ParameterRule

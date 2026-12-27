from enum import StrEnum

from pydantic import StrictBool

from kora.models.errors import ValidationResult, WireRecord
from kora.models.graphs import Sha256Hex


class AccountStatus(StrEnum):
    NOT_REQUIRED = "not_required"
    REQUIRES_PUBLICATION = "requires_publication"
    ENABLED = "enabled"
    UNAVAILABLE = "unavailable"


class ExecutorEvidence(StrEnum):
    PERSONAL_UNVERIFIED = "personal_unverified"
    UNBOUND = "unbound"
    INACTIVE = "inactive"
    MISMATCH = "mismatch"
    UNSUPPORTED_POLICY = "unsupported_policy"
    AUTHORITY_UNAVAILABLE = "authority_unavailable"
    NOT_REGISTERED = "not_registered"
    RECORDED_ONLY = "recorded_only"
    REGISTRATION_ONLY = "registration_only"


class PreflightResponse(WireRecord):
    installation: ValidationResult
    ir_digest: Sha256Hex
    operator: StrictBool
    account: AccountStatus
    executor: ExecutorEvidence

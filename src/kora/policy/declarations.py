from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from kora.ir.personal_dag import DEFAULT_RETRY


@dataclass(frozen=True, slots=True)
class Config:
    """Base for Kora's built-in declarations. Use a concrete class in graph.py.

    Pass the constructor directly at the point of use. Kora reads literal
    arguments and references without importing the file or running Python.
    """


class RetryOn(Enum):
    """Failures eligible for a step retry.

    ARTIFACT_INVALID covers output validation errors. ATTEMPT_FAILED covers
    unsuccessful attempts, TIMEOUT a time limit and HARNESS_ERROR a runner
    failure. Add COMMAND_FAILED explicitly to retry a failed built-in operation.
    """

    ATTEMPT_FAILED = "attempt_failed"
    ARTIFACT_INVALID = "artifact_invalid"
    TIMEOUT = "timeout"
    HARNESS_ERROR = "harness_error"
    COMMAND_FAILED = "command_failed"


class TriggerRule(Enum):
    """Readiness rule for a personal step after its predecessors finish.

    ALL_SUCCESS requires every input. Use NONE_FAILED_MIN_ONE_SUCCESS or
    ONE_SUCCESS with optional branch inputs. A failed producer blocks the join.
    """

    ALL_SUCCESS = "all_success"
    NONE_FAILED_MIN_ONE_SUCCESS = "none_failed_min_one_success"
    ONE_SUCCESS = "one_success"


def _default_retry_on() -> list[RetryOn]:
    return [RetryOn(error.value) for error in DEFAULT_RETRY]


@dataclass(frozen=True, slots=True, kw_only=True)
class Retry(Config):
    """Repeat a failed personal agent or built-in operation with the same inputs.

    max_attempts includes the first attempt and must be 1, 2 or 3. By default,
    Retry(max_attempts=2) allows one retry for RetryOn.ATTEMPT_FAILED,
    RetryOn.ARTIFACT_INVALID, RetryOn.TIMEOUT or RetryOn.HARNESS_ERROR.
    Supply retry_on to replace that list, e.g. [RetryOn.ARTIFACT_INVALID].
    Add RetryOn.COMMAND_FAILED explicitly for a failed command. A provider limit,
    cancellation or a schema-valid wrong answer never triggers a retry.
    """

    max_attempts: Literal[1, 2, 3]
    retry_on: list[RetryOn] = field(default_factory=_default_retry_on)

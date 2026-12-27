from enum import Enum
from typing import Final


class Runtime(Enum):
    """Runtime for an authored graph. Use LOCAL on the graph decorator."""

    LOCAL = "local"


class Vcs(Enum):
    """Version control provider for a graph that checks out a revision."""

    GIT = "git"


class Harness(Enum):
    """Agent runner. Match CODEX, PI or CLAUDE to the personal service.

    Use CLAUDE for a Git approval graph. The harness is pinned at deployment.
    """

    CODEX = "codex"
    PI = "pi"
    CLAUDE = "claude"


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


class MergeMode(Enum):
    """How to combine arrays in the declared order of their input ports.

    CONCAT keeps repeats unless dedup_by is set. UNION keeps first occurrences
    and INTERSECT keeps values found in every input array.
    """

    CONCAT = "concat"
    UNION = "union"
    INTERSECT = "intersect"


class ApprovalChannel(Enum):
    """Where to request Git approval. Candidate selection requires VCS."""

    CLI = "cli"
    VCS = "vcs"


class ApprovalTarget(Enum):
    """Which change an approval covers.

    Use CHANGE for a single verified commit or WINNER_CHANGE for the
    change selected after benchmarking multiple candidates.
    """

    CHANGE = "inputs.change"
    WINNER_CHANGE = "inputs.winner.change"


class OnExpiry(Enum):
    """Action when the approval timeout elapses. FAIL stops the step."""

    FAIL = "fail"


class CheckRule(Enum):
    """Evidence check for a recorded team review of a quoted answer."""

    QUOTE_IN_INPUT = "quote_in_input.v1"


class JsonType(Enum):
    """A JSON Schema value type for Schema, including INTEGER and NUMBER."""

    OBJECT = "object"
    ARRAY = "array"
    STRING = "string"
    NUMBER = "number"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    NULL = "null"


class RunParameters:
    """Use PARAMS for the whole run input or select(PARAMS, "title") for one field."""


class FailedAttempt:
    """Use FAIL_ATTEMPT as a subgraph branch target to reject the iteration."""


PARAMS: Final = RunParameters()
FAIL_ATTEMPT: Final = FailedAttempt()


CHOICE_NAMES = frozenset(
    enum.__name__
    for enum in (
        Runtime,
        Vcs,
        Harness,
        RetryOn,
        TriggerRule,
        MergeMode,
        ApprovalChannel,
        ApprovalTarget,
        OnExpiry,
        CheckRule,
        JsonType,
    )
)

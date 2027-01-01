from enum import Enum
from typing import Final

from kora.harness import Harness
from kora.policy import RetryOn, TriggerRule


class Runtime(Enum):
    """Runtime for an authored graph. Use LOCAL on the graph decorator."""

    LOCAL = "local"


class Vcs(Enum):
    """Version control provider for a graph that checks out a revision."""

    GIT = "git"


class MediaMode(Enum):
    """Choose sampled local frames or explicitly authorize a native video provider."""

    FRAMES = "frames"
    NATIVE = "native"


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
        MediaMode,
        MergeMode,
        ApprovalChannel,
        ApprovalTarget,
        OnExpiry,
        CheckRule,
        JsonType,
    )
)

from typing import Final

from kora.client.errors import ApiError as ApiError
from kora.client.errors import ClientError as ClientError
from kora.client.errors import Failure as Failure
from kora.client.errors import Outcome as Outcome
from kora.client.transport import DownloadedRunPatch as DownloadedRunPatch
from kora.client.transport import KoraClient as KoraClient
from kora.client.transport import SavedRunPatches as SavedRunPatches
from kora.models.artifacts import LineageDirection as LineageDirection
from kora.models.attempt_trace import TraceView as TraceView
from kora.models.run_list import RunStatus as RunStatus
from kora.protocols.inbox import BoundApprovalFilter as BoundApprovalFilter


class RunStatuses:
    """Named values for `list_runs(status=...)`. Omit the filter for all runs."""

    PENDING: Final = "pending"
    RUNNING: Final = "running"
    SUCCEEDED: Final = "succeeded"
    FAILED: Final = "failed"
    CANCELLED: Final = "cancelled"


class TraceViews:
    """Named values for `attempt_trace(view=...)`. The default is `OUTLINE`."""

    OUTLINE: Final = "outline"
    PROMPT: Final = "prompt"
    VALIDATION: Final = "validation"
    RAW_OUTPUT: Final = "raw_output"
    TURNS: Final = "turns"


class BoundApprovalFilters:
    """Named values for `list_bound_inbox(status=...)`. The default is `PENDING`."""

    PENDING: Final = "pending"
    APPROVED: Final = "approved"
    REJECTED: Final = "rejected"
    EXPIRED: Final = "expired"
    INVALIDATED: Final = "invalidated"
    ALL: Final = "all"


class LineageDirections:
    """Named values for the required `get_artifact_lineage(direction=...)` filter."""

    UPSTREAM: Final = "upstream"
    DOWNSTREAM: Final = "downstream"

from typing import Annotated

from pydantic import Field, StrictBool, StrictInt

from kora.models.errors import WireRecord

PRUNE_PATH = "/api/v1/worktrees/prune"


class PruneRequest(WireRecord):
    dry_run: StrictBool = False
    older_than_seconds: Annotated[StrictInt, Field(ge=0, le=2147483647)] = 0


class PruneResponse(WireRecord):
    dry_run: StrictBool
    worktrees: Annotated[StrictInt, Field(ge=0)]

from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, StrictStr

from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Instant, Sha256

Key = Annotated[StrictStr, Field(pattern=r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")]
Step = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class InboxItem(BoundaryModel):
    version: Literal[1]
    id: Key
    run_id: Annotated[StrictStr, Field(pattern=r"^run_[0-7][0-9A-HJKMNP-TV-Z]{25}$")]
    graph: Step
    graph_version_id: Annotated[
        StrictStr, Field(pattern=r"^gv_[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    ]
    step: Step
    question: Annotated[StrictStr, Field(min_length=1, max_length=512)]
    deadline: Instant
    agent: Step
    attempt_id: Key
    result_id: Key
    session_id: Key
    result_digest: Sha256
    session_digest: Sha256
    schema_digest: Sha256
    source_digest: Sha256
    graph_digest: Sha256
    cost_digest: Sha256

    def revision(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class InboxAnswer(BoundaryModel):
    revision: Sha256
    decision: Literal["approve", "reject"]
    comments: Annotated[StrictStr, Field(max_length=2048, pattern=r"^[^\x00]*$")] = ""

from dataclasses import dataclass

from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.deadlines import ExecutionDeadline
from kora.protocols.harness import AgentExecution, SessionInputs, SessionSpec
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding


class FirstAgentMismatch(ValueError):
    def __init__(self) -> None:
        super().__init__("the first agent inputs do not match")


@dataclass(frozen=True, slots=True, repr=False)
class FirstAgentInputs:
    request: bytes
    request_digest: str
    run_id: str
    grant: GrantBinding
    history: GrantHistorySnapshot
    deadline: ExecutionDeadline | None
    execution: AgentExecution
    session: SessionInputs
    template: str
    stall_after_us: str

    def config(self) -> JsonObject:
        return {
            "harness": self.execution.harness,
            "prompt": self.template,
            "workspace": {"repo": "local"},
        }

    def check_spec(self, spec: SessionSpec) -> None:
        if (
            spec.harness != "fake"
            or spec.adapter_version != "fake-1"
            or spec.prompt != self.session.prompt
            or spec.price_table_id != self.session.price_table_id
            or spec.options
            or spec.files
            or spec.resume_handle is not None
            or canonical_bytes(spec.price_table)
            != canonical_bytes(
                parse_json_object(self.session.price_table.model_dump(mode="json"))
            )
        ):
            raise FirstAgentMismatch()

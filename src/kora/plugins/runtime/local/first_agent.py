from kora.plugins.runtime.local.runtime import LocalRuntime
from kora.protocols.common import ProtocolContext
from kora.protocols.first_agent import FirstAgentInputs
from kora.runner.registry import LifecycleHead, Unsubmitted, model_bytes, refusal


async def check_first_agent_intake(
    runtime: LocalRuntime, inputs: FirstAgentInputs, ctx: ProtocolContext
) -> None:
    history = inputs.history
    if (
        ctx.run_id != inputs.run_id
        or ctx.attempt_id != history.attempt_id
        or ctx.deadline != inputs.deadline
        or ctx.request_digest != inputs.request_digest
    ):
        raise refusal("workload_conflict")
    key = runtime.key(history.attempt_id, ctx)

    def check(head: LifecycleHead | None) -> None:
        runtime.singleton(key, inputs.grant, history, ctx)
        first, record, _, closure = runtime.checked_first(key, ctx, head)
        if (
            not isinstance(first.entry, Unsubmitted)
            or first.entry.gate_closed
            or closure is not None
            or record.snapshot != history
            or model_bytes(record.grant) != model_bytes(inputs.grant)
        ):
            raise refusal("workload_conflict")

    await runtime.locked_head(key, ctx, check)

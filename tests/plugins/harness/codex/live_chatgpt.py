import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from kora.conformance.harness import ConformanceSink, Trace
from kora.plugins.harness.codex.chatgpt import ChatGPTTurn
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.personal import PersonalTurnError as CheckFailed
from kora.plugins.harness.codex.personal import run_personal_turn
from kora.plugins.harness.codex.personal import verified_copy as verified_copy
from kora.plugins.harness.codex.selected_startup import fields
from kora.protocols.harness import UsageEvent
from kora.runner.identity import IdentityState, NativeIdentityReader

MESSAGES = {
    "M1": "My box never arrived.",
    "M2": "I was charged twice.",
    "M3": "The package is late.",
    "M4": "Where is my delivery?",
}
CUSTOMERS = {"M1": "A", "M2": "C", "M3": "A", "M4": "B"}
EXPECTED = {"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "delivery"}


def checked_report(turn: ChatGPTTurn, sink: ConformanceSink) -> dict[str, object]:
    output = turn.result.output
    if (
        turn.result.data.subtype != "codex_completed"
        or output is None
        or output.source != "result_text"
        or output.value != EXPECTED
    ):
        raise CheckFailed("classification_failed")
    counts = turn.tokens
    if (
        counts is None
        or turn.usage_gap
        or not sink.events
        or not isinstance(sink.events[-1], UsageEvent)
        or sink.events[-1].data.billing_class != "subscription"
        or sink.events[-1].data.output_tokens != counts.output_tokens
    ):
        raise CheckFailed("usage_unconfirmed")
    return {
        "codex": CODEX_VERSION,
        "model": turn.model,
        "billing_class": "subscription",
        "tokens": {
            "native_input": counts.native_input_tokens,
            "cache_read": counts.cached_input_tokens,
            "cache_write": counts.cache_creation_tokens,
            "output": counts.output_tokens,
            "reasoning": counts.reasoning_tokens,
        },
        "messages": output.value,
        "distinct_customers": {
            topic: len(
                {
                    CUSTOMERS[key]
                    for key, value in fields(output.value).items()
                    if value == topic
                }
            )
            for topic in ("delivery", "billing")
        },
    }


async def exercise(executable: Path) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        sink = ConformanceSink(2048, Trace())
        turn = await run_personal_turn(
            executable=executable,
            prompt="Classify each message by topic. " + json.dumps(MESSAGES),
            output_schema={
                "type": "object",
                "properties": {
                    key: {"type": "string", "enum": ["delivery", "billing"]}
                    for key in MESSAGES
                },
                "required": list(MESSAGES),
                "additionalProperties": False,
            },
            deadline=loop.time() + 90,
            sink=sink,
            stop=asyncio.Event(),
        )
        return checked_report(turn, sink)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


class ShutdownUnconfirmed(CheckFailed):
    pass


def group_quiet(reader: NativeIdentityReader, pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        group = reader.group(pid)
        if group.state == IdentityState.PRESENT and all(
            member.state == IdentityState.ABSENT
            or (member.process is not None and member.process.dead)
            for _, member in group.members
        ):
            return True
        time.sleep(0.01)
    return False


def finish(
    process: subprocess.Popen[bytes], reader: NativeIdentityReader, grace: float = 5
) -> None:
    if process.returncode is not None:
        raise ShutdownUnconfirmed("leader_already_reaped")
    try:
        forced = not group_quiet(reader, process.pid, grace)
        if forced:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                if not group_quiet(reader, process.pid, 1):
                    raise
        code = process.wait(timeout=5)
        if not group_quiet(reader, process.pid, 2):
            raise ShutdownUnconfirmed("group_unresolved")
    except (OSError, subprocess.TimeoutExpired):
        raise ShutdownUnconfirmed("shutdown_unconfirmed") from None
    if forced:
        raise CheckFailed("shutdown_timeout")
    if code:
        raise CheckFailed("server_failed")


def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("Expected the path to the pinned macOS Codex executable.\n")
        return 2
    try:
        report = asyncio.run(exercise(Path(sys.argv[1]).absolute()))
    except (KeyboardInterrupt, asyncio.CancelledError):
        sys.stderr.write("cancelled\n")
        return 130
    except CheckFailed as failure:
        sys.stderr.write(str(failure) + "\n")
    except OSError:
        sys.stderr.write("codex_process_unavailable\n")
    else:
        sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

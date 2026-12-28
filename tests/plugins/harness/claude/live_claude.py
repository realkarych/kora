import asyncio
import json
import signal
import sys
from pathlib import Path

from kora.ir.json import JsonObject, parse_json_object
from kora.plugins.harness.claude.personal import run_claude_turn
from kora.plugins.harness.claude.personal_stream import (
    CLAUDE_VERSION,
    MODEL,
    ClaudeUsageSink,
)
from kora.plugins.harness.codex.personal import PersonalTurnError
from kora.plugins.harness.codex.personal_result import PersonalResultError
from kora.protocols.harness import SessionResult

if __package__ is None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from tests.plugins.harness.codex.live_chatgpt import CUSTOMERS, EXPECTED, MESSAGES

PROMPT = (
    "Classify each message by topic. Use only the supplied text. "
    "Return the classifications as structured output. " + json.dumps(MESSAGES)
)
SCHEMA: JsonObject = {
    "type": "object",
    "properties": {
        key: {"type": "string", "enum": ["delivery", "billing"]} for key in MESSAGES
    },
    "required": list(MESSAGES),
    "additionalProperties": False,
}


def checked_report(turn: SessionResult, sink: ClaudeUsageSink) -> dict[str, object]:
    output = turn.output
    if (
        turn.harness != "claude"
        or turn.installed_version != CLAUDE_VERSION
        or not turn.session_id
        or turn.stop_reason != "completed"
        or turn.error_class is not None
        or not turn.denials_complete
        or turn.denials.total
        or turn.unconfirmed_calls.total
        or turn.policy_bypass
        or output is None
        or output.source != "structured_output"
        or output.value != EXPECTED
    ):
        raise PersonalTurnError("classification_failed")
    messages = parse_json_object(output.value)
    customers = {
        topic: len(
            {CUSTOMERS[key] for key, value in messages.items() if value == topic}
        )
        for topic in ("delivery", "billing")
    }
    if customers != {"delivery": 2, "billing": 1}:
        raise PersonalTurnError("customer_count_failed")
    coverage = turn.usage_coverage
    if (
        turn.billing_class != "subscription"
        or len(turn.usage) != 1
        or turn.usage != sink.ledger.rows()
        or coverage != sink.ledger.coverage(result_seen=True)
        or coverage.observation_gap
        or coverage.attribution_gap
    ):
        raise PersonalTurnError("usage_unconfirmed")
    (usage,) = turn.usage
    if (
        usage.billing_class != "subscription"
        or usage.model != MODEL
        or "output_tokens" not in usage.known_token_fields
        or usage.output_tokens <= 0
    ):
        raise PersonalTurnError("usage_unconfirmed")
    return {
        "claude": CLAUDE_VERSION,
        "model": usage.model,
        "billing_class": usage.billing_class,
        "tokens": {
            "native_input": usage.input_tokens,
            "cache_read": usage.cached_input_tokens,
            "cache_write": usage.cache_creation_tokens,
            "output": usage.output_tokens,
            "reasoning": usage.reasoning_tokens
            if "reasoning_tokens" in usage.known_token_fields
            else None,
        },
        "messages": messages,
        "distinct_customers": customers,
    }


async def exercise(executable: Path) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        sink = ClaudeUsageSink()
        turn = await run_claude_turn(
            executable=executable,
            prompt=PROMPT,
            output_schema=SCHEMA,
            deadline=loop.time() + 90,
            sink=sink,
            stop=asyncio.Event(),
            read_only=True,
        )
        return checked_report(turn, sink)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main(args: list[str]) -> int:
    if len(args) != 1 or args[0].startswith("-"):
        sys.stderr.write("Expected the path to the pinned macOS Claude executable.\n")
        return 2
    try:
        report = asyncio.run(exercise(Path(args[0]).absolute()))
    except (KeyboardInterrupt, asyncio.CancelledError):
        sys.stderr.write("cancelled\n")
        return 130
    except PersonalTurnError as failure:
        sys.stderr.write(str(failure) + "\n")
    except PersonalResultError:
        sys.stderr.write("classification_failed\n")
    except OSError:
        sys.stderr.write("claude_process_unavailable\n")
    else:
        sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

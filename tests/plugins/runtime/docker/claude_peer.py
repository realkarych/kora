import json

from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.claude.personal_stream import CLAUDE_VERSION, MODEL


def claude_request(prompt: str, schema: JsonObject) -> bytes:
    message: JsonObject = {
        "type": "user",
        "session_id": "",
        "parent_tool_use_id": None,
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }
    return canonical_bytes(schema) + b"\n" + canonical_bytes(message) + b"\n"


def claude_reply(fault: str = "") -> bytes:
    events: list[JsonObject] = [
        {
            "type": "system",
            "subtype": "init",
            "cwd": "/work",
            "claude_code_version": CLAUDE_VERSION,
            "model": MODEL,
            "apiKeySource": "none" if fault == "subscription" else "ANTHROPIC_API_KEY",
            "permissionMode": "dontAsk",
            "plugins": [],
            "mcp_servers": [],
            "tools": ["StructuredOutput", "Bash"]
            if fault == "tool"
            else ["StructuredOutput"],
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "id": "response",
                "model": MODEL,
                "content": [
                    {
                        "type": "tool_use",
                        "name": "StructuredOutput",
                        "id": "call",
                        "input": {"ok": True},
                    }
                ],
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 10,
                },
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "call", "content": "done"}
                ],
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "terminal_reason": "completed",
            "num_turns": 2 if fault == "extra_turn" else 1,
            "permission_denials": [],
            "result": "malformed" if fault == "malformed" else "",
            "structured_output": {"ok": True},
            "modelUsage": {
                MODEL: {
                    "inputTokens": 100,
                    "outputTokens": 10,
                    "cacheCreationInputTokens": 0,
                    "cacheReadInputTokens": 0,
                },
            },
        },
    ]
    return b"".join(
        json.dumps({"session_id": "session", **event}).encode() + b"\n"
        for event in events
    )

import sys
from datetime import UTC, datetime

from kora.ir.graph_json import ObjectReader
from kora.models.first_agent import FirstAgentInstallation, check_first_agent_request
from kora.models.worker_claims import decoded_claim
from kora.observability import LoggingSettings, configure_process
from kora.plugins.harness.fake.adapter import COMPONENT
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.vcs import WorkspaceRef
from kora.testing.first_agent import build_first_agent_spec
from kora.testing.script import FakeScript


def witness_script() -> bytes:
    return FakeScript.model_validate(
        {
            "end": "completed",
            "on_interrupt": "acknowledge",
            "steps": [
                {
                    "kind": "event",
                    "event": "turn",
                    "data": {
                        "message_id": "turn-1",
                        "truncated": False,
                        "text": "agent session persistence",
                    },
                },
                {
                    "kind": "tool_call",
                    "tool": "Read",
                    "tool_use_id": "denied-read",
                    "agent_id": None,
                    "input_shape": {"file_path": "seed.txt"},
                    "outcome": {"is_error": False, "content": "done"},
                },
                {
                    "kind": "usage",
                    "data": {
                        "observation_id": "observation-1",
                        "observation_sequence": 1,
                        "observed_at": "2026-01-01T00:00:00Z",
                        "message_id": "turn-1",
                        "agent_id": None,
                        "model": "fake-model",
                        "input_tokens": 11,
                        "cached_input_tokens": 0,
                        "cache_creation_tokens": 0,
                        "output_tokens": 7,
                        "reasoning_tokens": 0,
                        "known_token_fields": [
                            "cache_creation_tokens",
                            "cached_input_tokens",
                            "input_tokens",
                            "output_tokens",
                            "reasoning_tokens",
                        ],
                        "cache_creation_by_ttl": None,
                        "reported_usd": None,
                        "basis": "price_table",
                        "billing_class": "api_key",
                        "coverage": {
                            "version": 1,
                            "observation_id": "coverage-1",
                            "observation_sequence": 1,
                            "completeness": "complete",
                            "observed_at": "2026-01-01T00:00:00Z",
                            "attribution_gap": False,
                            "observation_gap": False,
                        },
                    },
                    "closes": True,
                },
                {
                    "kind": "output",
                    "source": "structured_output",
                    "value": {"score": 7},
                },
                {"kind": "result", "status": "success"},
            ],
        }
    ).serialise()


def main() -> None:
    stream = sys.stdin.buffer
    claim = decoded_claim(
        ObjectReader(stream.readline().decode().strip()).object()
    ).claim
    assert claim is not None
    install = FirstAgentInstallation.model_validate_json(stream.readline())
    digest = stream.readline().strip().decode()
    payload = stream.readline().removesuffix(b"\n")
    inputs = check_first_agent_request(
        claim,
        install,
        "Summarize the repository.",
        payload,
        size=len(payload),
        digest=digest,
    )
    script = witness_script()
    seed = "79690274ee6423a3293cad98ec1531f665eba12e"
    workspace = WorkspaceRef(
        attempt_id=claim.attempt_id,
        root=sys.argv[1],
        repo="local",
        commit=seed,
        base_commit=seed,
        branch="kora-attempt",
    )
    diagnostics = configure_process(
        COMPONENT, LoggingSettings(), "first-agent-builder", lambda: datetime.now(UTC)
    )
    try:
        for altered, expected in (
            (script.replace(b'"score":7', b'"score":9'), seed),
            (script, "0" * 40),
        ):
            try:
                build_first_agent_spec(
                    inputs,
                    altered,
                    workspace,
                    seed_commit=expected,
                    diagnostics=diagnostics,
                )
            except FirstAgentMismatch:
                continue
            raise AssertionError("a different script or seed was accepted")
        spec = build_first_agent_spec(
            inputs, script, workspace, seed_commit=seed, diagnostics=diagnostics
        )
        sys.stdout.buffer.write(spec.model_dump_json().encode())
    finally:
        assert diagnostics.shutdown()


if __name__ == "__main__":
    main()

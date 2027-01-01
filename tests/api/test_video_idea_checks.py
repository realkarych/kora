import json
import subprocess
import sys
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest

from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject, JsonValue
from kora.ir.personal_dag import builtin_operation
from kora.protocols.secret_value import encode_step_request

ROOT = Path(__file__).resolve().parents[2]
GRAPH_DIR = ROOT / "infra" / "graphs" / "video_ideas"
SCRIPT = GRAPH_DIR / "checked.py"
GRAPH = GRAPH_DIR / "graph.py"
CANARY = "CANARY_SECRET_7319"


def _run_module(inputs: JsonObject) -> subprocess.CompletedProcess[bytes]:
    payload = encode_step_request(inputs, "k" * 64, frozenset(), None, {})
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=payload,
        capture_output=True,
        check=False,
        timeout=10,
    )


def _proposal(
    *,
    key: JsonValue = "fast-open",
    title: JsonValue = "Open item in one click",
    problem: JsonValue = "Loading indicator stays visible for duration < 1 s.",
    example: JsonValue = "Show `kora trace` summary when latency <= 50 ms.",
    verify: JsonValue = "Confirm open completes with duration < 1 s.",
    sources: JsonValue = None,
) -> JsonObject:
    return {
        "key": key,
        "title": title,
        "problem": problem,
        "example": example,
        "verify": verify,
        "sources": ["1.1"] if sources is None else sources,
    }


def _inputs(
    *,
    files: list[JsonValue] | None = None,
    readings: list[JsonValue] | None = None,
    indices: list[JsonValue] | None = None,
    proposals: list[JsonValue] | None = None,
) -> JsonObject:
    return {
        "sources": {
            "items": (
                [
                    {"file": "demo/0.mp4"},
                    {"file": "talks/café clip [1].mp4"},
                    {"file": "demo/2.mp4"},
                    {"file": "demos/slot 3.mp4"},
                ]
                if files is None
                else files
            )
        },
        "observations": {
            "items": (
                [
                    {
                        "ideas": [
                            {
                                "observation": (
                                    "1.200000 s: Spinner flashes for duration < 1 s."
                                )
                            },
                            {
                                "observation": (
                                    "2.500000 s: Кнопка café 検索 needs one click."
                                )
                            },
                        ]
                    },
                    {
                        "ideas": [
                            {
                                "observation": (
                                    "0.000000 s: Toolbar hides filter status."
                                )
                            }
                        ]
                    },
                ]
                if readings is None
                else readings
            ),
            "indices": [1, 3] if indices is None else indices,
        },
        "proposals": {"ideas": [_proposal()] if proposals is None else proposals},
    }


def test_video_ideas_graph_compiles_and_pins_checked_script() -> None:
    expected_digest = sha256(SCRIPT.read_bytes()).hexdigest()

    compiled = compile_graph(GRAPH)

    assert isinstance(compiled, CompiledGraph), compiled
    graph_section = cast("JsonObject", compiled.document["graph"])
    nodes = cast("dict[str, JsonObject]", graph_section["nodes"])
    config = cast("JsonObject", nodes["checked"]["config"])
    op, ports, spec = builtin_operation(config)
    assert op == "evaluate"
    assert ports == ["sources", "observations", "proposals"]
    assert spec["sha256"] == expected_digest


def test_maps_after_first_and_middle_failures_preserving_cited_order_and_unicode() -> (
    None
):
    proposal = _proposal(
        key="unicode_key.v1/a-b:c",
        title="Упростить фильтр — 検索 shortcut",
        problem="Filter hides [status] when duration < 1 s on café panel.",
        example="Keep `filter` pill visible for latency <= 50 ms.",
        verify="Check filter stays visible when duration < 1 s.",
        sources=["2.1", "1.2", "1.1"],
    )
    inputs = _inputs(proposals=[proposal])

    completed = _run_module(inputs)

    assert completed.returncode == 0, completed.stderr.decode()
    assert completed.stderr == b""
    result = cast("JsonObject", json.loads(completed.stdout))
    assert result["outcome"] == "pass"
    items = cast("list[dict[str, str]]", result["items"])
    assert len(items) == 1
    issue = items[0]
    assert issue["key"] == "unicode_key.v1/a-b:c"
    assert issue["title"] == "Упростить фильтр — 検索 shortcut"
    body = issue["body"]
    assert "duration < 1 s" in body
    assert "&lt;" not in body
    expected_citations = "\n".join(
        [
            "    demos/slot%203.mp4   0.000000 s: Toolbar hides filter status.",
            "    talks/caf%C3%A9%20clip%20%5B1%5D.mp4   "
            "2.500000 s: Кнопка café 検索 needs one click.",
            "    talks/caf%C3%A9%20clip%20%5B1%5D.mp4   "
            "1.200000 s: Spinner flashes for duration < 1 s.",
        ]
    )
    assert body.endswith(f"**Observations**\n\n{expected_citations}")
    assert "demo/0.mp4" not in body
    assert "demo/2.mp4" not in body


def test_neutralizes_mentions_and_html_markup_in_supplied_observations() -> None:
    inputs = _inputs(
        files=[{"file": "talks/dir/@user clip.mp4"}],
        readings=[
            {
                "ideas": [
                    {
                        "observation": (
                            "0.500000 s: Banner shows @alice, <!-- note --> "
                            "and duration < 1 s."
                        )
                    }
                ]
            }
        ],
        indices=[0],
        proposals=[_proposal(sources=["1.1"])],
    )

    completed = _run_module(inputs)

    assert completed.returncode == 0, completed.stderr.decode()
    items = cast("list[dict[str, str]]", json.loads(completed.stdout)["items"])
    body = items[0]["body"]
    assert "@alice" not in body
    assert "<!--" not in body
    assert (
        "    talks/dir/%40user%20clip.mp4   "
        "0.500000 s: Banner shows %40alice, &lt;!-- note --> and duration < 1 s."
    ) in body


def test_duplicate_keys_keep_first_ranked_proposal() -> None:
    first = _proposal(key="shared-key", title="First ranked", sources=["1.1"])
    second = _proposal(key="shared-key", title="Second ranked", sources=["2.1"])
    third = _proposal(key="other-key", title="Third distinct", sources=["1.2"])
    inputs = _inputs(proposals=[first, second, third])

    completed = _run_module(inputs)

    assert completed.returncode == 0, completed.stderr.decode()
    result = cast("JsonObject", json.loads(completed.stdout))
    items = cast("list[dict[str, str]]", result["items"])
    assert result["outcome"] == "pass"
    assert [(item["key"], item["title"]) for item in items] == [
        ("shared-key", "First ranked"),
        ("other-key", "Third distinct"),
    ]


def test_no_proposals_yields_incomplete() -> None:
    inputs = _inputs(proposals=[])

    completed = _run_module(inputs)

    assert completed.returncode == 0, completed.stderr.decode()
    assert json.loads(completed.stdout) == {"outcome": "incomplete", "items": []}


@pytest.mark.parametrize(
    "indices",
    [
        [1, 1],
        [True, 3],
        [False, 3],
        [3, 1],
        [-1, 3],
        [1, 4],
        [1],
    ],
)
def test_rejects_malformed_indices(indices: list[JsonValue]) -> None:
    inputs = _inputs(indices=indices)

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    assert completed.stderr.decode().strip() == "Invalid video positions"


@pytest.mark.parametrize(
    "sources",
    [
        [],
        ["1.1", "1.1"],
        ["1.1", "1.2", "2.1", "2.2"],
        ["0.1"],
        ["3.1"],
        ["1.3"],
        ["1.0"],
        [1],
    ],
)
def test_rejects_invalid_observation_references(sources: list[JsonValue]) -> None:
    inputs = _inputs(proposals=[_proposal(sources=sources)])

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    assert (
        completed.stderr.decode().strip()
        == "Invalid issue key or observation reference"
    )


@pytest.mark.parametrize(
    "key",
    [
        "",
        "   ",
        "-leading-dash",
        "has space",
        "ключ",
        "a" * 129,
        f"bad\n{CANARY}",
        123,
    ],
)
def test_rejects_invalid_or_blank_keys_without_leaking_values(key: JsonValue) -> None:
    inputs = _inputs(proposals=[_proposal(key=key)])

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert CANARY not in stderr
    assert stderr.strip() == "Invalid issue key or observation reference"


@pytest.mark.parametrize(
    "observation",
    [
        f"01.000000 s: Leading zero {CANARY}.",
        f"1.2 s: Short fraction {CANARY}.",
        f"1.200000s: Missing space {CANARY}.",
        f"1.200000 s:No space after colon {CANARY}.",
        "1.200000 s:   ",
        f"-1.000000 s: Negative {CANARY}.",
        f"100000000.000000 s: Too large {CANARY}.",
        f"١.000000 s: Non-ASCII digit {CANARY}.",
        f"1.200000 s: Multiline\n{CANARY}",
        f"1.200000 s: Control\x00{CANARY}",
        f"1.200000 s: Bidi\u202e{CANARY}",
    ],
)
def test_rejects_cited_observations_with_invalid_timestamps_or_controls(
    observation: str,
) -> None:
    inputs = _inputs(
        files=[{"file": "demo/1.mp4"}],
        readings=[{"ideas": [{"observation": observation}]}],
        indices=[0],
        proposals=[_proposal(sources=["1.1"])],
    )

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert CANARY not in stderr
    assert stderr.strip() == "Invalid issue key or observation reference"


@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "   ",
        f"Line one\n{CANARY}",
        f"Carriage\r{CANARY}",
        f"Tab\t{CANARY}",
        f"Null\x00{CANARY}",
        f"Escape\x1b[31m{CANARY}",
        f"Bidi\u202e{CANARY}",
        f"Ping @alice {CANARY}",
        f"See https://example.com/{CANARY}",
        f"See http://example.com/{CANARY}",
        f"See www.example.com/{CANARY}",
        f"Click [link](https://example.com/{CANARY})",
        f"Click [link][{CANARY}]",
        f"Collapsed [ref][] {CANARY}",
        f"[ref]: /hidden/{CANARY}",
        f'[ref]: example.com "{CANARY}"',
        f"> [ref]: /hidden/{CANARY}",
        f"[^1]: {CANARY}",
        f"Email mailto:user@example.com {CANARY}",
        f"Hidden <!-- {CANARY} --> comment",
        f"Close --> {CANARY}",
        f"<script>{CANARY}</script>",
        f"<img src=x alt={CANARY}>",
        f"```python {CANARY}",
        f"~~~ {CANARY}",
        f"See demo/{CANARY}.mp4",
        f"At 1.200000 s {CANARY}",
    ],
)
def test_rejects_unsafe_or_disallowed_proposal_text(bad_text: str) -> None:
    inputs = _inputs(proposals=[_proposal(problem=bad_text)])

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert CANARY not in stderr
    assert stderr.strip() == "Expected plain issue text"


@pytest.mark.parametrize("field", ["title", "problem", "example", "verify"])
@pytest.mark.parametrize(
    "bad_text",
    [
        f"Line one\n{CANARY}",
        f"Ping @alice {CANARY}",
        f"[ref]: /hidden/{CANARY}",
        f"Hidden <!-- {CANARY} -->",
        f"Close --!> {CANARY}",
    ],
)
def test_rejects_disallowed_text_in_every_proposal_field(
    field: str, bad_text: str
) -> None:
    proposal = _proposal()
    proposal[field] = bad_text
    inputs = _inputs(proposals=[proposal])

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert CANARY not in stderr
    assert stderr.strip() == "Expected plain issue text"


@pytest.mark.parametrize(
    "bad",
    [
        _proposal(
            key="good-idea",
            title=f"Bad duplicate @alice {CANARY}",
            sources=["2.1"],
        ),
        _proposal(
            key="second-idea",
            problem=f"[ref]: /hidden/{CANARY}",
            sources=["2.1"],
        ),
    ],
)
def test_bad_later_proposal_fails_whole_run_with_no_output_or_leak(
    bad: JsonObject,
) -> None:
    good = _proposal(key="good-idea", title="Valid first idea", sources=["1.1"])
    inputs = _inputs(proposals=[good, deepcopy(bad)])

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert CANARY not in stderr
    assert stderr.strip() == "Expected plain issue text"


@pytest.mark.parametrize(
    "bad_path",
    ["", f"/abs/{CANARY}.mp4", f"../{CANARY}.mp4", f"a\n{CANARY}.mp4"],
)
def test_rejects_invalid_video_paths_without_leaks(bad_path: str) -> None:
    inputs = _inputs(
        files=[{"file": bad_path}],
        readings=[{"ideas": [{"observation": "0.000000 s: Valid."}]}],
        indices=[0],
        proposals=[_proposal(sources=["1.1"])],
    )

    completed = _run_module(inputs)

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert CANARY not in stderr
    assert stderr.strip() == "Invalid video path"


def test_rejects_malformed_json_without_leaks() -> None:
    payload = f'{{"input": "{CANARY}'.encode()

    completed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=payload,
        capture_output=True,
        check=False,
        timeout=10,
    )

    assert completed.returncode != 0
    assert completed.stdout == b""
    stderr = completed.stderr.decode()
    assert CANARY not in stderr
    assert stderr.strip() == "Invalid JSON input"

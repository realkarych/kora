import json
import subprocess
import sys
from hashlib import sha256

import pytest

from kora.ir.json import JsonObject, JsonValue
from kora.protocols.secret_value import encode_step_request
from tests.api.test_youtube_ideas import SOURCE, VIDEOS, suggestion

SCRIPT = SOURCE / "checked.py"


def check(
    *,
    video: str = VIDEOS[0],
    second: JsonValue = 121,
    duration: int = 125,
    workflow: bool = True,
    omit_source: bool = False,
    sampled: bool = True,
    error: str = "",
    observation: str = "Two traces share a timeline.",
    ideas: list[JsonObject] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT)],
        input=encode_step_request(
            {
                "sources": {
                    "items": [{"id": v} for v in VIDEOS[: 1 if omit_source else 2]]
                },
                "readings": {
                    "items": [
                        {
                            "id": video,
                            "duration": duration,
                            "evidence": [
                                {
                                    "second": second,
                                    "observation": observation,
                                    "workflow": workflow,
                                }
                            ]
                            if sampled
                            else [],
                            "error": error,
                        },
                        {
                            "id": VIDEOS[1],
                            "duration": 0,
                            "evidence": [],
                            "error": "Pi tried playback but lacks a video tool.",
                        },
                    ]
                },
                "proposals": {
                    "ideas": [suggestion("1.1")] if ideas is None else [*ideas]
                },
            },
            "k" * 64,
            frozenset(),
            None,
            {},
        ),
        capture_output=True,
        check=False,
        timeout=10,
    )


def test_verified_watch_does_not_require_a_proposal() -> None:
    expected_pin = sha256(SCRIPT.read_bytes()).hexdigest()

    result = check(ideas=[])

    assert f'sha256="{expected_pin}"' in (SOURCE / "graph.py").read_text()
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "outcome": "incomplete",
        "items": [],
        "watched": [{"id": VIDEOS[0]}],
    }


def test_distinct_ideas_can_cite_the_same_verified_moment() -> None:
    ideas = [suggestion("1.1", key=key) for key in ("compare", "pin", "focus")]

    result = check(ideas=ideas)

    assert result.returncode == 0
    checked = json.loads(result.stdout)
    assert [idea["key"] for idea in checked["items"]] == ["compare", "pin", "focus"]
    for idea in checked["items"]:
        assert (
            f"[Watch at 2:01](https://www.youtube.com/watch?v={VIDEOS[0]}&t=121s)"
            in idea["body"]
        )
        assert VIDEOS[1] not in idea["body"]


@pytest.mark.parametrize("second", [-1, 125, True, 2.5, "75"])
def test_invalid_playback_position_stops_publication(second: JsonValue) -> None:
    citation = suggestion("1.1")

    result = check(second=second, ideas=[citation])

    assert result.returncode == 1
    assert not result.stdout


@pytest.mark.parametrize(
    "invalid",
    [
        suggestion("1.2"),
        suggestion("2.1"),
        suggestion("3.1"),
        suggestion("https://example.org"),
        suggestion("1.1", sources=[]),
        suggestion("1.1", sources=["1.1", "1.1"]),
        suggestion("1.1", key="not a stable key"),
        suggestion("1.1", title="Look @alice"),
        suggestion("1.1", example="Attach /Users/canary/video"),
        suggestion("1.1", verify="Follow [this](https://example.org)"),
        suggestion("1.1", problem="Two lines\n@alice"),
    ],
)
def test_invalid_or_unavailable_citations_reject_the_batch(
    invalid: JsonObject,
) -> None:
    ideas = [suggestion("1.1"), invalid]

    result = check(ideas=ideas)

    assert result.returncode == 1
    assert not result.stdout
    assert result.stderr == b"Invalid viewing result or issue proposal\n"


def test_unverified_input_never_becomes_a_source() -> None:
    excess = [suggestion("1.1")] * 4

    results = [
        check(video=VIDEOS[1]),
        check(omit_source=True),
        check(duration=0, sampled=False),
        check(duration=10**9),
        check(sampled=False),
        check(workflow=False),
        check(error="No visual evidence"),
        check(observation="Watch https://example.org"),
        check(observation="Ping @alice"),
        check(ideas=excess),
    ]

    assert all(result.returncode == 1 for result in results)
    assert not any(result.stdout for result in results)


def test_non_demo_frame_proves_viewing_but_cannot_support_an_idea() -> None:
    observation = "A slide thanks the audience."

    viewed = check(workflow=False, observation=observation, ideas=[])
    cited = check(workflow=False, observation=observation)

    assert viewed.returncode == 0
    assert json.loads(viewed.stdout)["watched"] == [{"id": VIDEOS[0]}]
    assert cited.returncode == 1
    assert not cited.stdout


def test_technical_terms_and_hour_long_talks() -> None:
    observation = "CI/CD uses read/write on README.md via node.publish in < 1 s."

    result = check(duration=8190, second=4505, observation=observation)

    assert result.returncode == 0
    body = json.loads(result.stdout)["items"][0]["body"]
    assert "[Watch at 1:15:05]" in body
    assert observation in body

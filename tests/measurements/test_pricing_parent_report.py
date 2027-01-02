import json
from pathlib import Path

import pytest

from kora.ir.json import parse_json_object
from tests.measurements.harness import Report, Sample
from tests.measurements.pricing_lifetime_support import (
    CHILD_LIMIT,
    PARENT_LIMIT,
    PricingEvidence,
    PricingEvidenceError,
    PricingPayload,
    write_pricing_report,
)


def test_pricing_parent_preserves_order_and_values_without_reformatting_children(
    tmp_path: Path,
) -> None:
    evidence = PricingEvidence(tmp_path / "evidence", ())
    plan = '  雪  "a, b: c"\n\t\\  '
    report = Report(
        "start",
        "linux",
        "3.11.18",
        "revision",
        samples=[
            Sample("read", 1, 2, 0.25, {"plan": plan, "index": None}),
            Sample("read", 0, 1, 0.125, {"hit": False}),
        ],
        gates={"released": True},
        durations={"elapsed": -0.0},
        environment={"pricing_mode": "coordinator"},
    )
    expected: dict[str, object] = {
        "started_at": "start",
        "platform": "linux",
        "python": "3.11.18",
        "revision": "revision",
        "environment": {"pricing_mode": "coordinator"},
        "summary": {
            "read": {
                "median_us_per_record": 125000.0,
                "p95_us_per_record": 125000.0,
                "repeats": 2,
            }
        },
        "gates": {"released": True},
        "durations_seconds": {"elapsed": -0.0},
        "samples": [
            {
                "workload": "read",
                "repeat": 1,
                "count": 2,
                "seconds": 0.25,
                "us_per_record": 125000.0,
                "plan": plan,
                "index": None,
            },
            {
                "workload": "read",
                "repeat": 0,
                "count": 1,
                "seconds": 0.125,
                "us_per_record": 125000.0,
                "hit": False,
            },
        ],
    }
    child = tmp_path / "child.json"

    write_pricing_report(child, report, CHILD_LIMIT)
    evidence.finish(report, {})

    assert child.read_bytes() == json.dumps(expected, indent=2).encode()
    expected["environment"] = {
        "pricing_mode": "coordinator",
        "parent_snapshot_timing": (
            "earlier nonauthoritative snapshot; final workload elapsed "
            "is in manifest/completion"
        ),
    }
    parent = (evidence.directory / "parent.json").read_bytes()
    assert json.loads(parent) == expected
    assert parent == json.dumps(expected, separators=(",", ":")).encode()


def test_pricing_parent_fits_when_indentation_exceeds_the_limit(tmp_path: Path) -> None:
    evidence = PricingEvidence(tmp_path / "evidence", ())
    report = Report("start", "linux", "3.11.18", "revision")
    sample_count = 1024
    plan = "x" * (PARENT_LIMIT // sample_count - 128)
    report.samples = [
        Sample("read", repeat, 1, 0.125, {"plan": plan})
        for repeat in range(sample_count)
    ]
    indented_size = len(report.to_json().encode())

    evidence.finish(report, {})

    entry = evidence.entries["parent.json"]
    parent = (evidence.directory / "parent.json").read_bytes()
    assert len(parent) <= PARENT_LIMIT < indented_size
    assert entry["observed_bytes"] == entry["retained_bytes"] == len(parent)
    assert entry["truncated"] is False
    assert evidence.complete
    samples = PricingPayload.model_validate_json(parent).samples
    assert [sample["repeat"] for sample in samples] == list(range(sample_count))
    assert all(sample["plan"] == plan for sample in samples)


def test_pricing_parent_overflow_redacts_and_refuses_completion(tmp_path: Path) -> None:
    evidence = PricingEvidence(tmp_path / "evidence", ())
    marker = b"private-test-marker"
    evidence.secrets = (marker,)
    report = Report("start", "linux", "3.11.18", "revision")
    report.environment["plan"] = marker.decode() + "x" * PARENT_LIMIT

    with pytest.raises(PricingEvidenceError, match="inventory is incomplete"):
        evidence.finish(report, {})

    parent = (evidence.directory / "parent.json").read_bytes()
    completion = parse_json_object(
        json.loads((evidence.directory / "completion.json").read_bytes())
    )
    entry = evidence.entries["parent.json"]
    assert len(parent) == entry["retained_bytes"] == PARENT_LIMIT
    assert entry["observed_is_lower_bound"] is True
    assert entry["overflow"] is True
    assert entry["truncated"] is True
    assert entry["modified_by_redaction"] is True
    assert marker not in parent
    assert b"*" * len(marker) in parent
    assert completion["failures"] == ["parent.json:overflow", "PricingEvidenceError"]
    assert completion["complete"] is False
    assert report.environment == {}

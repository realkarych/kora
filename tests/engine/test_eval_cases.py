from decimal import Decimal

import pytest
from pydantic import ValidationError

from kora.engine.eval_benchmark import Benchmark
from kora.engine.eval_cases import CaseDraft, ReviewedCase
from kora.engine.eval_costs import Effort, summarize_costs
from tests.engine.eval_support import effort, example, plan_for


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("failure", "change"),
        ("success", "change"),
        ("manual_rework", "change"),
        ("correct_refusal", "abstain"),
        ("correct_refusal", "do_not_change"),
    ],
)
def test_review_pins_behavior_and_provenance(source: str, expected: str) -> None:
    original = example()
    draft = CaseDraft.model_validate(
        original.model_dump(include=set(CaseDraft.model_fields)) | {"source": source}
    )

    case = ReviewedCase.model_validate(
        draft.model_dump()
        | dict(
            expected=expected,
            label_revision=2,
            partition="training",
            reviewer_id="alice",
            sanitization="reviewed_clean",
        )
    )

    assert case.expected == expected
    assert case.source == source
    assert case.version_id == original.version_id
    assert case.conditions == original.conditions
    assert case.reviewer_id == "alice"
    assert case.label_revision == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sanitization", "draft"),
        ("sanitization", "unreviewed"),
        ("reviewer_id", ""),
        ("source", "correct_refusal"),
        ("label_revision", True),
        ("token", "private-input"),
        ("raw_params", {"password": "private-input"}),
        ("case_id", "Bearer private-input"),
        ("task_class", "github_pat_private-input"),
        ("reviewer_id", "ghp_private-input"),
        ("run_id", "sk-private-input"),
        ("version_id", "https://alice:private-input@example.org"),
        ("expected", "do_not_change private-input"),
    ],
)
def test_refuses_raw_or_unreviewed_cases(field: str, value: object) -> None:
    data = example().model_dump() | {field: value}

    with pytest.raises(ValidationError) as error:
        ReviewedCase.model_validate(data)

    assert "private-input" not in str(error.value)


def test_draft_cannot_be_compared() -> None:
    case = example()
    draft = CaseDraft.model_validate(
        case.model_dump(include=set(CaseDraft.model_fields))
    )

    with pytest.raises(ValidationError) as error:
        Benchmark.model_validate(plan_for(case).model_dump() | {"cases": (draft,)})

    assert "cases" in str(error.value)


@pytest.mark.parametrize("field", ["fixture_sha256", "environment_sha256", "revision"])
def test_requires_immutable_sources(field: str) -> None:
    case = example()
    invalid = case.conditions.model_copy(update={field: "main"})

    with pytest.raises(ValidationError) as error:
        plan_for(case.model_copy(update={"conditions": invalid}))

    assert field in str(error.value)


def test_missing_price_preserves_known_subtotal_and_unknown_time() -> None:
    unknown = effort(None).model_copy(update={"human_minutes": None})
    rows = (effort("0.12"), unknown, effort("0.03"))

    costs = summarize_costs(rows)

    assert costs.usd.known == Decimal("0.15")
    assert costs.usd.total is None
    assert costs.usd.missing == 1
    assert costs.human_minutes.total is None
    assert costs.human_minutes.known == 5
    assert costs.verification_usd.total == 0


def test_expenses_are_counted_once_across_all_five_categories() -> None:
    row = Effort(
        human_minutes=Decimal("0"),
        execution_usd="0.12",
        verification_usd="0.02",
        judge_usd="0.03",
        improvement_usd="0.1",
        experiment_usd="0.05",
    )

    costs = summarize_costs((row, effort("0.01")))

    assert costs.execution_usd.total == Decimal("0.13")
    assert costs.verification_usd.total == Decimal("0.02")
    assert costs.judge_usd.total == Decimal("0.03")
    assert costs.improvement_usd.total == Decimal("0.1")
    assert costs.experiment_usd.total == Decimal("0.05")
    assert costs.usd.total == Decimal("0.33")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("human_minutes", Decimal("-1")),
        ("human_minutes", Decimal("NaN")),
        ("execution_usd", "-0.01"),
        ("judge_usd", 2.5),
        ("total_usd", "0.5"),
    ],
)
def test_refuses_invalid_or_double_counted_costs(field: str, value: object) -> None:
    data = effort().model_dump() | {field: value}

    with pytest.raises(ValidationError) as error:
        Effort.model_validate(data)

    assert field in str(error.value)


@pytest.mark.parametrize("size", [40, 64])
def test_reviewed_cases_allow_full_nonzero_commit_ids(size: int) -> None:
    case = example()
    revision = "0" * (size - 1) + "a"
    conditions = case.conditions.model_copy(update={"revision": revision})

    plan = plan_for(case.model_copy(update={"conditions": conditions}))

    assert plan.cases[0].conditions.revision == revision


@pytest.mark.parametrize("revision", ["0" * 40, "0" * 64, "a" * 41, "a" * 63, "x" * 64])
def test_rejects_null_or_malformed_commit_ids(revision: str) -> None:
    case = example()
    conditions = case.conditions.model_copy(update={"revision": revision})

    with pytest.raises(ValidationError) as error:
        plan_for(case.model_copy(update={"conditions": conditions}))

    assert "revision" in str(error.value)

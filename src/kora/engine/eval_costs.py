from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from typing import Annotated

from pydantic import Field

from kora.engine.eval_cases import EvalRecord
from kora.ir.cost import Money


class Effort(EvalRecord):
    human_minutes: (
        Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=4)] | None
    )
    execution_usd: Money | None
    verification_usd: Money | None
    judge_usd: Money | None
    improvement_usd: Money | None
    experiment_usd: Money | None


@dataclass(frozen=True)
class Measurement:
    known: Decimal
    missing: int

    @property
    def total(self) -> Decimal | None:
        return None if self.missing else self.known


@dataclass(frozen=True)
class Costs:
    human_minutes: Measurement
    execution_usd: Measurement
    verification_usd: Measurement
    judge_usd: Measurement
    improvement_usd: Measurement
    experiment_usd: Measurement
    usd: Measurement


def _measure(values: Iterable[str | Decimal | None], absent: int) -> Measurement:
    known = Decimal(0)
    missing = absent
    for value in values:
        if value is None:
            missing += 1
        else:
            known += Decimal(value)
    return Measurement(known, missing)


def summarize_costs(efforts: tuple[Effort, ...], *, absent: int = 0) -> Costs:
    with localcontext(Context(prec=64)):
        minutes = _measure((e.human_minutes for e in efforts), absent)
        execution = _measure((e.execution_usd for e in efforts), absent)
        verification = _measure((e.verification_usd for e in efforts), absent)
        judge = _measure((e.judge_usd for e in efforts), absent)
        improvement = _measure((e.improvement_usd for e in efforts), absent)
        experiment = _measure((e.experiment_usd for e in efforts), absent)
        components = (execution, verification, judge, improvement, experiment)
        usd = Measurement(
            sum((amount.known for amount in components), Decimal(0)),
            sum(amount.missing for amount in components),
        )
    return Costs(minutes, *components, usd)

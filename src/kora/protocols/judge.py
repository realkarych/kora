from typing import Annotated, Literal, Self, TypeAlias

from pydantic import ConfigDict, Field, StringConstraints, model_validator

from kora.protocols.boundary import BoundaryModel
from kora.protocols.evaluator import Source as EvaluationSource
from kora.protocols.identity import Identifier

Label: TypeAlias = Literal["supports", "does_not_support", "insufficient_evidence"]
Source: TypeAlias = EvaluationSource | Literal["step_output", "step_input"]
Text = Annotated[str, StringConstraints(max_length=512, pattern=r"\S")]


class ReviewModel(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


class Criterion(ReviewModel):
    id: Identifier
    question: Text
    required_sources: Annotated[tuple[Source, ...], Field(min_length=1, max_length=5)]
    impact: Literal["advisory", "human_review"]

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        if len(set(self.required_sources)) != len(self.required_sources):
            raise ValueError("duplicate required source")
        return self


class Rubric(ReviewModel):
    version: Identifier
    owner: Identifier
    criterion: Criterion

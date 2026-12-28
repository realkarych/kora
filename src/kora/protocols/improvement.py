from typing import Literal

from kora.protocols.eval_cases import EvalRecord, Reference

ChangeKind = Literal[
    "prompt_revision", "skill_revision", "schema_narrowing", "evaluator_rule_update"
]


class GraphEdit(EvalRecord):
    kind: ChangeKind
    rule: Reference
    field: Reference
    operation: Literal["append", "remove", "require", "add"]
    value: str

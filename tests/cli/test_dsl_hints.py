import inspect
from collections.abc import Callable
from dataclasses import fields
from typing import get_overloads, get_type_hints

import pytest

from kora import dsl
from kora.dsl.choices import CHOICE_NAMES
from kora.dsl.constructors import CONFIG_NAMES
from kora.dsl.references import (
    AgentStep,
    CandidateStep,
    CheckStep,
    GateStep,
    GitStep,
    PortSelection,
    ReportStep,
    Selection,
    SelectorStep,
    SubgraphStep,
    TransformStep,
)
from kora.ir.personal_dag import DEFAULT_RETRY, RETRYABLE, RULES
from kora.ir.schema_keywords import SIMPLE_TYPES


def test_configuration_classes_offer_the_same_fields_as_the_parser() -> None:
    declarations = {
        name: value
        for name, value in vars(dsl).items()
        if inspect.isclass(value) and issubclass(value, dsl.Config)
    }
    bases = {"Config", "Operation", "Output", "Projection"}

    signatures = {name: inspect.signature(cls) for name, cls in declarations.items()}

    assert declarations.keys() == CONFIG_NAMES | bases
    for name, signature in signatures.items():
        expected = fields(declarations[name])
        assert list(signature.parameters) == [field.name for field in expected]
        for field in expected:
            parameter = signature.parameters[field.name]
            assert parameter.annotation is not inspect.Parameter.empty
            assert (parameter.kind == inspect.Parameter.KEYWORD_ONLY) == field.kw_only
    assert issubclass(dsl.StructuredOutput, dsl.Output)
    assert issubclass(dsl.VcsRef, dsl.Output)
    assert issubclass(dsl.Project, dsl.Operation)
    assert issubclass(dsl.Coalesce, dsl.Projection)


def test_choice_members_and_default_retry_track_execution_policy() -> None:
    first = dsl.Retry(max_attempts=2)
    second = dsl.Retry(max_attempts=3)

    first.retry_on.append(dsl.RetryOn.COMMAND_FAILED)

    assert CHOICE_NAMES <= set(dsl.__all__)
    assert [item.value for item in first.retry_on] == [e.value for e in RETRYABLE]
    assert [item.value for item in second.retry_on] == [e.value for e in DEFAULT_RETRY]
    assert {item.value for item in dsl.RetryOn} == {e.value for e in RETRYABLE}
    assert {item.value for item in dsl.TriggerRule} == set(RULES)
    assert {item.value for item in dsl.JsonType} == SIMPLE_TYPES


def test_public_dsl_classes_and_output_properties_describe_their_use() -> None:
    exports = [vars(dsl)[name] for name in dsl.__all__]
    steps = (
        AgentStep,
        GitStep,
        CandidateStep,
        GateStep,
        ReportStep,
        SelectorStep,
        CheckStep,
        SubgraphStep,
        TransformStep,
        PortSelection,
        Selection,
    )

    classes = {value for value in exports if inspect.isclass(value)}
    classes.update(steps)
    classes.update((type(dsl.node), type(dsl.PARAMS), type(dsl.FAIL_ATTEMPT)))

    for cls in classes:
        assert cls.__doc__, cls
        get_type_hints(cls)
        for name, prop in vars(cls).items():
            if name.startswith("_") or not isinstance(prop, property):
                continue
            assert prop.__doc__, (cls, name)
            assert prop.fget is not None
            assert "return" in get_type_hints(prop.fget)
    assert not hasattr(AgentStep, "__getattr__")
    assert not hasattr(GateStep, "report")
    assert not hasattr(SelectorStep, "report")
    assert not hasattr(ReportStep, "winner")


@pytest.mark.parametrize(
    "declaration",
    [
        dsl.graph,
        dsl.subgraph,
        dsl.branch,
        dsl.approval,
        dsl.optional,
        dsl.select,
        dsl.node.agent,
        dsl.node.transform,
        dsl.node.command,
        dsl.node.check,
        dsl.node.human_input,
        dsl.node.subgraph,
        GateStep.after,
        dsl.compile_graph,
        dsl.lower_pydantic_schema,
        dsl.CompileFindings.local_diagnostics,
    ],
)
def test_public_signatures_are_documented_and_have_no_untyped_options(
    declaration: Callable[..., object],
) -> None:
    functions = (declaration, *get_overloads(declaration))

    signatures = [inspect.signature(function) for function in functions]
    annotations = [get_type_hints(function) for function in functions]

    for function, signature, hints in zip(
        functions, signatures, annotations, strict=True
    ):
        assert function.__doc__
        assert "return" in hints
        for parameter in signature.parameters.values():
            assert parameter.kind != inspect.Parameter.VAR_KEYWORD
            if parameter.name != "self":
                assert parameter.name in hints
                assert hints[parameter.name] is not object


def test_static_graph_declarations_fail_clearly_if_executed() -> None:
    runtime = dsl.Runtime.LOCAL

    with pytest.raises(RuntimeError, match="kora compile graph.py") as error:
        dsl.graph(namespace="default", runtime=runtime)

    assert "static" in str(error.value)

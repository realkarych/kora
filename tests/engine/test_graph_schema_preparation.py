import cProfile
from collections.abc import Callable
from typing import cast

import pytest

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    TextBudget,
    render_object,
)
from kora.engine.graph_output_sources import checked_schema
from kora.engine.graph_output_values import (
    CheckedInventorySources,
    DecodedOutputInputs,
    check_inventory_sources,
)
from kora.engine.graph_outputs import derive_output
from kora.engine.graph_schema_preparation import checked_inline, prepare_graph_schema
from kora.engine.graph_type_references import array_text
from kora.ir.json import JsonObject, JsonValue
from kora.ir.schema_validation import validate_schema
from kora.ir.structured_schema_evaluation_policy import EvaluationRefused
from kora.ir.structured_schema_input import (
    PreparedStructuredSchemaInput,
    StructuredSchemaPreparationRefusal,
)
from tests.engine.graph_inventory_cases import inventory_arguments
from tests.engine.graph_output_cases import LIMIT, output_document
from tests.engine.graph_schema_cases import (
    declaration,
    input_size,
    saved_types,
    schema_candidate,
)
from tests.ir.structured_schema_cases import normalized_input, reachable_container_ids
from tests.ir.support import deep_data
from tests.support.output_bindings import publication_binding


def test_graph_schema_preparation_selects_exact_closure() -> None:
    ir_text, records = saved_types(
        {
            "example/Base": declaration({"type": "object"}),
            "example/Declared": declaration(
                {
                    "$defs": {
                        "unused": {
                            "$dynamicRef": (
                                "urn:kora:artifact:example:Dependency#/$defs/value"
                            )
                        }
                    },
                    "$recursiveRef": "urn:kora:artifact:example:Inert#",
                    "annotation": {"$ref": "urn:kora:artifact:example:Unrelated#"},
                },
                "example/Base",
            ),
            "example/Dependency": declaration(
                {
                    "$defs": {
                        "value": True,
                        "unused": {"$ref": "urn:kora:artifact:example:Transitive#"},
                    }
                },
                "example/DependencyParent",
            ),
            "example/DependencyParent": declaration({}, None),
            "example/Inline": declaration({}),
            "example/Transitive": declaration({}),
            "example/Inert": declaration({"pattern": "unsupported"}),
            "example/InlineInert": declaration({"pattern": "unsupported"}),
            "example/Unrelated": declaration({"pattern": "unsupported"}),
        }
    )
    candidate = schema_candidate(
        {
            "$defs": {"unused": {"$ref": "urn:kora:artifact:example:Inline#"}},
            "$recursiveRef": "urn:kora:artifact:example:InlineInert#",
            "annotation": {"$ref": "urn:kora:artifact:example:Unrelated#"},
        },
        "example/Declared",
    )
    caller_inputs = (records, candidate)
    caller_ids = reachable_container_ids(caller_inputs)

    result = prepare_graph_schema(
        ir_text, records, candidate, max_encoded_bytes=100_000
    )

    assert isinstance(result, PreparedStructuredSchemaInput)
    normalized = cast(JsonObject, normalized_input(result))
    types = cast(list[JsonObject], normalized["type_contracts"])
    documents = cast(list[JsonObject], normalized["documents"])
    assert [row["name"] for row in types] == [
        "StructuredOutput",
        "example/Base",
        "example/Declared",
        "example/Dependency",
        "example/DependencyParent",
        "example/Inline",
        "example/Transitive",
    ]
    assert normalized["constraint_documents"] == [0, 1, 2, 7]
    assert normalized["checker_document"] == 2
    assert documents[-1] == candidate["inline_schema"]
    assert len(documents) == 8
    assert all("references" not in row for row in types)
    assert not caller_ids.intersection(reachable_container_ids(result))


@pytest.mark.parametrize(
    "schema", [None, True, False, {}], ids=["absent", "true", "false", "object"]
)
def test_graph_schema_preparation_preserves_inline_roots(
    schema: JsonObject | bool | None,
) -> None:
    ir_text, records = saved_types({})
    candidate = schema_candidate(schema)

    result = prepare_graph_schema(
        ir_text, records, candidate, max_encoded_bytes=100_000
    )

    assert isinstance(result, PreparedStructuredSchemaInput)
    normalized = cast(JsonObject, normalized_input(result))
    documents = cast(list[JsonObject], normalized["documents"])
    assert normalized["checker_document"] == (0 if schema is None else 1)
    assert normalized["constraint_documents"] == ([0] if schema is None else [0, 1])
    if schema is not None:
        assert documents[-1]["schema"] == schema


@pytest.mark.parametrize(
    "schema", [{"pattern": "x"}, {"$ref": "#"}, {"description": "\ud800"}]
)
def test_graph_schema_preparation_retains_real_refusals(schema: JsonObject) -> None:
    ir_text, records = saved_types({})
    candidate = schema_candidate(schema)

    result = prepare_graph_schema(
        ir_text, records, candidate, max_encoded_bytes=100_000
    )

    assert result == StructuredSchemaPreparationRefusal("unsupported_schema")


@pytest.mark.parametrize(
    "value", ["example/Missing", "List[StructuredOutput]", None, 1, [], {}]
)
def test_graph_schema_preparation_refuses_unsupported_selected_types(
    value: JsonValue,
) -> None:
    ir_text, records = saved_types({})
    candidate = schema_candidate()
    candidate["declared_type"] = value

    result = prepare_graph_schema(
        ir_text, records, candidate, max_encoded_bytes=100_000
    )

    assert result == StructuredSchemaPreparationRefusal("unsupported_schema")


@pytest.mark.parametrize("field", ["execution_semantics", "checker_binding"])
@pytest.mark.parametrize("value", [None, "private unsupported", 1])
def test_graph_schema_preparation_requires_explicit_bindings(
    field: str, value: JsonValue
) -> None:
    ir_text, records = saved_types({})
    candidate = schema_candidate()
    candidate[field] = value

    result = prepare_graph_schema(
        ir_text, records, candidate, max_encoded_bytes=100_000
    )

    assert result == StructuredSchemaPreparationRefusal("unsupported_binding")


@pytest.mark.parametrize(
    "change", ["missing", "extra", "policy", "parameter", "boolean", "ten-only"]
)
def test_graph_schema_preparation_checks_complete_policy(change: str) -> None:
    ir_text, records = saved_types({})
    candidate = schema_candidate()
    policy = cast(JsonObject, candidate["schema_validation"])
    parameters = cast(JsonObject, policy["parameters"])
    if change == "missing":
        policy.pop("parameters")
    elif change == "extra":
        policy["extra"] = "private"
    elif change == "policy":
        policy["policy"] = "private"
    elif change == "boolean":
        parameters["max_input_bytes"] = True
    elif change == "ten-only":
        for name in (
            "max_numeric_intermediate_bits",
            "max_evaluation_work",
            "max_evaluation_depth",
        ):
            parameters.pop(name)
    else:
        parameters["max_input_bytes"] = 1

    with pytest.raises(EvaluationRefused) as failure:
        prepare_graph_schema(ir_text, records, candidate, max_encoded_bytes=100_000)

    assert failure.value.reason == "unsupported_policy"
    assert str(failure.value) == "unsupported_policy"


@pytest.mark.parametrize(
    "change", ["type", "missing", "extra", "inline-root", "inline-ref", "inline-shape"]
)
def test_graph_schema_preparation_checks_explicit_inputs(change: str) -> None:
    ir_text, records = saved_types({})
    candidate = schema_candidate({})
    inline = cast(JsonObject, candidate["inline_schema"])
    if change == "type":
        cast(JsonObject, records[0])["parent"] = "example/Missing"
    elif change == "missing":
        candidate.pop("declared_type")
    elif change == "extra":
        candidate["extra"] = "private"
    elif change == "inline-root":
        inline["schema"] = "private"
    elif change == "inline-ref":
        inline["schema"] = {"$ref": "urn:kora:artifact:example:Missing#"}
    else:
        inline.pop("source")

    with pytest.raises(GraphValueRejected) as failure:
        prepare_graph_schema(ir_text, records, candidate, max_encoded_bytes=100_000)

    assert failure.value.reason is GraphValueFailure.INVALID
    assert str(failure.value) == "invalid graph value representation"


@pytest.mark.parametrize("dimension", ["documents", "depth", "work"])
def test_graph_schema_preparation_keeps_independent_capacity(dimension: str) -> None:
    contracts: JsonObject = {}
    parent = "StructuredOutput"
    count = 65 if dimension == "documents" else 4 if dimension == "work" else 1
    schema: JsonObject = (
        {"annotation": {f"{index:04d}" + "x" * 396: None for index in range(512)}}
        if dimension == "work"
        else {"annotation": cast(JsonValue, deep_data(40))}
        if dimension == "depth"
        else {}
    )
    for index in range(count):
        name = f"example/Type{index:03d}"
        contracts[name] = declaration(schema, parent)
        parent = name
    ir_text, records = saved_types(contracts)
    candidate = schema_candidate(declared=parent)

    result = prepare_graph_schema(
        ir_text, records, candidate, max_encoded_bytes=10_000_000
    )

    assert result == StructuredSchemaPreparationRefusal("preparation_exhausted")


def test_graph_schema_preparation_admits_complete_input() -> None:
    ir_text, records = saved_types(
        {"example/Unused": declaration({"description": "\0\ud800"})}
    )
    candidate = schema_candidate({"description": 'line\n"\\\U0001f600'})
    exact_size = input_size(ir_text, records, candidate)
    profile = cProfile.Profile()

    result = prepare_graph_schema(
        ir_text, records, candidate, max_encoded_bytes=exact_size
    )
    profile.enable()
    try:
        with pytest.raises(GraphValueRejected) as failure:
            prepare_graph_schema(
                ir_text, records, candidate, max_encoded_bytes=exact_size - 1
            )
    finally:
        profile.disable()

    assert isinstance(result, PreparedStructuredSchemaInput)
    assert failure.value.reason is GraphValueFailure.BUDGET
    names = {getattr(entry.code, "co_name", None) for entry in profile.getstats()}
    assert not names.intersection(
        {
            "read_graph_type_contracts",
            "select_records",
            "prepare_structured_schema_input",
            "object",
        }
    )


def test_graph_schema_preparation_detaches_owned_inputs() -> None:
    ir_text, records = saved_types({})
    candidate = schema_candidate({"description": "original"})
    before = input_size(ir_text, records, candidate)

    result = prepare_graph_schema(ir_text, records, candidate, max_encoded_bytes=before)
    assert isinstance(result, PreparedStructuredSchemaInput)
    records.clear()
    cast(JsonObject, cast(JsonObject, candidate["inline_schema"])["schema"])[
        "description"
    ] = "changed"

    documents = cast(
        list[JsonObject], cast(JsonObject, normalized_input(result))["documents"]
    )
    assert cast(JsonObject, documents[-1]["schema"])["description"] == "original"
    assert len(documents) == 2


def test_checked_schema_requires_the_exact_graph_and_type_bytes() -> None:
    ir, records = saved_types({})
    candidate = schema_candidate({"type": "string"})
    text = array_text(records, TextBudget(100_000))
    checked, _ = check_inventory_sources(ir, text)
    size = input_size(ir, records, candidate)

    restored = prepare_graph_schema(
        ir, text, candidate, max_encoded_bytes=size, checked=checked
    )
    with pytest.raises(GraphValueRejected) as short:
        prepare_graph_schema(
            ir, text, candidate, max_encoded_bytes=size - 1, checked=checked
        )
    with pytest.raises(GraphValueRejected) as unchecked:
        prepare_graph_schema(ir, text, candidate, max_encoded_bytes=size)
    with pytest.raises(GraphValueRejected) as changed_graph:
        prepare_graph_schema(
            ir + " ", text, candidate, max_encoded_bytes=size + 1, checked=checked
        )
    with pytest.raises(GraphValueRejected) as changed_types:
        prepare_graph_schema(
            ir, "[]", candidate, max_encoded_bytes=size, checked=checked
        )

    assert isinstance(restored, PreparedStructuredSchemaInput)
    assert short.value.reason is GraphValueFailure.BUDGET
    assert unchecked.value.reason is GraphValueFailure.INVALID
    assert changed_graph.value.reason is GraphValueFailure.INVALID
    assert changed_types.value.reason is GraphValueFailure.INVALID


def _count_validate_calls(operation: Callable[[], object]) -> int:
    profile = cProfile.Profile()
    profile.runcall(operation)
    return sum(
        entry.callcount
        for entry in profile.getstats()
        if not isinstance(entry.code, str) and entry.code is validate_schema.__code__
    )


def test_checked_inline_reuse_distinguishes_bool_int_and_changed_roots() -> None:
    ir, records = saved_types({})
    text = array_text(records, TextBudget(100_000))
    checked, _ = check_inventory_sources(ir, text)
    referenced: JsonObject = {"$ref": "urn:kora:artifact:example:Item#"}
    roots: dict[str, JsonObject] = {"example/Item": {"type": "string"}}

    checked_schema({"type": "string", "minLength": 1}, {}, checked=checked)
    cached_hit = _count_validate_calls(
        lambda: checked_schema({"type": "string", "minLength": 1}, {}, checked=checked)
    )
    float_distinct = _count_validate_calls(
        lambda: checked_schema(
            {"type": "string", "minLength": 1.0}, {}, checked=checked
        )
    )
    with pytest.raises(GraphValueRejected) as bool_collision:
        checked_schema({"type": "string", "minLength": True}, {}, checked=checked)
    checked_schema(referenced, roots, checked=checked)
    with pytest.raises(GraphValueRejected) as missing_root:
        checked_schema(referenced, {}, checked=checked)

    assert cached_hit == 0
    assert float_distinct == 1
    assert bool_collision.value.reason is GraphValueFailure.INVALID
    assert missing_root.value.reason is GraphValueFailure.INVALID


def _sized_schema(label: str, total_bytes: int) -> JsonObject:
    shell: JsonObject = {"type": "string", "title": label, "description": ""}
    padding = total_bytes - len(render_object(shell, TextBudget(100_000)))
    assert padding >= 0
    return {"type": "string", "title": label, "description": "a" * padding}


def test_checked_inline_reuse_enforces_entry_per_key_and_total_byte_bounds() -> None:
    ir, records = saved_types({})
    text = array_text(records, TextBudget(100_000))
    key_limit = max(len(ir), 4096)
    total_limit = len(ir) + 4096
    entry_checked, _ = check_inventory_sources(ir, text)
    per_key_checked, _ = check_inventory_sources(ir, text)
    byte_checked, _ = check_inventory_sources(ir, text)
    small: JsonObject = {"type": "string", "title": "small"}
    over_key = _sized_schema("k", key_limit + 1)
    chunk_size = (total_limit // 2) + 1
    first_chunk = _sized_schema("c1", chunk_size)
    second_chunk = _sized_schema("c2", chunk_size)

    for index in range(65):
        checked_schema(
            {"type": "string", "title": f"s{index}"}, {}, checked=entry_checked
        )
    entry_hit = _count_validate_calls(
        lambda: checked_schema(
            {"type": "string", "title": "s0"}, {}, checked=entry_checked
        )
    )
    entry_miss = _count_validate_calls(
        lambda: checked_schema(
            {"type": "string", "title": "s64"}, {}, checked=entry_checked
        )
    )
    checked_schema(over_key, {}, checked=per_key_checked)
    over_key_repeat = _count_validate_calls(
        lambda: checked_schema(over_key, {}, checked=per_key_checked)
    )
    checked_schema(small, {}, checked=per_key_checked)
    per_key_small_hit = _count_validate_calls(
        lambda: checked_schema(small, {}, checked=per_key_checked)
    )
    checked_schema(first_chunk, {}, checked=byte_checked)
    checked_schema(second_chunk, {}, checked=byte_checked)
    checked_schema(small, {}, checked=byte_checked)
    first_chunk_hit = _count_validate_calls(
        lambda: checked_schema(first_chunk, {}, checked=byte_checked)
    )
    second_chunk_miss = _count_validate_calls(
        lambda: checked_schema(second_chunk, {}, checked=byte_checked)
    )
    byte_small_hit = _count_validate_calls(
        lambda: checked_schema(small, {}, checked=byte_checked)
    )

    assert key_limit < len(render_object(over_key, TextBudget(100_000))) <= total_limit
    assert chunk_size <= key_limit
    assert entry_hit == 0
    assert entry_miss == 1
    assert over_key_repeat == 1
    assert per_key_small_hit == 0
    assert first_chunk_hit == 0
    assert second_chunk_miss == 1
    assert byte_small_hit == 0


def test_checked_inline_reuse_handles_deep_nesting_and_large_integers() -> None:
    ir, records = saved_types({})
    text = array_text(records, TextBudget(100_000))
    checked, _ = check_inventory_sources(ir, text)
    deep_candidate = schema_candidate({"type": "string", "x-deep": deep_data(1100)})
    big_candidate = schema_candidate({"type": "string", "x-big": 10**4400 - 1})

    deep_result = prepare_graph_schema(
        ir,
        text,
        deep_candidate,
        max_encoded_bytes=input_size(ir, records, deep_candidate),
        checked=checked,
    )
    big_result = prepare_graph_schema(
        ir,
        text,
        big_candidate,
        max_encoded_bytes=input_size(ir, records, big_candidate),
        checked=checked,
    )

    assert deep_result == StructuredSchemaPreparationRefusal("preparation_exhausted")
    assert big_result == StructuredSchemaPreparationRefusal("unsupported_schema")


def test_checked_inventory_sources_hash_equality_and_forgery() -> None:
    ir, records = saved_types({})
    text = array_text(records, TextBudget(100_000))
    first, _ = check_inventory_sources(ir, text)
    second, _ = check_inventory_sources(ir, text)
    candidate = schema_candidate({"type": "string"})
    size = input_size(ir, records, candidate)
    wait_raw = output_document("wait_event")
    wait_ir, wait_saved = inventory_arguments(wait_raw)
    wait_checked, wait_records = check_inventory_sources(
        wait_ir, array_text(wait_saved, TextBudget(LIMIT))
    )
    wait_inputs = DecodedOutputInputs(
        wait_raw,
        wait_records,
        ["graph", "nodes", "producer", "outputs", "event"],
        LIMIT,
    )
    policy = publication_binding().policy()

    class ForgedSources(CheckedInventorySources):
        def __init__(self) -> None:
            pass

    forged = ForgedSources()

    checked_schema({"type": "string"}, {}, checked=first)
    derived = derive_output(wait_inputs, policy, checked=wait_checked)
    with pytest.raises(AttributeError):
        first.__init__(ir, text, issuer=object())
    with pytest.raises(TypeError):
        CheckedInventorySources(ir, text, issuer=object())
    with pytest.raises(GraphValueRejected) as forged_prepare:
        prepare_graph_schema(
            ir, text, candidate, max_encoded_bytes=size, checked=forged
        )
    with pytest.raises(GraphValueRejected) as forged_inline:
        checked_inline(
            {"source": None, "schema": {"type": "string"}}, {}, checked=forged
        )
    with pytest.raises(GraphValueRejected) as forged_schema:
        checked_schema({"type": "string"}, {}, checked=forged)
    with pytest.raises(GraphValueRejected) as forged_derive:
        derive_output(wait_inputs, policy, checked=forged)

    assert first == second
    assert hash(first) == hash(second)
    assert derived
    assert forged_prepare.value.reason is GraphValueFailure.INVALID
    assert forged_inline.value.reason is GraphValueFailure.INVALID
    assert forged_schema.value.reason is GraphValueFailure.INVALID
    assert forged_derive.value.reason is GraphValueFailure.INVALID

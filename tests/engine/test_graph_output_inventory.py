import cProfile
import hashlib
import sys
from collections.abc import Generator
from contextlib import contextmanager
from types import CodeType, FrameType
from typing import cast

import pytest

from kora.db.graph_value_json import (
    GraphValueFailure,
    GraphValueRejected,
    ObjectReader,
    TextBudget,
    render_object,
)
from kora.engine import graph_types
from kora.engine.graph_native_outputs import (
    build_graph_native_output_contract,
    derive_native_output,
    native_output_type,
)
from kora.engine.graph_native_sources import VIEW_BYTES
from kora.engine.graph_output_inventory import (
    OutputInventoryExceeded,
    build_graph_output_inventory,
    read_graph_output_inventory,
)
from kora.engine.graph_output_policy import GraphOutputRefusal
from kora.engine.graph_output_values import (
    GraphOutputContract,
    general_closure,
    read_output_source_records,
    saved_array,
)
from kora.engine.graph_outputs import build_graph_output_contract
from kora.engine.graph_schema_preparation import (
    admit_inputs,
    prepare_installed_graph_schema,
)
from kora.engine.graph_type_references import array_text
from kora.ir.agent_session_view import published_object
from kora.ir.json import JsonObject
from kora.ir.output_schemas import validate_output_schemas
from kora.ir.schema_validation import validate_schema
from kora.ir.standard_output_preparation import prepare_standard_output
from kora.ir.structured_schema_evaluation_policy import PARAMETERS, POLICY
from kora.ir.structured_schema_preparation import prepare_structured_schema_input
from kora.protocols.effective_artifact_type import EffectiveRefusal
from tests.api.deployment_cases import skeleton_ir
from tests.engine.graph_inventory_cases import (
    canonical_size,
    complete_inventory,
    entries,
    inventory_arguments,
    mixed_document,
)
from tests.engine.graph_output_cases import LIMIT, child, output_document
from tests.engine.graph_schema_cases import declaration
from tests.support.output_bindings import publication_binding


def calls(profile: cProfile.Profile, name: str) -> int:
    return sum(
        entry.callcount
        for entry in profile.getstats()
        if not isinstance(entry.code, str) and entry.code.co_name == name
    )


@contextmanager
def observe_calls(owners: tuple[CodeType, ...]) -> Generator[list[int]]:
    if sys.getprofile() is not None:
        raise RuntimeError("source-pass observer already active")
    counts = [0] * len(owners)

    def observe(frame: FrameType, event: str, argument: object) -> None:
        if event != "call":
            return
        code = frame.f_code
        for index, owner in enumerate(owners):
            if code is owner:
                counts[index] += 1
                return

    try:
        sys.setprofile(observe)
        yield counts
    finally:
        sys.setprofile(None)


def test_complete_inventory_preserves_mixed_root_and_unused_body_leaves() -> None:
    arguments = inventory_arguments(mixed_document())

    text = complete_inventory(arguments)
    saved = entries(text)
    restored = read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)
    leaves: list[GraphOutputContract | GraphOutputRefusal] = []
    for record in saved:
        result = (
            build_graph_output_contract(
                *arguments,
                record["path"],
                max_encoded_bytes=LIMIT,
                binding=publication_binding(),
            )
            if child(record, "contract")["declared_type"] == "StructuredOutput"
            else build_graph_native_output_contract(
                *arguments,
                record["path"],
                max_encoded_bytes=LIMIT,
            )
        )
        leaves.append(result)

    paths = [record["path"] for record in saved]
    assert paths == [
        ["graph", "nodes", "command", "outputs", "result"],
        ["graph", "nodes", "command", "outputs", "value"],
        ["graph", "nodes", "producer", "outputs", "publication"],
        ["graph", "nodes", "producer", "outputs", "session"],
        ["graph", "nodes", "producer", "outputs", "value"],
        ["graph", "subgraphs", "unused", "nodes", "approve", "outputs", "response"],
        ["graph", "subgraphs", "unused", "nodes", "wait", "outputs", "event"],
    ]
    assert restored == text
    for record, leaf in zip(saved, leaves, strict=True):
        assert list(record) == ["path", "contract", "contract_digest"]
        assert isinstance(leaf, GraphOutputContract)
        assert record["contract_digest"] == leaf.digest
        assert render_object(record["contract"], TextBudget(LIMIT)) == leaf.text
    default = child(saved[5], "contract", "inline_schema")
    assert default["origin"] == "approval_form_default"


def test_claim_inventory_checks_shared_sources_once() -> None:
    arguments = inventory_arguments(skeleton_ir())
    text = complete_inventory(arguments)
    saved = entries(text)
    owners = (
        graph_types.read_graph_type_contracts.__code__,
        validate_output_schemas.__code__,
        derive_native_output.__code__,
        prepare_standard_output.__code__,
    )

    with observe_calls(owners) as counts:
        restored = read_graph_output_inventory(
            *arguments, saved, max_encoded_bytes=LIMIT
        )

    assert len(saved) == 4
    assert restored == text
    assert counts == [1, 1, 2, 2]


def test_publication_checks_shared_sources_once_and_prepares_every_output() -> None:
    arguments = inventory_arguments(skeleton_ir())
    binding = publication_binding()
    owners = (
        graph_types.read_graph_type_contracts.__code__,
        validate_output_schemas.__code__,
        derive_native_output.__code__,
        prepare_installed_graph_schema.__code__,
        prepare_standard_output.__code__,
    )

    with observe_calls(owners) as counts:
        text = build_graph_output_inventory(
            *arguments, binding=binding, max_encoded_bytes=LIMIT
        )
    cast(JsonObject, arguments[1][0])["builtin_revision"] = "2"
    with pytest.raises(GraphValueRejected) as failure:
        build_graph_output_inventory(
            *arguments, binding=binding, max_encoded_bytes=LIMIT
        )

    assert isinstance(text, str)
    assert counts == [1, 1, 2, 2, 2]
    assert failure.value.reason is GraphValueFailure.INVALID
    assert not isinstance(failure.value, OutputInventoryExceeded)


def test_inventory_limits_repeated_type_work_even_with_small_contracts() -> None:
    raw = output_document("command")
    child(raw, "type_contracts")["example/Unrelated"] = declaration(
        {"description": "x" * 24_000}
    )
    graph = child(raw, "graph")
    producer = child(graph, "nodes", "producer")
    graph["nodes"] = {f"step{i}": producer for i in range(8)}
    arguments = inventory_arguments(raw)
    binding = publication_binding()
    text = complete_inventory(arguments)
    saved = entries(text)
    types = canonical_size(arguments[1])
    paths = sum(canonical_size(entry["path"]) for entry in saved)
    exact = 4 * len(arguments[0]) + (3 + len(saved)) * types + paths
    owners = (derive_native_output.__code__, prepare_standard_output.__code__)

    built = build_graph_output_inventory(
        *arguments, binding=binding, max_encoded_bytes=exact
    )
    restored = read_graph_output_inventory(*arguments, saved, max_encoded_bytes=exact)
    with (
        pytest.raises(OutputInventoryExceeded) as build,
        observe_calls(owners) as writes,
    ):
        build_graph_output_inventory(
            *arguments, binding=binding, max_encoded_bytes=exact - 1
        )
    with pytest.raises(GraphValueRejected) as read, observe_calls(owners) as reads:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=exact - 1)

    assert 3 * (len(arguments[0]) + types) + 2 * (paths + len(text)) < exact
    assert built == restored == text
    assert build.value.reason is read.value.reason is GraphValueFailure.BUDGET
    assert not isinstance(read.value, OutputInventoryExceeded)
    assert writes == reads == [8, 7]


def test_shared_sources_still_charge_the_entire_comparison_copy() -> None:
    arguments = inventory_arguments(skeleton_ir())
    binding = publication_binding()
    text = complete_inventory(arguments)
    saved = entries(text)
    source = len(arguments[0]) + canonical_size(arguments[1])
    paths = sum(canonical_size(entry["path"]) for entry in saved)
    exact = 3 * source + 2 * paths + 2 * len(text) + VIEW_BYTES

    built = build_graph_output_inventory(
        *arguments, binding=binding, max_encoded_bytes=exact
    )
    restored = read_graph_output_inventory(*arguments, saved, max_encoded_bytes=exact)
    with pytest.raises(OutputInventoryExceeded) as short:
        build_graph_output_inventory(
            *arguments, binding=binding, max_encoded_bytes=exact - 1
        )
    with pytest.raises(GraphValueRejected) as read:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=exact - 1)

    assert len(saved) == 4
    assert (len(saved) + 1) * source + paths < exact
    assert built == restored == text
    assert short.value.reason is read.value.reason is GraphValueFailure.BUDGET
    assert type(read.value) is GraphValueRejected


@pytest.mark.parametrize("value", [{"n": 1 << 20_000}, {"v": [1, 2, 3]}, {"a": {}}])
def test_budget_failure_origin_survives_nested_encoding(value: JsonObject) -> None:
    limit = 6 if "n" not in value else 100
    ordinary = TextBudget(limit)
    publication = TextBudget(limit, exhausted=OutputInventoryExceeded)

    with pytest.raises(GraphValueRejected) as direct:
        render_object(value, ordinary, sort_keys=True)
    with pytest.raises(GraphValueRejected) as nested:
        array_text([value], TextBudget(limit))
    with pytest.raises(OutputInventoryExceeded) as author:
        array_text([value], publication)

    assert type(direct.value) is type(nested.value) is GraphValueRejected
    assert direct.value.reason is nested.value.reason is GraphValueFailure.BUDGET
    assert author.value.reason is GraphValueFailure.BUDGET


def test_failed_type_verification_is_not_publication_exhaustion() -> None:
    ir, _ = inventory_arguments(output_document("command"))
    binding = publication_binding()

    with pytest.raises(GraphValueRejected) as failure:
        build_graph_output_inventory(ir, [], binding=binding, max_encoded_bytes=LIMIT)

    assert type(failure.value) is GraphValueRejected
    assert failure.value.reason is GraphValueFailure.BUDGET


@pytest.mark.parametrize("limit", [False, True, 0, -1])
def test_invalid_inventory_limits_are_not_author_failures(limit: int) -> None:
    arguments = inventory_arguments(output_document("command"))
    binding = publication_binding()

    with pytest.raises(GraphValueRejected) as failure:
        build_graph_output_inventory(
            *arguments, binding=binding, max_encoded_bytes=limit
        )

    assert type(failure.value) is GraphValueRejected
    assert failure.value.reason is GraphValueFailure.BUDGET


def test_empty_output_scratch_is_publication_exhaustion() -> None:
    arguments = inventory_arguments(output_document("wait_event"))
    saved = entries(complete_inventory(arguments))
    source = len(arguments[0]) + canonical_size(arguments[1])
    path = canonical_size(saved[0]["path"])
    framing = len('[{"path":,"contract":,"contract_digest":""}]') + 64
    limit = 2 * source + 3 * path + framing
    binding = publication_binding()

    with pytest.raises(OutputInventoryExceeded) as failure:
        build_graph_output_inventory(
            *arguments, binding=binding, max_encoded_bytes=limit
        )

    assert failure.value.reason is GraphValueFailure.BUDGET


def test_restoring_mixed_outputs_reads_source_records_once_per_inventory_read() -> None:
    arguments = inventory_arguments(mixed_document())
    text = complete_inventory(arguments)
    saved = entries(text)
    owners = (read_output_source_records.__code__,)

    with observe_calls(owners) as counts:
        first = read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)
        second = read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)

    assert first == second == text
    assert counts == [2]


def test_inventory_restores_structured_outputs_without_recapturing_types() -> None:
    arguments = inventory_arguments(mixed_document())
    text = complete_inventory(arguments)
    saved = entries(text)
    profile = cProfile.Profile()

    restored = profile.runcall(
        read_graph_output_inventory, *arguments, saved, max_encoded_bytes=LIMIT
    )

    assert restored == text
    assert calls(profile, "prepare_standard_output") == 4
    assert calls(profile, "read_graph_type_contracts") == 1
    assert not any(
        call.code is array_text.__code__
        for entry in profile.getstats()
        if entry.code is admit_inputs.__code__
        for call in entry.calls or []
    )


def test_saved_array_uses_canonical_codec_and_preserves_iterative_fallback() -> None:
    text = '[{"key":[1,1.0,-0.0,"\\u00e9"]}]'
    deep = "[" * 1500 + "7" + "]" * 1500
    large = "[" + "9" * 5000 + "]"
    profile = cProfile.Profile()

    decoded = profile.runcall(saved_array, text)
    nested = saved_array(deep)
    number = saved_array(large)

    assert array_text(decoded, TextBudget(len(text))) == text
    assert not any(
        entry.code is ObjectReader.object.__code__ for entry in profile.getstats()
    )
    assert array_text(nested, TextBudget(len(deep))) == deep
    assert number == [10**5000 - 1]


@pytest.mark.parametrize("member", ['{"key":1,"\\u006bey":2}', "NaN", "1e999", "1, 2"])
def test_saved_array_preserves_strict_decoding(member: str) -> None:
    text = "[" + member + "]"

    with pytest.raises(GraphValueRejected) as refused:
        saved_array(text)

    assert refused.value.reason is GraphValueFailure.INVALID


def test_saved_inventory_preserves_late_policy_refusal_before_digest_comparison() -> (
    None
):
    arguments = inventory_arguments(skeleton_ir())
    saved = entries(complete_inventory(arguments))
    assert child(saved[0], "contract")["declared_type"] == "AgentSession"
    structured = next(
        record
        for record in saved[1:]
        if "schema_validation" in child(record, "contract")
    )
    saved[0]["contract_digest"] = "0" * 64
    child(structured, "contract", "schema_validation")["policy"] = "unavailable"

    with pytest.raises(GraphValueRejected) as failure:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)

    assert failure.value.reason is GraphValueFailure.VERSION


def test_inventory_rechecks_type_contracts_on_each_read() -> None:
    arguments = inventory_arguments(output_document("command"))
    saved = entries(complete_inventory(arguments))
    read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)
    cast(JsonObject, arguments[1][0])["builtin_revision"] = "2"

    with pytest.raises(GraphValueRejected) as failure:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)

    assert failure.value.reason is GraphValueFailure.INVALID


def test_inventory_uses_saved_structured_ancestry() -> None:
    raw = output_document()
    child(raw, "type_contracts")["example/Specific"] = declaration({"type": "string"})
    child(raw, "graph", "nodes", "producer", "outputs", "value")["type"] = (
        "example/Specific"
    )
    arguments = inventory_arguments(raw)

    text = complete_inventory(arguments)

    contract = child(entries(text)[1], "contract")
    assert contract["declared_type"] == "example/Specific"
    assert contract["constraints"] == [
        {"kind": "type_schema", "name": "StructuredOutput"},
        {"kind": "type_schema", "name": "example/Specific"},
    ]


@pytest.mark.parametrize("nested", [False, True])
def test_empty_inventory_still_requires_real_document_and_types(nested: bool) -> None:
    raw = output_document()
    graph = child(raw, "graph")
    graph["nodes"] = {"timer": {"kind": "timer", "config": {"duration": "0s"}}}
    if nested:
        graph["subgraphs"] = {"body": {"nodes": graph["nodes"], "outputs": {}}}
    raw["type_contracts"] = {}
    arguments = inventory_arguments(raw)
    exact = len(arguments[0]) + canonical_size(arguments[1]) + 2
    profile = cProfile.Profile()

    text = profile.runcall(
        build_graph_output_inventory,
        *arguments,
        max_encoded_bytes=exact + 2,
        binding=publication_binding(),
    )
    restored = read_graph_output_inventory(*arguments, [], max_encoded_bytes=exact + 2)
    with pytest.raises(OutputInventoryExceeded) as failure:
        build_graph_output_inventory(
            *arguments, max_encoded_bytes=exact - 1, binding=publication_binding()
        )
    with pytest.raises(OutputInventoryExceeded) as short:
        build_graph_output_inventory(
            *arguments, max_encoded_bytes=exact + 1, binding=publication_binding()
        )
    with pytest.raises(GraphValueRejected) as read:
        read_graph_output_inventory(*arguments, [], max_encoded_bytes=exact + 1)

    assert text == restored == "[]"
    assert failure.value.reason is GraphValueFailure.BUDGET
    assert short.value.reason is read.value.reason is GraphValueFailure.BUDGET
    assert not isinstance(read.value, OutputInventoryExceeded)
    assert calls(profile, "read_document") == 2
    assert calls(profile, "read_graph_type_contracts") == 1
    assert calls(profile, "validate_output_schemas") == 1


@pytest.mark.parametrize("mode", ["missing_role", "missing_types", "altered_types"])
def test_empty_saved_inventory_cannot_hide_source_failures(mode: str) -> None:
    arguments = inventory_arguments(output_document())
    raw = ObjectReader(arguments[0]).object()
    types = arguments[1]
    if mode == "missing_role":
        child(raw, "graph", "nodes", "producer")["outputs"] = {}
    elif mode == "missing_types":
        types = []
    else:
        cast(JsonObject, types[0])["schema"] = {}
    text = render_object(raw, TextBudget(LIMIT))

    with pytest.raises(GraphValueRejected) as failure:
        read_graph_output_inventory(text, types, [], max_encoded_bytes=LIMIT)

    assert failure.value.reason is (
        GraphValueFailure.INVALID
        if mode == "missing_role"
        else GraphValueFailure.BUDGET
    )


@pytest.mark.parametrize(
    "mode",
    [
        "missing",
        "extra",
        "duplicate",
        "order",
        "member_order",
        "extra_member",
        "path",
        "digest",
        "rehash",
        "swap",
    ],
)
def test_inventory_reader_refuses_changed_association(mode: str) -> None:
    arguments = inventory_arguments(output_document("command"))
    saved = entries(complete_inventory(arguments))
    if mode == "missing":
        saved.pop()
    elif mode == "extra":
        extra = dict(saved[0])
        extra["path"] = ["graph", "nodes", "absent", "outputs", "result"]
        saved.append(extra)
    elif mode == "duplicate":
        saved.append(dict(saved[0]))
    elif mode == "order":
        saved.reverse()
    elif mode == "member_order":
        saved[0] = dict(reversed(saved[0].items()))
    elif mode == "extra_member":
        saved[0]["extra"] = None
    elif mode == "path":
        saved[0]["path"] = ["graph", "nodes", "producer.result", "outputs", "result"]
    elif mode == "digest":
        saved[0]["contract_digest"] = "F" * 64
    elif mode == "rehash":
        child(saved[0], "contract")["declared_type"] = "VcsRef"
        changed = render_object(saved[0]["contract"], TextBudget(LIMIT))
        saved[0]["contract_digest"] = hashlib.sha256(
            changed.encode("ascii")
        ).hexdigest()
    else:
        saved[0]["contract"], saved[1]["contract"] = (
            saved[1]["contract"],
            saved[0]["contract"],
        )
        saved[0]["contract_digest"], saved[1]["contract_digest"] = (
            saved[1]["contract_digest"],
            saved[0]["contract_digest"],
        )

    with pytest.raises(GraphValueRejected) as failure:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)

    assert failure.value.reason is GraphValueFailure.INVALID


def repeated_native_document(kind: str) -> JsonObject:
    raw = output_document(kind)
    node = child(raw, "graph", "nodes", "producer")
    child(node, "outputs").pop("value")
    if kind == "command":
        child(node, "config").pop("output_file")
    child(raw, "graph")["subgraphs"] = {"body": {"nodes": {kind: node}}}
    return raw


@pytest.mark.parametrize("kind", ["agent", "command"])
def test_equal_native_contracts_keep_separate_declarations(kind: str) -> None:
    arguments = inventory_arguments(repeated_native_document(kind))
    text = complete_inventory(arguments)
    saved = entries(text)
    saved[0]["contract"], saved[1]["contract"] = (
        saved[1]["contract"],
        saved[0]["contract"],
    )
    owners = (
        native_output_type.__code__,
        general_closure.__code__,
        published_object.__code__,
        GraphOutputContract.from_text.__code__,
    )

    with observe_calls(owners) as publication:
        rebuilt = complete_inventory(arguments)
    with observe_calls(owners) as first:
        restored = read_graph_output_inventory(
            *arguments, saved, max_encoded_bytes=LIMIT
        )
    with observe_calls(owners) as second:
        reread = read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)

    assert rebuilt == restored == reread == text
    assert publication == first == second == [2, 1, 2 if kind == "agent" else 0, 2]
    assert saved[0]["path"] != saved[1]["path"]
    assert saved[0]["contract_digest"] == saved[1]["contract_digest"]


@pytest.mark.parametrize("change", ["digest", "contract", "rehash", "late_policy"])
def test_second_native_entry_requires_exact_text_and_digest(change: str) -> None:
    raw = repeated_native_document("agent")
    child(raw, "graph", "subgraphs", "body", "nodes")["wait"] = child(
        output_document("wait_event"), "graph", "nodes", "producer"
    )
    arguments = inventory_arguments(raw)
    saved = entries(complete_inventory(arguments))
    if change in {"digest", "late_policy"}:
        saved[1]["contract_digest"] = "0" * 64
        if change == "late_policy":
            child(saved[2], "contract", "schema_validation")["policy"] = "unavailable"
    else:
        child(saved[1], "contract", "checker")["policy"] = {}
        if change == "rehash":
            text = render_object(saved[1]["contract"], TextBudget(LIMIT))
            saved[1]["contract_digest"] = hashlib.sha256(
                text.encode("ascii")
            ).hexdigest()

    with pytest.raises(GraphValueRejected) as failure:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=LIMIT)

    assert failure.value.reason is (
        GraphValueFailure.VERSION
        if change == "late_policy"
        else GraphValueFailure.INVALID
    )


@pytest.mark.parametrize("kind", ["agent", "command"])
def test_second_native_entry_charges_full_budget_before_comparison(kind: str) -> None:
    arguments = inventory_arguments(repeated_native_document(kind))
    text = complete_inventory(arguments)
    saved = entries(text)
    source = len(arguments[0]) + canonical_size(arguments[1])
    paths = sum(canonical_size(entry["path"]) for entry in saved)
    views = 2 * VIEW_BYTES if kind == "agent" else 0
    exact = 3 * source + 2 * paths + 2 * len(text) + views
    corrupt = entries(text)
    corrupt[1]["contract_digest"] = "0" * 64
    owners = (GraphOutputContract.from_text.__code__,)

    restored = read_graph_output_inventory(*arguments, saved, max_encoded_bytes=exact)
    with pytest.raises(GraphValueRejected) as short, observe_calls(owners) as digests:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=exact - 1)
    with pytest.raises(GraphValueRejected) as both:
        read_graph_output_inventory(*arguments, corrupt, max_encoded_bytes=exact - 1)

    assert restored == text
    assert digests == [1]
    assert short.value.reason is both.value.reason is GraphValueFailure.BUDGET


def test_second_native_role_checked_after_view_charge_before_digest() -> None:
    raw = repeated_native_document("agent")
    saved = entries(complete_inventory(inventory_arguments(raw)))
    saved[1]["contract_digest"] = "0" * 64
    nodes = child(raw, "graph", "subgraphs", "body", "nodes")
    nodes["agent"] = {
        "kind": "timer",
        "config": {"duration": "0s"},
        "outputs": child(nodes, "agent", "outputs"),
    }
    arguments = inventory_arguments(raw)
    source = len(arguments[0]) + canonical_size(arguments[1])
    paths = sum(canonical_size(entry["path"]) for entry in saved)
    exact = 3 * source + 2 * paths + 2 * canonical_size(saved) + 2 * VIEW_BYTES
    through_view = exact - canonical_size(saved[1]["contract"])

    with pytest.raises(GraphValueRejected) as short:
        read_graph_output_inventory(
            *arguments, saved, max_encoded_bytes=through_view - 1
        )
    with pytest.raises(GraphValueRejected) as invalid_role:
        read_graph_output_inventory(*arguments, saved, max_encoded_bytes=through_view)
    with pytest.raises(GraphValueRejected) as invalid_publication:
        build_graph_output_inventory(
            *arguments, max_encoded_bytes=exact, binding=publication_binding()
        )

    assert short.value.reason is GraphValueFailure.BUDGET
    assert invalid_role.value.reason is invalid_publication.value.reason
    assert invalid_role.value.reason is GraphValueFailure.VERSION


@pytest.mark.parametrize("mode", ["list", "native_inline", "native_custom", "export"])
def test_unsupported_late_output_refuses_complete_inventory(mode: str) -> None:
    raw = output_document()
    outputs = child(raw, "graph", "nodes", "producer", "outputs")
    if mode == "list":
        outputs["z_later"] = {"type": "List[StructuredOutput]"}
    elif mode == "native_inline":
        child(raw, "type_contracts")["VcsRef"] = {"builtin_revision": "1"}
        outputs["z_later"] = {"type": "VcsRef", "schema": {}}
    elif mode == "native_custom":
        child(raw, "type_contracts")["example/Session"] = declaration(
            {}, "AgentSession"
        )
        outputs["z_later"] = {"type": "example/Session"}
    else:
        child(raw, "graph")["subgraphs"] = {
            "body": {
                "nodes": {
                    "wait": child(
                        output_document("wait_event"), "graph", "nodes", "producer"
                    )
                },
                "outputs": {
                    "export": {
                        "type": "StructuredOutput",
                        "from": "wait",
                        "output": "event",
                    }
                },
            }
        }
    arguments = inventory_arguments(raw)
    profile = cProfile.Profile()

    with pytest.raises(GraphValueRejected) as failure:
        profile.runcall(
            build_graph_output_inventory,
            *arguments,
            max_encoded_bytes=LIMIT,
            binding=publication_binding(),
        )

    assert failure.value.reason is GraphValueFailure.VERSION
    assert calls(profile, "derive_output") == 1 + (mode == "export")
    assert calls(profile, "derive_native_output") == 1 + (mode == "native_inline")


@pytest.mark.parametrize(
    "schema", [{"pattern": "a"}, {"$ref": "#"}, {"description": "\ud800"}]
)
def test_inventory_preserves_real_preparation_refusal(schema: JsonObject) -> None:
    raw = output_document()
    child(raw, "graph", "nodes", "producer", "outputs", "value")["schema"] = schema
    child(raw, "graph", "nodes")["z_later"] = child(
        output_document("wait_event"), "graph", "nodes", "producer"
    )
    arguments = inventory_arguments(raw)
    profile = cProfile.Profile()

    result = profile.runcall(
        build_graph_output_inventory,
        *arguments,
        max_encoded_bytes=LIMIT,
        binding=publication_binding(),
    )
    with pytest.raises(GraphValueRejected) as missing:
        read_graph_output_inventory(*arguments, [], max_encoded_bytes=LIMIT)

    assert isinstance(result, EffectiveRefusal)
    assert missing.value.reason is GraphValueFailure.INVALID
    assert calls(profile, "derive_output") == 1
    assert calls(profile, "prepare_installed_graph_schema") == 1


@pytest.mark.parametrize("kind", ["agent", "command", "human_input", "wait_event"])
def test_inventory_exact_cumulative_budget_and_source_passes(kind: str) -> None:
    raw = output_document(kind)
    raw["x-unrelated"] = "x" * 8192
    child(raw, "type_contracts")["example/Unrelated"] = declaration(
        {"description": "x" * 4096}
    )
    arguments = inventory_arguments(raw)
    text = complete_inventory(arguments)
    saved = entries(text)
    source = len(arguments[0]) + canonical_size(arguments[1])
    paths = sum(canonical_size(entry["path"]) for entry in saved)
    exact = (
        source
        + paths
        + len(text)
        + len(saved) * source
        + paths
        + (VIEW_BYTES if kind == "agent" else 0)
    )
    owners = (
        graph_types.read_document.__code__,
        graph_types.read_graph_type_contracts.__code__,
        validate_output_schemas.__code__,
        prepare_installed_graph_schema.__code__,
    )

    with observe_calls(owners) as counts:
        actual = build_graph_output_inventory(
            *arguments,
            max_encoded_bytes=exact + len(text),
            binding=publication_binding(),
        )
    restored = read_graph_output_inventory(
        *arguments, saved, max_encoded_bytes=exact + len(text)
    )
    with pytest.raises(OutputInventoryExceeded) as failure:
        build_graph_output_inventory(
            *arguments, max_encoded_bytes=exact - 1, binding=publication_binding()
        )
    with pytest.raises(OutputInventoryExceeded) as short:
        build_graph_output_inventory(
            *arguments,
            max_encoded_bytes=exact + len(text) - 1,
            binding=publication_binding(),
        )
    with pytest.raises(GraphValueRejected) as reader_failure:
        read_graph_output_inventory(
            *arguments, saved, max_encoded_bytes=exact + len(text) - 1
        )
    saved.clear()
    arguments[1].clear()

    assert actual == restored == text
    assert len(entries(text)) == (2 if kind in {"agent", "command"} else 1)
    assert (
        failure.value.reason is reader_failure.value.reason is GraphValueFailure.BUDGET
    )
    document_reads, type_reads, output_passes, preparations = counts
    assert short.value.reason is GraphValueFailure.BUDGET
    assert not isinstance(reader_failure.value, OutputInventoryExceeded)
    assert document_reads == 2
    assert type_reads == 1
    assert output_passes == 1
    assert preparations == 1


@pytest.mark.parametrize("stage", ["saved", "first", "second"])
def test_inventory_admits_before_any_unpaid_leaf(stage: str) -> None:
    arguments = inventory_arguments(output_document("command"))
    text = complete_inventory(arguments)
    saved = entries(text)
    source = len(arguments[0]) + canonical_size(arguments[1])
    paths = sum(canonical_size(entry["path"]) for entry in saved)
    framing = len('{"path":,"contract":,"contract_digest":""}') + 64
    first_path = canonical_size(saved[0]["path"])
    limit = source + paths + 2 + framing + first_path + source + first_path - 1
    if stage == "saved":
        limit = source + len(text) - 1
    elif stage == "second":
        limit += 1 + len(render_object(saved[0]["contract"], TextBudget(LIMIT)))
        second_path = canonical_size(saved[1]["path"])
        limit += 1 + framing + second_path + source + second_path - 1
    profile = cProfile.Profile()

    if stage == "saved":
        with pytest.raises(GraphValueRejected) as failure:
            profile.runcall(
                read_graph_output_inventory, *arguments, saved, max_encoded_bytes=limit
            )
    else:
        with pytest.raises(GraphValueRejected) as failure:
            profile.runcall(
                build_graph_output_inventory,
                *arguments,
                max_encoded_bytes=limit,
                binding=publication_binding(),
            )

    assert failure.value.reason is GraphValueFailure.BUDGET
    assert isinstance(failure.value, OutputInventoryExceeded) is (stage != "saved")
    assert calls(profile, "derive_native_output") == (stage == "second")
    assert calls(profile, "derive_output") == 0
    if stage == "saved":
        assert calls(profile, "read_document") == 0


@pytest.mark.parametrize(
    "mode", ["noncanonical", "foreign", "collision", "cycle", "tuple"]
)
def test_inventory_capture_refuses_ambiguous_or_foreign_input(mode: str) -> None:
    arguments = inventory_arguments(output_document("command"))
    text = complete_inventory(arguments)
    saved: object = entries(text)
    ir = arguments[0]
    if mode == "noncanonical":
        ir = ir.replace('"ir_version":', '"ir_version": ')
    elif mode == "foreign":
        saved = [object()]
    elif mode == "collision":
        saved = [{"\U0001f600": 1, "\ud83d\ude00": 2}]
    elif mode == "cycle":
        cyclic: list[object] = []
        cyclic.append(cyclic)
        saved = cyclic
    else:
        saved = tuple(entries(text))

    with pytest.raises(GraphValueRejected) as failure:
        read_graph_output_inventory(ir, arguments[1], saved, max_encoded_bytes=LIMIT)

    assert failure.value.reason is GraphValueFailure.INVALID


def test_observer_counts_exact_code_including_recursive_entries() -> None:
    def visit(depth: int) -> int:
        return 0 if depth == 0 else 1 + visit(depth - 1)

    class Other:
        @staticmethod
        def visit(depth: int) -> int:
            return depth

    with observe_calls((visit.__code__,)) as counts:
        result = visit(2) + visit(0) + Other.visit(1)

    assert result == 3
    assert counts == [4]
    assert sys.getprofile() is None


def test_observer_preserves_occupied_slot_and_clears_after_refusal() -> None:
    arguments = inventory_arguments(output_document("command"))
    owners = (graph_types.read_document.__code__,)

    with observe_calls(owners):
        incumbent: object = sys.getprofile()
        with (
            pytest.raises(RuntimeError, match="source-pass observer already active"),
            observe_calls(owners),
        ):
            pass
        after_nested: object = sys.getprofile()
    with pytest.raises(GraphValueRejected) as failure, observe_calls(owners):
        build_graph_output_inventory(
            *arguments, max_encoded_bytes=1, binding=publication_binding()
        )

    assert incumbent is not None
    assert incumbent is after_nested
    assert failure.value.reason is GraphValueFailure.BUDGET
    assert sys.getprofile() is None


def test_inventory_read_reuses_reference_free_inline_schemas_within_one_read() -> None:
    raw = output_document("agent")
    shared_schema: JsonObject = {
        "type": "object",
        "properties": {"answer": {"type": "string", "minLength": 1}},
        "required": ["answer"],
        "additionalProperties": False,
    }
    first_agent = child(raw, "graph", "nodes", "producer")
    child(first_agent, "outputs", "value")["schema"] = dict(shared_schema)
    child(first_agent, "config")["output_schema"] = dict(shared_schema)
    second_agent = output_document("agent")
    child(second_agent, "graph", "nodes", "producer", "outputs", "value")["schema"] = (
        dict(shared_schema)
    )
    child(raw, "graph", "nodes")["second"] = child(
        second_agent, "graph", "nodes", "producer"
    )
    human_one = output_document("human_input")
    human_two = output_document("human_input")
    child(raw, "graph", "nodes")["approve_one"] = child(
        human_one, "graph", "nodes", "producer"
    )
    child(raw, "graph", "nodes")["approve_two"] = child(
        human_two, "graph", "nodes", "producer"
    )
    arguments = inventory_arguments(raw)
    text = complete_inventory(arguments)
    saved = entries(text)
    owners = (
        validate_schema.__code__,
        prepare_standard_output.__code__,
    )

    with observe_calls(owners) as first_counts:
        first_restored = read_graph_output_inventory(
            *arguments, saved, max_encoded_bytes=LIMIT
        )
    with observe_calls(owners) as second_counts:
        second_restored = read_graph_output_inventory(
            *arguments, saved, max_encoded_bytes=LIMIT
        )

    assert first_restored == text
    assert second_restored == text
    assert first_counts == [2, 4]
    assert second_counts == [2, 4]


def test_inventory_read_never_reuses_inline_schemas_with_references() -> None:
    raw = output_document("agent")
    child(raw, "type_contracts")["example/Item"] = declaration({"type": "string"})
    referenced: JsonObject = {
        "type": "object",
        "properties": {"item": {"$ref": "urn:kora:artifact:example:Item#"}},
        "required": ["item"],
        "additionalProperties": False,
    }
    child(raw, "graph", "nodes", "producer", "outputs", "value")["schema"] = dict(
        referenced
    )
    peer = output_document("agent")
    child(peer, "graph", "nodes", "producer", "outputs", "value")["schema"] = dict(
        referenced
    )
    child(raw, "graph", "nodes")["second"] = child(peer, "graph", "nodes", "producer")
    arguments = inventory_arguments(raw)
    text = complete_inventory(arguments)
    saved = entries(text)
    owners = (validate_schema.__code__,)

    with observe_calls(owners) as counts:
        restored = read_graph_output_inventory(
            *arguments, saved, max_encoded_bytes=LIMIT
        )

    assert restored == text
    assert counts == [5]


def test_inventory_read_keeps_policy_digest_and_budget_precedence() -> None:
    raw = output_document("wait_event")
    shared_schema: JsonObject = {
        "type": "object",
        "properties": {"text": {"type": "string", "minLength": 1}},
        "additionalProperties": False,
    }
    child(raw, "graph", "nodes", "producer", "outputs", "event")["schema"] = dict(
        shared_schema
    )
    second = output_document("wait_event")
    child(second, "graph", "nodes", "producer", "outputs", "event")["schema"] = dict(
        shared_schema
    )
    child(raw, "graph", "nodes")["second"] = child(second, "graph", "nodes", "producer")
    arguments = inventory_arguments(raw)
    text = complete_inventory(arguments)
    tampered_digest = entries(text)
    tampered_digest[1]["contract_digest"] = "0" * 64
    unsupported_policy = entries(text)
    child(unsupported_policy[1], "contract", "schema_validation")["policy"] = (
        "kora.unsupported-policy.v9"
    )
    custom_policy = entries(text)
    child(custom_policy[1], "contract")["schema_validation"] = {
        "policy": POLICY,
        "parameters": dict(PARAMETERS),
    }
    custom_policy[1]["contract_digest"] = hashlib.sha256(
        render_object(custom_policy[1]["contract"], TextBudget(LIMIT)).encode("ascii")
    ).hexdigest()
    source_size = len(arguments[0]) + canonical_size(arguments[1])
    path_sizes = sum(canonical_size(entry["path"]) for entry in tampered_digest)
    exact_limit = (
        source_size * (len(tampered_digest) + 1) + 2 * path_sizes + 2 * len(text)
    )
    owners = (
        validate_schema.__code__,
        prepare_standard_output.__code__,
        prepare_structured_schema_input.__code__,
    )

    with pytest.raises(GraphValueRejected) as digest_error:
        read_graph_output_inventory(
            *arguments, tampered_digest, max_encoded_bytes=exact_limit
        )
    with pytest.raises(GraphValueRejected) as short_budget:
        read_graph_output_inventory(
            *arguments, tampered_digest, max_encoded_bytes=exact_limit - 1
        )
    with pytest.raises(GraphValueRejected) as policy_error:
        read_graph_output_inventory(
            *arguments, unsupported_policy, max_encoded_bytes=LIMIT
        )
    with observe_calls(owners) as mixed_counts:
        mixed_restored = read_graph_output_inventory(
            *arguments, custom_policy, max_encoded_bytes=LIMIT
        )

    assert len(tampered_digest) == 2
    assert digest_error.value.reason is GraphValueFailure.INVALID
    assert short_budget.value.reason is GraphValueFailure.BUDGET
    assert policy_error.value.reason is GraphValueFailure.VERSION
    assert isinstance(mixed_restored, str)
    assert entries(mixed_restored) == custom_policy
    assert mixed_counts == [1, 1, 1]

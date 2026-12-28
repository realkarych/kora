import json
from pathlib import Path

import pytest

from scripts.ci.lane_plan import (
    CHILDREN,
    MAXIMUM_LANES,
    TABLE,
    TARGET_MILLISECONDS,
    UBUNTU_MAXIMUM_LANES,
    Plan,
    PlanFailure,
    Record,
    Table,
    assign,
    estimates,
    general_lane_limit,
    identity,
    load_table,
    minimum_plan,
    module_of,
    packing_items,
    parsed_table,
    projected_lanes,
    recorded_table,
    table_text,
)
from tests.measurements.storage_evidence_common import EvidenceFailure
from tests.scaffold_evidence import validated_collection

REVISION = "c" * 40


def module_nodes(module: str, count: int) -> list[str]:
    return [f"{module}::test_value[{index}]" for index in range(count)]


def placed(plan: Plan) -> list[str]:
    return [node for lane in plan for child in lane for node in child.nodes]


def owners(plan: Plan, module: str) -> set[tuple[int, int]]:
    return {
        (lane_index, child_index)
        for lane_index, lane in enumerate(plan)
        for child_index, child in enumerate(lane)
        if any(module_of(node) == module for node in child.nodes)
    }


def uniform_suite(modules: int) -> tuple[list[str], dict[str, Record]]:
    names = [f"tests/test_module_{index:02d}.py" for index in range(modules)]
    nodes = [node for name in names for node in module_nodes(name, 2)]
    return nodes, {name: Record(100, 2) for name in names}


def test_assignment_places_every_collected_test_exactly_once() -> None:
    nodes = [
        *module_nodes("tests/test_large.py", 40),
        *module_nodes("tests/test_medium.py", 9),
        *module_nodes("tests/test_new.py", 5),
        *module_nodes("tests/api/test_small.py", 3),
    ]
    durations = {
        "tests/test_large.py": Record(4000, 40),
        "tests/test_medium.py": Record(900, 9),
        "tests/api/test_small.py": Record(30, 3),
    }

    plan = assign(nodes, durations, 2, 3, 1000)

    assert sorted(placed(plan)) == sorted(nodes)
    assert all(child.nodes for lane in plan for child in lane)
    assert [len(lane) for lane in plan] == [3, 3]


def test_lane_count_is_the_fewest_lanes_that_keep_every_child_within_target() -> None:
    nodes, durations = uniform_suite(12)

    within = minimum_plan(nodes, durations, 3, 200)

    lanes = len(within)
    fewer = assign(nodes, durations, lanes - 1, 3, 200)
    assert lanes == 2
    assert max(child.milliseconds for lane in within for child in lane) <= 200
    assert max(child.milliseconds for lane in fewer for child in lane) > 200


def test_module_above_the_target_is_split_across_children() -> None:
    nodes = [
        *module_nodes("tests/test_large.py", 6),
        *module_nodes("tests/test_small.py", 3),
    ]
    durations = {
        "tests/test_large.py": Record(600, 6),
        "tests/test_small.py": Record(30, 3),
    }

    plan = assign(nodes, durations, 1, 3, 250)

    assert owners(plan, "tests/test_large.py") == {(0, 0), (0, 1), (0, 2)}
    assert len(owners(plan, "tests/test_small.py")) == 1
    assert [child.milliseconds for child in plan[0]] == [230, 200, 200]


def test_oversized_module_is_split_into_contiguous_chunks_of_sorted_tests() -> None:
    large = module_nodes("tests/test_large.py", 10)
    small = module_nodes("tests/test_small.py", 3)
    durations = {
        "tests/test_large.py": Record(1000, 10),
        "tests/test_small.py": Record(30, 3),
    }

    items = packing_items(
        estimates([*small, *reversed(large)], durations), durations, 300
    )

    assert [item.nodes for item in items] == [
        tuple(large[2:5]),
        tuple(large[7:10]),
        tuple(large[0:2]),
        tuple(large[5:7]),
        tuple(small),
    ]
    assert [item.estimate for item in items] == [300, 300, 200, 200, 30]


def contiguous(nodes: list[str], part: tuple[str, ...]) -> bool:
    start = nodes.index(part[0])
    return part == tuple(nodes[start : start + len(part)])


@pytest.mark.parametrize(
    ("tests", "milliseconds", "sizes"),
    [(87, 6151, [29, 29, 29]), (7, 100_000, [1, 2, 2, 2]), (5, 100_000, [1, 2, 2])],
)
def test_every_chunk_of_an_oversized_module_stays_within_the_target(
    tests: int, milliseconds: int, sizes: list[int]
) -> None:
    nodes = [f"tests/test_large.py::test_value[{index:03d}]" for index in range(tests)]
    fillers = [f"tests/test_filler_{index:02d}.py::test_value" for index in range(10)]
    durations = {
        "tests/test_large.py": Record(tests * milliseconds, tests),
        **{module_of(node): Record(10_000, 1) for node in fillers},
    }

    items = packing_items(estimates(nodes, durations), durations, TARGET_MILLISECONDS)
    plan = minimum_plan([*nodes, *fillers], durations)

    assert sorted(len(item.nodes) for item in items) == sizes
    assert all(contiguous(nodes, item.nodes) for item in items)
    assert all(
        item.estimate <= TARGET_MILLISECONDS or len(item.nodes) == 1 for item in items
    )
    assert all(
        child.milliseconds <= TARGET_MILLISECONDS or len(child.nodes) == 1
        for lane in plan
        for child in lane
    )


def test_unknown_modules_use_the_90th_percentile_and_known_modules_scale() -> None:
    durations = {
        f"tests/test_recorded_{rate}.py": Record(rate * 2, 2)
        for rate in (10, 1, 8, 2, 7, 3, 6, 4, 9, 5)
    }
    known = [node for module in durations for node in module_nodes(module, 4)]
    unknown = module_nodes("tests/test_new.py", 2)

    estimated = estimates([*known, *unknown], durations)

    assert [estimated[node] for node in unknown] == [9, 9]
    for rate in range(1, 11):
        assert [
            estimated[node]
            for node in module_nodes(f"tests/test_recorded_{rate}.py", 4)
        ] == [rate] * 4


@pytest.mark.parametrize(("fast_count", "rate"), [(170, 10), (169, 900), (90, 900)])
def test_unknown_module_weights_cap_test_count_at_the_mean_module_size(
    fast_count: int, rate: int
) -> None:
    durations = {
        "tests/test_large.py": Record(10 * fast_count, fast_count),
        "tests/test_slow.py": Record(9000, 10),
    }
    nodes = module_nodes("tests/test_new.py", 12)

    estimated = estimates(nodes, durations)

    assert estimated == dict.fromkeys(nodes, rate)


def test_unknown_modules_use_the_single_recorded_module_rate() -> None:
    durations = {"tests/test_recorded.py": Record(15, 2)}
    nodes = module_nodes("tests/test_new.py", 2)

    estimated = estimates(nodes, durations)

    assert [estimated[node] for node in nodes] == [8, 8]


def test_unrecorded_tests_spread_before_sharing_a_child() -> None:
    recorded = module_nodes("tests/test_existing.py", 2)
    new = module_nodes("tests/test_new.py", 3)
    durations = {
        "tests/test_existing.py": Record(80, 2),
        "tests/test_reference.py": Record(400, 40),
    }
    nodes = [*new, *recorded]

    plan = minimum_plan(nodes, durations, target=100)

    assert plan == assign(reversed(nodes), durations, 1, target=100)
    assert sorted(placed(plan)) == sorted(nodes)
    assert len(owners(plan, "tests/test_existing.py")) == 1
    assert all(len(child.nodes.intersection(new)) == 1 for child in plan[0])
    assert sorted(child.milliseconds for child in plan[0]) == [10, 10, 90]


@pytest.mark.parametrize("cost", [95, 150])
def test_spreading_new_tests_respects_full_and_oversized_children(cost: int) -> None:
    measured = "tests/test_expensive.py::test_case"
    durations = {
        module_of(measured): Record(cost, 1),
        "tests/test_reference.py": Record(400, 40),
    }
    nodes = [measured, *module_nodes("tests/test_new.py", 7)]

    plan = minimum_plan(nodes, durations, target=100)

    assert plan[0][0].nodes == {measured}
    assert sorted(placed(plan)) == sorted(nodes)
    assert [child.milliseconds for child in plan[0]] == [cost, 40, 30]


def test_unknown_module_percentile_preserves_ties_and_rounds_rates_up() -> None:
    durations = {
        f"tests/test_recorded_{index}.py": Record(milliseconds, 3)
        for index, milliseconds in enumerate((28, 1, 25, 4, 7, 10, 13, 16, 22, 23, 19))
    }
    nodes = [f"{module}::test_value" for module in durations]
    unknown = "tests/test_new.py::test_value"

    estimated = estimates([*nodes, unknown], durations)

    assert [estimated[node] for node in nodes] == [10, 1, 9, 2, 3, 4, 5, 6, 8, 8, 7]
    assert estimated[unknown] == 9


def test_estimates_refuse_an_empty_duration_table() -> None:
    nodes = module_nodes("tests/test_new.py", 2)

    with pytest.raises(PlanFailure, match="the duration table has no recorded tests"):
        estimates(nodes, {})


@pytest.mark.parametrize("order", ["reversed", "rotated", "interleaved"])
def test_assignment_is_independent_of_collection_order(order: str) -> None:
    nodes, durations = uniform_suite(17)
    nodes.extend(module_nodes("tests/test_unrecorded.py", 4))
    permuted = {
        "reversed": nodes[::-1],
        "rotated": nodes[7:] + nodes[:7],
        "interleaved": nodes[::2] + nodes[1::2],
    }[order]

    plan = assign(permuted, durations, 2, 3, 500)

    assert plan == assign(nodes, durations, 2, 3, 500)


def test_a_single_test_above_the_target_gets_a_child_of_its_own() -> None:
    short = [f"tests/test_short_{index:02d}.py" for index in range(30)]
    nodes = [
        "tests/test_long.py::test_value",
        *(f"{module}::test_value" for module in short),
    ]
    durations = {
        "tests/test_long.py": Record(500, 1),
        **{module: Record(10, 1) for module in short},
    }

    plan = minimum_plan(nodes, durations, 3, 100)

    assert len(plan) == 2
    assert plan[0][0].nodes == {"tests/test_long.py::test_value"}
    assert sorted(child.milliseconds for lane in plan for child in lane) == [
        *([60] * 5),
        500,
    ]


def test_forecast_can_show_growth_without_authorizing_extra_lanes() -> None:
    additional = UBUNTU_MAXIMUM_LANES + 1
    nodes, durations = uniform_suite(CHILDREN * additional)
    costs = {module: Record(TARGET_MILLISECONDS, 2) for module in durations}

    forecast = projected_lanes(estimates(nodes, costs), costs)
    with pytest.raises(PlanFailure, match="needs more than"):
        minimum_plan(nodes, costs, maximum_lanes=UBUNTU_MAXIMUM_LANES)

    assert forecast == str(additional)


def test_first_fit_counts_a_huge_single_case_as_one_slot() -> None:
    nodes = [f"tests/test_{i}.py::test_example" for i in range(3)]
    costs = {module_of(node): Record(20_000_000, 1) for node in nodes}

    plan = minimum_plan(nodes, costs)

    assert len(plan) == 1
    assert all(len(child.nodes) == 1 for child in plan[0])


def test_lane_limits_preserve_the_child_budget_and_supported_environments() -> None:
    limits = {
        "macos-15-3.11.18": 64,
        "macos-15-3.15.3": 26,
        "ubuntu-24.04-3.11.18": 88,
        "ubuntu-24.04-3.15.3": 88,
        "ubuntu-24.04-3.14.0": 26,
    }

    actual = {key: general_lane_limit(key) for key in limits}

    assert actual == limits
    assert (MAXIMUM_LANES, UBUNTU_MAXIMUM_LANES) == (64, 88)
    assert (CHILDREN, TARGET_MILLISECONDS) == (3, 210_000)


@pytest.mark.parametrize(
    ("required_lanes", "limit"),
    [
        (required, limit)
        for limit in (23, 26, 27, 30, 31, 38, 44, 64, 88)
        for required in range(22, limit + 1)
    ],
)
def test_lane_count_accepts_the_lanes_at_the_bound(
    required_lanes: int, limit: int
) -> None:
    nodes, durations = uniform_suite(3 * required_lanes)

    plan = minimum_plan(nodes, durations, 3, 100, maximum_lanes=limit)
    assigned = assign(nodes, durations, required_lanes, 3, 100, maximum_lanes=limit)

    assert plan == assigned
    assert len(plan) == required_lanes
    assert all(len(lane) == 3 for lane in plan)
    assert all(child.milliseconds == 100 for lane in plan for child in lane)
    assert sorted(placed(plan)) == sorted(nodes)


@pytest.mark.parametrize("limit", [23, 26, 27, 30, 31, 38, 44, 64, 88])
def test_lane_count_refuses_more_than_the_lane_bound(limit: int) -> None:
    nodes, durations = uniform_suite(3 * (limit + 1))

    with pytest.raises(PlanFailure) as failure:
        minimum_plan(nodes, durations, 3, 100, maximum_lanes=limit)

    assert str(failure.value) == f"the collection needs more than {limit} lanes"


@pytest.mark.parametrize(
    ("lanes", "children"), [(0, 3), (MAXIMUM_LANES + 1, 3), (1, 0)]
)
def test_assignment_refuses_an_invalid_shape(lanes: int, children: int) -> None:
    nodes, durations = uniform_suite(30)

    with pytest.raises(PlanFailure, match="invalid lane or child count"):
        assign(nodes, durations, lanes, children)


def test_assignment_refuses_a_child_without_tests() -> None:
    nodes, durations = uniform_suite(1)

    with pytest.raises(PlanFailure, match="no tests"):
        assign(nodes, durations, 1, 3, 1000)


def test_committed_table_covers_every_pull_request_environment() -> None:
    expected = {"macos-15-3.11.18", "ubuntu-24.04-3.11.18", "ubuntu-24.04-3.15.3"}

    table = load_table()

    assert set(table.environments) == expected
    assert all(table.environments.values())
    assert TABLE.read_text() == table_text(table)


def test_table_text_round_trips() -> None:
    table = Table(
        "123",
        REVISION,
        {
            "macos-15-3.11.18": {"tests/test_a.py": Record(0, 1)},
            "ubuntu-24.04-3.11.18": {
                "tests/test_a.py": Record(15, 2),
                "tests/test_b.py": Record(7, 1),
            },
        },
    )

    text = table_text(table)

    assert parsed_table(text) == table


@pytest.mark.parametrize(
    "document",
    [
        '{"version": 1, "version": 1, "run": "1", "revision": "%s", '
        '"environments": {}}',
        '{"version": 2, "run": "1", "revision": "%s", "environments": {}}',
        '{"version": 1, "run": "01", "revision": "%s", "environments": {}}',
        '{"version": 1, "run": "1", "revision": "abc", "environments": {}}',
        '{"version": 1, "run": "1", "revision": "%s", "environments": {}, "x": 1}',
        '{"version": 1, "run": "1", "revision": "%s", "environments": []}',
        '{"version": 1, "run": "1", "revision": "%s", '
        '"environments": {"e": {"tests/test_a.py": [-1, 1]}}}',
        '{"version": 1, "run": "1", "revision": "%s", '
        '"environments": {"e": {"tests/test_a.py": [1, 0]}}}',
        '{"version": 1, "run": "1", "revision": "%s", '
        '"environments": {"e": {"tests/test_a.py": [true, 1]}}}',
        '{"version": 1, "run": "1", "revision": "%s", '
        '"environments": {"e": {"tests/test_a.py": [1.5, 1]}}}',
        '{"version": 1, "run": "1", "revision": "%s", '
        '"environments": {"e": {"tests/test_a.py": [1, 1, 1]}}}',
    ],
)
def test_table_parser_refuses_malformed_tables(document: str) -> None:
    text = document.replace("%s", REVISION)

    with pytest.raises(PlanFailure):
        parsed_table(text)


def junit_text(cases: dict[str, float]) -> str:
    rows = "".join(
        f'<testcase classname="{name.rpartition(".")[0]}" '
        f'name="{name.rpartition(".")[2]}" time="{seconds}"/>'
        for name, seconds in cases.items()
    )
    return f"<testsuites><testsuite>{rows}</testsuite></testsuites>"


COLLECTED = [
    *module_nodes("tests/test_a.py", 2),
    "tests/test_b.py::test_value",
    "tests/plugins/storage/test_store.py::test_value",
]


def write_receipt(
    directory: Path, run: str = "77", requested: str = REVISION, *, attempt: str = "1"
) -> None:
    (directory / "receipt.json").write_text(
        json.dumps(
            {
                "run_id": run,
                "run_attempt": attempt,
                "checkout_revision": REVISION,
                "requested_revision": requested,
            }
        )
    )


def timing_lane_directory(
    root: Path,
    lane: str,
    attempt: str | None,
    *,
    system: str = "ubuntu-24.04",
    python: str = "3.11.18",
) -> Path:
    prefix = (
        "scaffold-tests" if attempt is None else f"scaffold-tests-attempt-{attempt}"
    )
    return root / f"{prefix}-{system}-{python}-{lane}"


def recorded_lane(
    root: Path,
    lane: str,
    nodes: list[str],
    seconds: float,
    run: str = "77",
    *,
    attempt: str | None = None,
    system: str = "ubuntu-24.04",
    python: str = "3.11.18",
) -> Path:
    directory = timing_lane_directory(root, lane, attempt, system=system, python=python)
    directory.mkdir()
    write_receipt(directory, run, attempt=attempt or "1")
    (directory / "child-1.exit").write_text("0\n")
    (directory / "complete.txt").write_text(
        "\n".join(COLLECTED) + f"\n\n{len(COLLECTED)} tests collected in 0.10s\n"
    )
    cases = {identity(node): seconds for node in nodes}
    (directory / "child-1.xml").write_text(junit_text(cases))
    return directory


@pytest.mark.parametrize(
    ("python", "number"),
    [
        (python, number)
        for python, limit in (("3.11.18", 88), ("3.15.3", 88))
        for number in range(24, limit + 1)
    ],
)
def test_timing_import_includes_each_extra_ubuntu_lane(
    tmp_path: Path, python: str, number: int
) -> None:
    key = f"ubuntu-24.04-{python}"
    nodes = module_nodes("tests/test_a.py", 2)
    recorded_lane(tmp_path, f"general-{number}", nodes, 0.25, python=python)

    table = recorded_table(tmp_path, validated_collection, frozenset({key}))

    assert table.environments == {key: {"tests/test_a.py": Record(500, 2)}}


@pytest.mark.parametrize(
    ("lane", "system", "python"),
    [
        ("general-89", "ubuntu-24.04", "3.11.18"),
        ("general-89", "ubuntu-24.04", "3.15.3"),
        ("general-27", "ubuntu-24.04", "3.14.0"),
        ("general-65", "macos-15", "3.11.18"),
        ("local-runtime-launch-6", "ubuntu-24.04", "3.11.18"),
        ("local-runtime-launch-7", "ubuntu-24.04", "3.11.18"),
        ("local-runtime-launch-8", "macos-15", "3.11.18"),
        ("other", "ubuntu-24.04", "3.11.18"),
        ("storage-source", "ubuntu-24.04", "3.15.3"),
        ("storage-installed-2", "ubuntu-24.04", "3.15.3"),
        ("local-runtime-2", "macos-15", "3.15.3"),
        ("local-runtime-2", "ubuntu-24.04", "3.14.0"),
    ],
)
def test_timing_import_rejects_a_lane_outside_its_environment(
    tmp_path: Path, lane: str, system: str, python: str
) -> None:
    artifact = timing_lane_directory(tmp_path, lane, "2", system=system, python=python)
    artifact.mkdir()

    with pytest.raises(PlanFailure) as failure:
        recorded_table(tmp_path, validated_collection, frozenset())

    assert "unexpected lane for its platform" in str(failure.value)


@pytest.mark.parametrize("attempt", [None, "2"])
def test_refresh_records_milliseconds_and_tests_per_module(
    tmp_path: Path, attempt: str | None
) -> None:
    recorded_lane(
        tmp_path, "general-1", module_nodes("tests/test_a.py", 2), 0.25, attempt=attempt
    )
    recorded_lane(
        tmp_path, "general-2", ["tests/test_b.py::test_value"], 1.5, attempt=attempt
    )
    storage = timing_lane_directory(tmp_path, "storage", attempt)
    storage.mkdir()
    write_receipt(storage, attempt=attempt or "1")
    (storage / "junit.xml").write_text(junit_text({"tests.plugins.storage.x": 9.0}))

    table = recorded_table(
        tmp_path, validated_collection, frozenset({"ubuntu-24.04-3.11.18"})
    )

    assert table == Table(
        "77",
        REVISION,
        {
            "ubuntu-24.04-3.11.18": {
                "tests/test_a.py": Record(500, 2),
                "tests/test_b.py": Record(1500, 1),
            }
        },
    )


@pytest.mark.parametrize(
    ("lane", "system", "outcome", "receipt_attempt", "failure"),
    [
        ("local-runtime-launch", "ubuntu-24.04", "0", "2", None),
        ("local-runtime-2", "ubuntu-24.04", "0", "2", None),
        ("local-runtime-2", "ubuntu-24.04", "1", "2", "one green complete master run"),
        ("local-runtime-2", "macos-15", "0", "2", None),
        ("local-runtime-2", "macos-15", "1", "2", "one green complete master run"),
        ("worker-graphs", "ubuntu-24.04", "0", "2", None),
        ("worker-graphs", "macos-15", "0", "2", None),
        ("worker-graphs", "ubuntu-24.04", "1", "2", "one green complete master run"),
        ("worker-graphs", "macos-15", "0", "1", "one green complete master run"),
        ("local-runtime-launch-1", "ubuntu-24.04", "0", "2", None),
        ("local-runtime-launch-2", "ubuntu-24.04", "0", "2", None),
        ("local-runtime-launch-3", "macos-15", "0", "2", None),
        ("local-runtime-launch-4", "macos-15", "0", "2", None),
        ("local-runtime-launch-5", "macos-15", "0", "2", None),
        ("local-runtime-launch-6", "macos-15", "0", "2", None),
        ("local-runtime-launch-7", "macos-15", "0", "2", None),
        (
            "local-runtime-launch-5",
            "ubuntu-24.04",
            "0",
            "2",
            "unexpected lane for its platform",
        ),
        (
            "local-runtime-launch-4",
            "ubuntu-24.04",
            "0",
            "2",
            "unexpected lane for its platform",
        ),
        (
            "local-runtime-launch-3",
            "ubuntu-24.04",
            "0",
            "2",
            "unexpected lane for its platform",
        ),
        (
            "local-runtime-launch-2",
            "macos-15",
            "1",
            "2",
            "one green complete master run",
        ),
        ("local-runtime-pi", "macos-15", "0", "2", None),
        ("storage-source", "macos-15", "0", "2", None),
        ("storage-source", "macos-15", "1", "2", "one green complete master run"),
        ("storage-source", "ubuntu-24.04", "0", "2", None),
        ("storage-source", "ubuntu-24.04", "1", "2", "one green complete master run"),
        ("storage-installed-2", "ubuntu-24.04", "0", "2", None),
        (
            "storage-installed-2",
            "ubuntu-24.04",
            "0",
            "1",
            "one green complete master run",
        ),
        ("storage-installed-2", "macos-15", "0", "2", None),
        ("storage-installed-2", "macos-15", "1", "2", "one green complete master run"),
        ("local-runtime-pi", "macos-15", "1", "2", "one green complete master run"),
        ("local-runtime-pi", "macos-15", "0", "1", "one green complete master run"),
        (
            "local-runtime-pi",
            "ubuntu-24.04",
            "0",
            "2",
            "unexpected lane for its platform",
        ),
    ],
)
def test_timing_refresh_validates_current_and_archived_special_lanes(
    tmp_path: Path,
    lane: str,
    system: str,
    outcome: str,
    receipt_attempt: str,
    failure: str | None,
) -> None:
    recorded_lane(
        tmp_path,
        "general-1",
        module_nodes("tests/test_a.py", 2),
        0.25,
        attempt="2",
        system="macos-15",
    )
    launcher = timing_lane_directory(tmp_path, lane, "2", system=system)
    launcher.mkdir()
    write_receipt(launcher, attempt=receipt_attempt)
    (launcher / "tests.exit").write_text(f"{outcome}\n")
    (launcher / "junit.xml").write_text(
        junit_text(
            {"tests.plugins.runtime.local.test_pi_native_launch.test_value": 390.0}
        )
    )
    environments = frozenset({"macos-15-3.11.18"})

    if failure:
        with pytest.raises(PlanFailure, match=failure):
            recorded_table(tmp_path, validated_collection, environments)
    else:
        result = recorded_table(tmp_path, validated_collection, environments)

        assert result == Table(
            "77", REVISION, {"macos-15-3.11.18": {"tests/test_a.py": Record(500, 2)}}
        )


GREEN_COMPLETE_RUN = "one green complete master run"


@pytest.mark.parametrize(
    ("corruption", "failure", "match"),
    [
        ("foreign test", PlanFailure, "not in the collection"),
        ("two runs", PlanFailure, GREEN_COMPLETE_RUN),
        ("two attempts", PlanFailure, GREEN_COMPLETE_RUN),
        ("wrong named attempt", PlanFailure, GREEN_COMPLETE_RUN),
        ("duplicate lane", PlanFailure, "repeats a lane"),
        ("duplicate case", PlanFailure, "repeats a test"),
        ("pull request merge", PlanFailure, GREEN_COMPLETE_RUN),
        ("failed child", PlanFailure, GREEN_COMPLETE_RUN),
        ("missing receipt", PlanFailure, "not a regular file"),
        ("document type", PlanFailure, "document type"),
        ("missing duration", PlanFailure, "finite duration"),
        ("unexpected entry", PlanFailure, "unexpected entry"),
        ("incomplete collection", EvidenceFailure, "collection is incomplete"),
    ],
)
def test_refresh_refuses_artifacts_outside_one_green_complete_run(
    tmp_path: Path, corruption: str, failure: type[Exception], match: str
) -> None:
    nodes = module_nodes("tests/test_a.py", 2)
    directory = recorded_lane(tmp_path, "general-1", nodes, 0.25)
    report = directory / "child-1.xml"
    if corruption == "foreign test":
        report.write_text(junit_text({"tests.test_other.test_value": 1.0}))
    elif corruption == "two runs":
        recorded_lane(tmp_path, "general-2", ["tests/test_b.py::test_value"], 1, "78")
    elif corruption == "two attempts":
        recorded_lane(
            tmp_path, "general-2", ["tests/test_b.py::test_value"], 1, attempt="2"
        )
    elif corruption == "wrong named attempt":
        qualified = timing_lane_directory(tmp_path, "general-1", "2")
        directory.rename(qualified)
    elif corruption == "duplicate lane":
        recorded_lane(tmp_path, "general-1", nodes, 0.25, attempt="1")
    elif corruption == "duplicate case":
        recorded_lane(tmp_path, "general-2", nodes[:1], 0.25)
    elif corruption == "pull request merge":
        write_receipt(directory, requested="d" * 40)
    elif corruption == "failed child":
        (directory / "child-1.exit").write_text("1\n")
    elif corruption == "missing receipt":
        (directory / "receipt.json").unlink()
    elif corruption == "document type":
        report.write_text('<!DOCTYPE x [<!ENTITY a "b">]><testsuite/>')
    elif corruption == "missing duration":
        report.write_text('<testsuite><testcase classname="a" name="b"/></testsuite>')
    elif corruption == "unexpected entry":
        (tmp_path / "notes.txt").write_text("unexpected")
    else:
        (directory / "complete.txt").write_text("\n".join(COLLECTED) + "\n")

    with pytest.raises(failure, match=match):
        recorded_table(
            tmp_path, validated_collection, frozenset({"ubuntu-24.04-3.11.18"})
        )

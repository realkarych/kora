import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import cast
from xml.parsers.expat import ParserCreate

from scripts.ci.lane_limits import (
    MAXIMUM_LANES,
    UBUNTU_LANE_LIMITS,
    UBUNTU_MAXIMUM_LANES,
    UBUNTU_PYTHON_FLOOR,
    general_lane_limit,
    general_lanes,
)

TARGET_MILLISECONDS = 210_000
CHILDREN = 3
SPLIT_STORAGE_ENVIRONMENTS = (UBUNTU_PYTHON_FLOOR, "macos-15-3.11.18")
EXTRA_RUNTIME_LANE = "local-runtime-2"
WORKER_GRAPH_LANE = "worker-graphs"
UNRECORDED_PERCENTILE = 90
LOCAL_RUNTIME_LAUNCH_LANES = ("local-runtime-launch-1", "local-runtime-launch-2")
MACOS_EXTRA_LAUNCH_LANE = "local-runtime-launch-3"
MACOS_PI_TOOLS_LANE = "local-runtime-launch-4"
MACOS_PI_SEQUENCE_LANE = "local-runtime-launch-5"
MACOS_PI_INSTALLATION_LANE = "local-runtime-launch-6"
MACOS_LAUNCH_CHECKS_LANE = "local-runtime-launch-7"
MACOS_ONLY_LAUNCH_LANES = (
    MACOS_EXTRA_LAUNCH_LANE,
    MACOS_PI_TOOLS_LANE,
    MACOS_PI_SEQUENCE_LANE,
    MACOS_PI_INSTALLATION_LANE,
    MACOS_LAUNCH_CHECKS_LANE,
)
SPECIAL_LANES = (
    "storage",
    "local-runtime",
    *LOCAL_RUNTIME_LAUNCH_LANES,
    EXTRA_RUNTIME_LANE,
)
STORAGE_SOURCE_LANE = "storage-source"
STORAGE_EXTRA_INSTALLED_LANE = "storage-installed-2"
LEGACY_LAUNCH_LANES = ("local-runtime-launch", "local-runtime-pi")
TABLE = Path(__file__).with_name("lane_durations.json")
MAXIMUM_INPUT = 67108864
ARTIFACT = re.compile(
    r"scaffold-tests-(?:attempt-(?P<attempt>[1-9][0-9]*)-)?"
    r"(?P<environment>(?:ubuntu-24\.04|macos-15)-[0-9]+\.[0-9]+\.[0-9]+)-(?P<lane>.+)"
)
REVISION = re.compile(r"[0-9a-f]{40}")
IDENTIFIER = re.compile(r"[1-9][0-9]*")
COMPLETE_RUN_ONLY = "lane durations come only from one green complete master run"


class PlanFailure(ValueError):
    pass


@dataclass(frozen=True)
class Record:
    milliseconds: int
    nodes: int


Durations = Mapping[str, Record]


@dataclass(frozen=True)
class Table:
    run: str
    revision: str
    environments: Mapping[str, Durations]


@dataclass(frozen=True)
class Child:
    nodes: frozenset[str]
    milliseconds: int


Plan = tuple[tuple[Child, ...], ...]
Collection = Callable[[Path], Iterable[str]]


@dataclass(frozen=True)
class Item:
    estimate: int
    key: str
    nodes: tuple[str, ...]
    unrecorded: bool = False


def local_runtime_launch_lanes(operating_system: str) -> tuple[str, ...]:
    if operating_system == "macos-15":
        return (*LOCAL_RUNTIME_LAUNCH_LANES, *MACOS_ONLY_LAUNCH_LANES)
    return LOCAL_RUNTIME_LAUNCH_LANES


def module_of(node: str) -> str:
    return node.partition("::")[0]


def identity(node: str) -> str:
    filename, _, test = node.partition("::")
    name, bracket, parameter = test.partition("[")
    return (
        filename.removesuffix(".py").replace("/", ".")
        + "."
        + name.replace("::", ".")
        + bracket
        + parameter
    )


def per_node(record: Record) -> int:
    return max(1, math.ceil(record.milliseconds / record.nodes))


def unrecorded_rate(durations: Durations) -> int:
    if not durations:
        raise PlanFailure("the duration table has no recorded tests")
    average = sum(record.nodes for record in durations.values()) // len(durations)
    total = sum(min(record.nodes, average) for record in durations.values())
    rank = -(-total * UNRECORDED_PERCENTILE // 100)
    for record in sorted(durations.values(), key=per_node):
        rank -= min(record.nodes, average)
        if rank <= 0:
            return per_node(record)
    raise PlanFailure("the duration table has no recorded tests")


def estimates(nodes: Iterable[str], durations: Durations) -> dict[str, int]:
    default = unrecorded_rate(durations)
    rates = {module: per_node(record) for module, record in durations.items()}
    return {node: rates.get(module_of(node), default) for node in nodes}


def module_chunks(
    members: list[str], estimated: Mapping[str, int], target: int
) -> list[Item]:
    capacity = max(1, target // max(estimated[node] for node in members))
    pieces = math.ceil(len(members) / capacity)
    bounds = [len(members) * index // pieces for index in range(pieces + 1)]
    parts = [members[start:end] for start, end in pairwise(bounds)]
    return [
        Item(sum(estimated[node] for node in part), part[0], tuple(part))
        for part in parts
    ]


def packing_items(
    estimated: Mapping[str, int], durations: Durations, target: int
) -> list[Item]:
    modules: dict[str, list[str]] = {}
    items: list[Item] = []
    for node in sorted(estimated):
        module = module_of(node)
        if module in durations:
            modules.setdefault(module, []).append(node)
        else:
            items.append(Item(estimated[node], node, (node,), unrecorded=True))
    for members in modules.values():
        items.extend(module_chunks(members, estimated, target))
    return sorted(items, key=lambda item: (-item.estimate, item.key))


def assign(
    nodes: Iterable[str],
    durations: Durations,
    lanes: int,
    children: int = CHILDREN,
    target: int = TARGET_MILLISECONDS,
    *,
    maximum_lanes: int = MAXIMUM_LANES,
) -> Plan:
    if (
        not 1 <= lanes <= maximum_lanes <= UBUNTU_MAXIMUM_LANES
        or children < 1
        or target < 1
    ):
        raise PlanFailure("the lane plan has an invalid lane or child count")
    items = packing_items(estimates(nodes, durations), durations, target)
    return _pack(items, lanes, children, target)


def _pack(items: list[Item], lanes: int, children: int, target: int) -> Plan:
    slots = lanes * children
    members: list[list[str]] = [[] for _ in range(slots)]
    loads = [0] * slots
    without_new_tests = set(range(slots))
    for item in items:
        slot = loads.index(min(loads))
        if item.unrecorded and without_new_tests:
            fresh = min(without_new_tests, key=lambda index: (loads[index], index))
            if loads[fresh] + item.estimate <= target:
                slot = fresh
                without_new_tests.remove(slot)
        members[slot].extend(item.nodes)
        loads[slot] += item.estimate
    if not all(members):
        raise PlanFailure("a planned lane child has no tests")
    return tuple(
        tuple(
            Child(frozenset(members[slot]), loads[slot])
            for slot in range(lane * children, (lane + 1) * children)
        )
        for lane in range(lanes)
    )


def minimum_plan(
    nodes: Iterable[str],
    durations: Durations,
    children: int = CHILDREN,
    target: int = TARGET_MILLISECONDS,
    *,
    maximum_lanes: int = MAXIMUM_LANES,
) -> Plan:
    if not 1 <= maximum_lanes <= UBUNTU_MAXIMUM_LANES or children < 1 or target < 1:
        raise PlanFailure("the lane plan has an invalid lane or child count")
    items = packing_items(estimates(nodes, durations), durations, target)
    plan = _first_fit(items, children, target, maximum_lanes)
    if plan:
        return plan
    raise PlanFailure(f"the collection needs more than {maximum_lanes} lanes")


def _first_fit(items: list[Item], children: int, target: int, limit: int) -> Plan:
    work = sum(min(item.estimate, target) for item in items)
    first = max(1, -(-work // (children * target)))
    for lanes in range(first, limit + 1):
        plan = _pack(items, lanes, children, target)
        if all(within_target(child, target) for lane in plan for child in lane):
            return plan
    return ()


def projected_lanes(estimated: Mapping[str, int], durations: Durations) -> str:
    items = packing_items(estimated, durations, TARGET_MILLISECONDS)
    limit = UBUNTU_MAXIMUM_LANES * 2
    try:
        plan = _first_fit(items, CHILDREN, TARGET_MILLISECONDS, limit)
    except PlanFailure:
        return "no fit"
    return str(len(plan)) if plan else f">{limit}"


def within_target(child: Child, target: int) -> bool:
    return child.milliseconds <= target or len(child.nodes) == 1


def bounded_bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise PlanFailure("lane timing input is not a regular file")
    with path.open("rb") as stream:
        encoded = stream.read(MAXIMUM_INPUT + 1)
    if len(encoded) > MAXIMUM_INPUT:
        raise PlanFailure("lane timing input exceeds its bound")
    return encoded


def refuse_document_type(
    name: str, system_id: str | None, public_id: str | None, subset: int
) -> None:
    raise PlanFailure("lane timing input cannot declare a document type")


def recorded_milliseconds(value: str | None) -> int:
    seconds = math.nan if value is None else float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise PlanFailure("a JUnit test case has no finite duration")
    return round(seconds * 1000)


def junit_milliseconds(path: Path) -> dict[str, int]:
    durations: dict[str, int] = {}

    def start(name: str, attributes: dict[str, str]) -> None:
        if name != "testcase":
            return
        classname, test = attributes.get("classname"), attributes.get("name")
        case = f"{classname}.{test}"
        if not classname or not test or case in durations:
            raise PlanFailure("a JUnit test case is unnamed or duplicated")
        durations[case] = recorded_milliseconds(attributes.get("time"))

    parser = ParserCreate()
    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = refuse_document_type
    parser.Parse(bounded_bytes(path), True)
    return durations


def receipt_field(
    fields: Mapping[str, object], name: str, form: re.Pattern[str]
) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or form.fullmatch(value) is None:
        raise PlanFailure("a lane receipt has no run or revision")
    return value


def receipt_source(path: Path) -> tuple[str, str, str]:
    document: object = json.loads(bounded_bytes(path))
    if not isinstance(document, dict):
        raise PlanFailure("a lane receipt is not an object")
    fields = cast(dict[str, object], document)
    checkout = receipt_field(fields, "checkout_revision", REVISION)
    if receipt_field(fields, "requested_revision", REVISION) != checkout:
        raise PlanFailure(COMPLETE_RUN_ONLY)
    return (
        receipt_field(fields, "run_id", IDENTIFIER),
        receipt_field(fields, "run_attempt", IDENTIFIER),
        checkout,
    )


def require_success(directory: Path) -> None:
    if any(bounded_bytes(path) != b"0\n" for path in directory.glob("*.exit")):
        raise PlanFailure(COMPLETE_RUN_ONLY)


def environment_durations(
    directories: list[Path], collection: Collection
) -> dict[str, Record]:
    collections = [
        directory / "complete.txt"
        for directory in directories
        if (directory / "complete.txt").is_file()
    ]
    if not collections:
        raise PlanFailure("an environment has no recorded collection")
    owners = {identity(node): module_of(node) for node in collection(collections[0])}
    totals: dict[str, tuple[int, int]] = {}
    seen: set[str] = set()
    for directory in directories:
        for report in sorted(directory.glob("*.xml")):
            for case, milliseconds in junit_milliseconds(report).items():
                if case not in owners:
                    raise PlanFailure("a recorded test is not in the collection")
                if case in seen:
                    raise PlanFailure("the timing input repeats a test")
                seen.add(case)
                recorded, counted = totals.get(owners[case], (0, 0))
                totals[owners[case]] = (recorded + milliseconds, counted + 1)
    return {module: Record(*total) for module, total in sorted(totals.items())}


def recorded_table(
    root: Path, collection: Collection, expected_environments: frozenset[str]
) -> Table:
    environments: dict[str, list[Path]] = {}
    lanes: set[tuple[str, str]] = set()
    sources: set[tuple[str, str, str]] = set()
    for directory in sorted(root.iterdir()):
        match = ARTIFACT.fullmatch(directory.name)
        if match is None or directory.is_symlink() or not directory.is_dir():
            raise PlanFailure("the timing input has an unexpected entry")
        environment, lane = match["environment"], match["lane"]
        macos = environment.startswith("macos-15-")
        special = lane in (
            *SPECIAL_LANES,
            WORKER_GRAPH_LANE,
            *LEGACY_LAUNCH_LANES,
            *MACOS_ONLY_LAUNCH_LANES,
            STORAGE_SOURCE_LANE,
            STORAGE_EXTRA_INSTALLED_LANE,
        )
        if (
            (not special and lane not in general_lanes(general_lane_limit(environment)))
            or (lane == "local-runtime-pi" and not macos)
            or (
                lane in (EXTRA_RUNTIME_LANE, WORKER_GRAPH_LANE)
                and environment not in UBUNTU_LANE_LIMITS
                and environment != "macos-15-3.11.18"
            )
            or (
                lane == STORAGE_SOURCE_LANE
                and not macos
                and environment != UBUNTU_PYTHON_FLOOR
            )
            or (
                lane == STORAGE_EXTRA_INSTALLED_LANE
                and environment not in SPLIT_STORAGE_ENVIRONMENTS
            )
        ):
            raise PlanFailure(
                "the timing input has an unexpected lane for its platform"
            )
        if lane in MACOS_ONLY_LAUNCH_LANES and environment != "macos-15-3.11.18":
            raise PlanFailure(
                "the timing input has an unexpected lane for its platform"
            )
        if (environment, lane) in lanes:
            raise PlanFailure("the timing input repeats a lane")
        lanes.add((environment, lane))
        source = receipt_source(directory / "receipt.json")
        named_attempt = match["attempt"]
        if named_attempt is not None and named_attempt != source[1]:
            raise PlanFailure(COMPLETE_RUN_ONLY)
        sources.add(source)
        require_success(directory)
        if not special:
            environments.setdefault(environment, []).append(directory)
    if len(sources) != 1 or not environments:
        raise PlanFailure(COMPLETE_RUN_ONLY)
    if not expected_environments <= environments.keys():
        raise PlanFailure("lane durations need the general lanes of every environment")
    run, _, revision = sources.pop()
    return Table(
        run,
        revision,
        {
            environment: environment_durations(directories, collection)
            for environment, directories in sorted(environments.items())
        },
    )


def table_text(table: Table) -> str:
    sections = [
        f"    {json.dumps(environment)}: {{\n"
        + ",\n".join(
            f"      {json.dumps(module)}: [{record.milliseconds}, {record.nodes}]"
            for module, record in sorted(durations.items())
        )
        + "\n    }"
        for environment, durations in sorted(table.environments.items())
    ]
    return (
        "{\n"
        '  "version": 1,\n'
        f'  "run": {json.dumps(table.run)},\n'
        f'  "revision": {json.dumps(table.revision)},\n'
        '  "environments": {\n' + ",\n".join(sections) + "\n  }\n}\n"
    )


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for name, value in pairs:
        if name in fields:
            raise PlanFailure("the duration table repeats a field")
        fields[name] = value
    return fields


def object_fields(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise PlanFailure("the duration table has an invalid shape")
    return cast(dict[str, object], value)


def count(value: object, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise PlanFailure("a duration record has an invalid count")
    return value


def parsed_record(value: object) -> Record:
    pair = cast(list[object], value) if isinstance(value, list) else []
    if len(pair) != 2:
        raise PlanFailure("a duration record is not a pair")
    return Record(count(pair[0], 0), count(pair[1], 1))


def parsed_table(text: str) -> Table:
    document = object_fields(json.loads(text, object_pairs_hook=unique_fields))
    if set(document) != {"version", "run", "revision", "environments"}:
        raise PlanFailure("the duration table has unexpected fields")
    run, revision = document["run"], document["revision"]
    if document["version"] != 1 or not isinstance(run, str):
        raise PlanFailure("the duration table has an invalid version or run")
    if not isinstance(revision, str) or REVISION.fullmatch(revision) is None:
        raise PlanFailure("the duration table has an invalid revision")
    if IDENTIFIER.fullmatch(run) is None:
        raise PlanFailure("the duration table has an invalid run")
    environments = {
        environment: {
            module: parsed_record(record)
            for module, record in object_fields(durations).items()
        }
        for environment, durations in object_fields(document["environments"]).items()
    }
    return Table(run, revision, environments)


def load_table() -> Table:
    return parsed_table(bounded_bytes(TABLE).decode("utf-8"))

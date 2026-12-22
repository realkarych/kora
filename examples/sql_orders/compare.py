import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from enum import Enum
from hashlib import sha256
from typing import NamedTuple, TypedDict, cast


class Order(NamedTuple):
    day: str
    customer: int | None
    quantities: bytes


class BaselineRecord(TypedDict):
    query: str
    revision: str
    bytes_read: int
    rows: int


class CandidateRecord(TypedDict):
    snapshot: str
    baseline_bytes_read: int
    query: str
    revision: str
    bytes_read: int
    rows: int
    missing: int
    extra: int
    qualifies: bool


class BenchmarkReport(TypedDict):
    snapshot: str
    baseline: BaselineRecord
    candidates: list[CandidateRecord]
    winner: CandidateRecord | None


class SelectionReport(TypedDict):
    candidates: list[CandidateRecord]
    winner: CandidateRecord | None


class SnapshotMismatch(ValueError):
    pass


DAY = "2026-11-15"
MAX_SELECT_BYTES = 65_536
_HEX_CHARS = frozenset("0123456789abcdef")
_CANDIDATE_KEYS = frozenset(CandidateRecord.__annotations__)
CUSTOMERS = ((1, "North"), (2, "South"))
ORDERS = (
    *(Order(DAY, 1 + i % 2, bytes([1 + i % 3])) for i in range(54)),
    *(Order(DAY, None, bytes([2])) for _ in range(8)),
    *(Order(DAY, None, bytes([1, 3])) for _ in range(5)),
    *(Order("2026-11-14", 1, bytes([2])) for _ in range(28)),
)
Row = tuple[str | None, int]


class Query(Enum):
    ORIGINAL = """
        WITH totals AS MATERIALIZED (
            SELECT day, customer, read_units(id) AS units FROM orders
        )
        SELECT region, units FROM totals
        LEFT JOIN customers ON customers.id = totals.customer
        WHERE day = ?
    """
    NEW_JOIN = """
        SELECT region, read_units(orders.id) AS units FROM orders
        JOIN customers ON customers.id = orders.customer
        WHERE day = ?
    """
    EARLIER_FILTER = """
        SELECT region, read_units(orders.id) AS units FROM orders
        LEFT JOIN customers ON customers.id = orders.customer
        WHERE day = ?
    """

    @property
    def revision(self) -> str:
        return sha256(self.value.encode()).hexdigest()


@dataclass(frozen=True)
class Scan:
    query: Query
    snapshot: str
    bytes_read: int
    rows: tuple[Row, ...]


@dataclass(frozen=True)
class Comparison:
    scan: Scan
    missing: int
    extra: int
    qualifies: bool


def _measure(db: sqlite3.Connection, snapshot: str, query: Query) -> Scan:
    consumed = 0

    def read_units(order_id: int) -> int:
        nonlocal consumed
        quantities = ORDERS[order_id].quantities
        consumed += len(quantities)
        return sum(quantities)

    db.create_function("read_units", 1, read_units)
    rows: list[Row] = []
    with closing(db.execute(query.value, (DAY,))) as result:
        for region, units in result:
            if type(units) is not int or not isinstance(region, str | None):
                raise ValueError("Unexpected order result")
            rows.append((region, units))
    return Scan(query, snapshot, consumed, tuple(rows))


def checked_candidate(sql: bytes) -> Query:
    for query in (Query.NEW_JOIN, Query.EARLIER_FILTER):
        if sql == query.value.encode():
            return query
    raise ValueError("Unrecognized SQL")


def benchmark(sql: bytes | None = None) -> tuple[Scan, ...]:
    queries = tuple(Query) if sql is None else (Query.ORIGINAL, checked_candidate(sql))
    source = [(o.day, o.customer, list(o.quantities)) for o in ORDERS]
    snapshot = sha256(json.dumps((DAY, CUSTOMERS, source)).encode()).hexdigest()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE customers(id INTEGER PRIMARY KEY, region TEXT)")
        db.execute(
            "CREATE TABLE orders(id INTEGER PRIMARY KEY, day TEXT, customer INTEGER)"
        )
        db.executemany("INSERT INTO customers VALUES (?, ?)", CUSTOMERS)
        db.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            ((i, o.day, o.customer) for i, o in enumerate(ORDERS)),
        )
        db.execute("PRAGMA query_only = ON")
        results = tuple(_measure(db, snapshot, query) for query in queries)
    regions = dict(CUSTOMERS)
    expected = Counter(
        (None if o.customer is None else regions[o.customer], sum(o.quantities))
        for o in ORDERS
        if o.day == DAY
    )
    if Counter(results[0].rows) != expected:
        raise ValueError("Incorrect baseline")
    return results


def evaluate(
    original: Scan, candidates: Sequence[Scan]
) -> tuple[list[Comparison], Scan | None]:
    if original.query is not Query.ORIGINAL or not original.snapshot:
        raise ValueError("Missing baseline")
    if any(
        type(s.bytes_read) is not int or s.bytes_read <= 0
        for s in (original, *candidates)
    ):
        raise ValueError("Missing scan measurement")
    expected = Counter(original.rows)
    checks: list[Comparison] = []
    for scan in candidates:
        if scan.snapshot != original.snapshot or scan.query is Query.ORIGINAL:
            raise ValueError("Unrelated scan")
        actual = Counter(scan.rows)
        missing = (expected - actual).total()
        extra = (actual - expected).total()
        qualifies = (
            missing == extra == 0 and 5 * scan.bytes_read <= 4 * original.bytes_read
        )
        checks.append(Comparison(scan, missing, extra, qualifies))
    winner = min(
        (c.scan for c in checks if c.qualifies),
        key=lambda s: (s.bytes_read, s.query.revision),
        default=None,
    )
    return checks, winner


def report(sql: bytes | None = None) -> int:
    try:
        original, *candidates = benchmark(sql)
        comparisons, winner = evaluate(original, candidates)
    except (sqlite3.Error, ValueError):
        sys.stderr.write("Order benchmark failed.\n")
        return 2
    sys.stdout.write(f"Snapshot SHA-256 {original.snapshot}\n")
    for scan in (original, *candidates):
        sys.stdout.write(f"{scan.query.name} SQL SHA-256 {scan.query.revision}\n")
    sys.stdout.write("Query            Line bytes  Rows  Missing  Extra  Decision\n")
    sys.stdout.write(
        f"{original.query.name:16} {original.bytes_read:10}  {len(original.rows):4}  "
        "      -      -  Baseline\n"
    )
    for check in comparisons:
        scan = check.scan
        decision = "Eligible" if check.qualifies else "Reject"
        sys.stdout.write(
            f"{scan.query.name:16} {scan.bytes_read:10}  {len(scan.rows):4}  "
            f"{check.missing:7}  {check.extra:5}  {decision}\n"
        )
    if winner is None:
        sys.stdout.write("No query qualifies.\n")
        return 1
    sys.stdout.write(f"Review {winner.query.name}\n")
    return 0


def comparison_payload(original: Scan, check: Comparison) -> CandidateRecord:
    return {
        "snapshot": original.snapshot,
        "baseline_bytes_read": original.bytes_read,
        "query": check.scan.query.name,
        "revision": check.scan.query.revision,
        "bytes_read": check.scan.bytes_read,
        "rows": len(check.scan.rows),
        "missing": check.missing,
        "extra": check.extra,
        "qualifies": check.qualifies,
    }


def benchmark_payload(
    original: Scan, comparisons: Sequence[Comparison], winner: Scan | None
) -> BenchmarkReport:
    candidates = [comparison_payload(original, check) for check in comparisons]
    winning = (
        None
        if winner is None
        else next(
            comparison_payload(original, check)
            for check in comparisons
            if check.scan is winner
        )
    )
    return {
        "snapshot": original.snapshot,
        "baseline": {
            "query": original.query.name,
            "revision": original.query.revision,
            "bytes_read": original.bytes_read,
            "rows": len(original.rows),
        },
        "candidates": candidates,
        "winner": winning,
    }


def _require_int(value: object, *, minimum: int, label: str) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"Invalid {label}")
    return value


def _require_sha256(value: object, label: str) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or any(char not in _HEX_CHARS for char in value)
    ):
        raise ValueError(f"Invalid {label}")
    return value


def _require_query_name(value: object) -> str:
    if (
        type(value) is not str
        or not value
        or value == Query.ORIGINAL.name
        or not value.isascii()
        or any(char.isspace() or not char.isprintable() for char in value)
    ):
        raise ValueError("Invalid candidate query")
    return value


def validate_candidate_result(item: object) -> CandidateRecord:
    if not isinstance(item, dict):
        raise ValueError("Candidate result must be an object")
    raw = cast("dict[object, object]", item)
    raw_keys = frozenset(key for key in raw if type(key) is str)
    if len(raw_keys) != len(raw) or raw_keys != _CANDIDATE_KEYS:
        raise ValueError("Unexpected candidate result fields")
    snapshot = _require_sha256(raw["snapshot"], "snapshot")
    baseline_bytes_read = _require_int(
        raw["baseline_bytes_read"], minimum=1, label="baseline_bytes_read"
    )
    query = _require_query_name(raw["query"])
    revision = _require_sha256(raw["revision"], "revision")
    bytes_read = _require_int(raw["bytes_read"], minimum=1, label="bytes_read")
    rows = _require_int(raw["rows"], minimum=0, label="rows")
    missing = _require_int(raw["missing"], minimum=0, label="missing")
    extra = _require_int(raw["extra"], minimum=0, label="extra")
    qualifies = raw["qualifies"]
    if type(qualifies) is not bool:
        raise ValueError("Invalid qualification flag")
    expected_qualifies = (
        missing == 0 and extra == 0 and 5 * bytes_read <= 4 * baseline_bytes_read
    )
    if qualifies != expected_qualifies:
        raise ValueError("Inconsistent qualification flag")
    return {
        "snapshot": snapshot,
        "baseline_bytes_read": baseline_bytes_read,
        "query": query,
        "revision": revision,
        "bytes_read": bytes_read,
        "rows": rows,
        "missing": missing,
        "extra": extra,
        "qualifies": qualifies,
    }


def _validate_results(
    results: object,
) -> tuple[list[CandidateRecord], CandidateRecord | None]:
    if not isinstance(results, Sequence) or isinstance(
        results, str | bytes | bytearray
    ):
        raise ValueError("Candidate results must be a sequence")
    validated: list[CandidateRecord] = []
    seen: dict[str, CandidateRecord] = {}
    baseline: tuple[str, int] | None = None
    for item in cast("Sequence[object]", results):
        record = validate_candidate_result(item)
        current_baseline = (record["snapshot"], record["baseline_bytes_read"])
        if baseline is None:
            baseline = current_baseline
        elif current_baseline[0] != baseline[0]:
            raise SnapshotMismatch("Inconsistent baseline across snapshots")
        elif current_baseline != baseline:
            raise ValueError("Inconsistent baseline across candidates")
        existing = seen.get(record["query"])
        if existing is not None and existing != record:
            raise ValueError("Conflicting candidate result")
        seen[record["query"]] = record
        validated.append(record)
    winner = min(
        (record for record in validated if record["qualifies"]),
        key=lambda record: (record["bytes_read"], record["revision"], record["query"]),
        default=None,
    )
    return validated, winner


def select_winner(results: Sequence[object]) -> CandidateRecord | None:
    _, winner = _validate_results(results)
    return winner


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value: str) -> object:
    raise ValueError(f"Unsupported JSON constant: {value}")


def _write_json(payload: BenchmarkReport | SelectionReport) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")


def report_json(sql: bytes | None = None) -> int:
    try:
        original, *candidates = benchmark(sql)
        comparisons, winner = evaluate(original, candidates)
    except (sqlite3.Error, ValueError):
        sys.stderr.write("Order benchmark failed.\n")
        return 2
    _write_json(benchmark_payload(original, comparisons, winner))
    return 1 if winner is None else 0


def select_report(raw: bytes) -> int:
    if len(raw) > MAX_SELECT_BYTES:
        sys.stderr.write("Order winner selection failed.\n")
        return 2
    try:
        parsed: object = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
        candidates, winner = _validate_results(parsed)
    except SnapshotMismatch:
        sys.stderr.write(
            "Order winner selection failed. Candidates use different snapshots.\n"
        )
        return 2
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        sys.stderr.write("Order winner selection failed.\n")
        return 2
    _write_json({"candidates": candidates, "winner": winner})
    return 1 if winner is None else 0


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return report()
    if args == ["--json"]:
        return report_json()
    if args == ["--select"]:
        return select_report(sys.stdin.buffer.read(MAX_SELECT_BYTES + 1))
    sys.stderr.write("This example accepts no arguments.\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

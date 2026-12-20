import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from enum import Enum
from hashlib import sha256
from typing import NamedTuple


class Order(NamedTuple):
    day: str
    customer: int | None
    quantities: bytes


DAY = "2026-11-15"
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


def main() -> int:
    if len(sys.argv) != 1:
        sys.stderr.write("This example accepts no arguments.\n")
        return 2
    return report()


if __name__ == "__main__":
    raise SystemExit(main())

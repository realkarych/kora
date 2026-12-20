import json

from kora.db.worker_heartbeats import HEARTBEAT_VALUE_BYTES
from tests.engine.heartbeat_bounds import (
    maximal_closure,
    maximal_container_recovery,
    maximal_counters,
    maximal_recovery,
    producer_bounds,
)


def test_closed_producer_ascii_bounds_include_every_persisted_field() -> None:
    counters = maximal_counters()
    producers = (
        maximal_closure(),
        maximal_recovery(),
        counters,
        counters.usage_coverage,
    )

    bounds = producer_bounds()
    actual = tuple(
        len(json.dumps(item.model_dump(mode="json"), ensure_ascii=True).encode("ascii"))
        for item in producers
    )
    container_recovery_size = len(
        json.dumps(
            maximal_container_recovery().model_dump(mode="json"), ensure_ascii=True
        ).encode("ascii")
    )

    assert bounds == (4499, 7809, 4267, 3279)
    assert all(
        size <= bound <= HEARTBEAT_VALUE_BYTES
        for size, bound in zip(actual, bounds, strict=True)
    )
    assert container_recovery_size <= bounds[1] <= HEARTBEAT_VALUE_BYTES

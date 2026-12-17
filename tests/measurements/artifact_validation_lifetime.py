import gc
import os
import sys
import time
import tracemalloc
from array import array
from collections.abc import Callable

import pydantic
import pydantic_core

from tests.measurements.diagnostic_workload import (
    SUMMARY_BYTES,
    WIDTH,
    Case,
    Lifecycle,
    point,
    retain_paths,
    sample,
)

BATCHES: int = 20


def run_lifecycle(
    lifetime_cases: Callable[
        [], tuple[list[Case], list[Case], dict[str, dict[str, int]]]
    ],
    exercise: Callable[[Case], bool],
) -> None:
    if len(sys.argv) != 4 or sys.argv[1] not in {"traced", "untraced"}:
        raise ValueError("expected tracing mode, revision and run identity")
    traced = sys.argv[1] == "traced"
    common, stress, manifest = lifetime_cases()
    for _ in range(3):
        for case in (*common, *stress):
            exercise(case)
    storage = array("q", [0] * ((BATCHES + 1) * WIDTH))
    cycles = array("q", [0] * (BATCHES + 1))
    summaries = [bytearray(SUMMARY_BYTES), bytearray(SUMMARY_BYTES)]
    baseline: tracemalloc.Snapshot | None = None
    gc.collect()
    if traced:
        tracemalloc.start()
        baseline = tracemalloc.take_snapshot()
    sample(storage, 0, traced)

    successes = refusals = 0
    started = time.perf_counter()
    for batch in range(BATCHES):
        for case in (*common, stress[batch % len(stress)]):
            if exercise(case):
                successes += 1
            else:
                refusals += 1
        cycles[batch + 1] = successes + refusals
        sample(storage, batch + 1, traced)
        if batch in (9, 19) and baseline is not None:
            retain_paths(baseline, summaries[batch // 10])
    elapsed = time.perf_counter() - started
    if traced:
        tracemalloc.stop()

    result = Lifecycle(
        traced=traced,
        seconds=elapsed,
        successes=successes,
        refusals=refusals,
        points=[
            point(storage, index).model_copy(update={"cycle": cycles[index]})
            for index in range(BATCHES + 1)
        ],
        retaining_paths=[bytes(value).rstrip(b"\0").decode() for value in summaries],
        fixtures=manifest,
        python=sys.version,
        pydantic=pydantic.__version__,
        pydantic_core=pydantic_core.__version__,
        platform=sys.platform,
        page_size=os.sysconf("SC_PAGE_SIZE"),
        pid=os.getpid(),
        revision=sys.argv[2],
        run=sys.argv[3],
    )
    sys.stdout.write(result.model_dump_json() + "\n")

MAX_REASON_BYTES = 4096
MAX_REASON_NATIVE_UNITS = 16_384
MAX_OBSERVED_COUNT = 2**63 - 1
LIMIT_NAMES: dict[str, tuple[str, ...]] = {
    "global": ("max_running_attempts",),
    "namespace": ("max_running_attempts",),
    "graph": ("max_running_nodes", "max_running_runs"),
    "runtime": ("max_concurrent",),
}

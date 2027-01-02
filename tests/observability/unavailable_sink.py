from kora.observability import (
    DiagnosticsSnapshot,
    Level,
    LoggingSettings,
    ProcessDiagnostics,
)
from tests.observability.conftest import (
    NOTE,
    TEST_COMPONENT,
    Configure,
    Pipe,
    wait_until,
)

QUEUE_RECORDS = 64
QUEUE_BYTES = 65_536


def for_validation(
    configure: Configure, pipe: Pipe, broken: bool
) -> ProcessDiagnostics:
    settings = LoggingSettings(queue_records=QUEUE_RECORDS, queue_bytes=QUEUE_BYTES)
    diagnostics = configure(settings, pipe.write_end)
    if broken:
        pipe.close_read_end()
    return diagnostics


def debug_settings() -> LoggingSettings:
    return LoggingSettings(
        level=Level.DEBUG, queue_records=QUEUE_RECORDS, queue_bytes=QUEUE_BYTES
    )


def fill(diagnostics: ProcessDiagnostics, pipe: Pipe, broken: bool) -> None:
    if broken:
        pipe.close_read_end()
    logger = diagnostics.logger(TEST_COMPONENT)
    for _ in range(256):
        logger.emit(NOTE, text="bounded fixture record " * 100)


def saturated(configure: Configure, pipe: Pipe, broken: bool) -> ProcessDiagnostics:
    diagnostics = configure(debug_settings(), pipe.write_end)
    fill(diagnostics, pipe, broken)
    return diagnostics


def shutdown(
    diagnostics: ProcessDiagnostics, pipe: Pipe, broken: bool
) -> tuple[DiagnosticsSnapshot, bool]:
    if broken:
        wait_until(lambda: diagnostics.snapshot().sink_failed)
    snapshot = diagnostics.snapshot()
    if not broken:
        pipe.reader.start()
    drained = diagnostics.shutdown()
    return snapshot, drained


def assert_drained_after_drops(
    diagnostics: ProcessDiagnostics, snapshot: DiagnosticsSnapshot, drained: bool
) -> None:
    assert snapshot.dropped_total() > 0, "no diagnostic records were dropped"
    assert snapshot.queue_records <= QUEUE_RECORDS, (
        f"queued {snapshot.queue_records} records with a limit of {QUEUE_RECORDS}"
    )
    assert snapshot.queue_bytes <= QUEUE_BYTES, (
        f"queued {snapshot.queue_bytes} bytes with a limit of {QUEUE_BYTES}"
    )
    assert drained, "diagnostic queue did not drain"
    assert not diagnostics.writer_is_alive(), "diagnostic writer is still running"

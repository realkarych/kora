from weakref import ReferenceType, ref

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.ir.json import JsonValue
from kora.protocols.artifact_type import ArtifactType
from kora.protocols.common import ProtocolContext
from tests.conformance.test_shared_secrets_checks import assert_capture_released


def assert_provider_releases_contexts(
    subject: ArtifactType,
    capture: Capture,
    workloads: tuple[tuple[JsonValue, JsonValue], ...],
) -> None:
    contexts: list[ReferenceType[ProtocolContext]] = []

    for index in range(100):
        valid, invalid = workloads[index % len(workloads)]
        context = context_for(capture)
        contexts.append(ref(context))
        subject.validate(valid, context)
        subject.summary(valid, context)
        subject.digest_fields(valid, context)
        subject.validate(invalid, context)
        del context
    capture.finish()
    state = capture.diagnostics.snapshot()

    assert all(reference() is None for reference in contexts)
    assert state.queue_records == state.queue_bytes == state.in_flight_bytes == 0
    assert_capture_released(capture)

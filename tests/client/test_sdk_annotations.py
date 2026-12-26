import inspect
from typing import Literal, get_args, get_origin, get_type_hints

from kora.client import (
    ApiError,
    BoundApprovalFilter,
    BoundApprovalFilters,
    ClientError,
    Failure,
    KoraClient,
    LineageDirection,
    LineageDirections,
    Outcome,
    RunStatus,
    RunStatuses,
    TraceView,
    TraceViews,
)
from kora.client.transport import SavedRunResult


def test_sdk_json_annotations_resolve_without_caller_namespaces() -> None:
    result = get_type_hints(KoraClient.get_run_result)["return"]

    document = get_type_hints(result)["document"]
    schema = get_type_hints(KoraClient.openapi)["return"]
    body = get_type_hints(ApiError.__init__)["body"]

    assert result is SavedRunResult
    assert document == schema == body
    assert get_origin(document) is dict
    assert get_args(document)[0] is str


def test_sdk_filters_keep_closed_wire_types_and_named_choices() -> None:
    choices = (
        (RunStatuses, RunStatus),
        (TraceViews, TraceView),
        (BoundApprovalFilters, BoundApprovalFilter),
        (LineageDirections, LineageDirection),
    )

    status = get_type_hints(KoraClient.list_runs)["status"]
    view = get_type_hints(KoraClient.attempt_trace)["view"]
    approval = get_type_hints(KoraClient.list_bound_inbox)["status"]
    direction = get_type_hints(KoraClient.get_artifact_lineage)["direction"]
    follow = get_type_hints(KoraClient.list_run_events)["follow"]

    assert status == RunStatus | None
    assert view == TraceView
    assert approval == BoundApprovalFilter | None
    assert direction == LineageDirection
    assert follow == Literal[False]
    for names, wire in choices:
        assert get_origin(wire) is Literal
        assert {k: v for k, v in vars(names).items() if k.isupper()} == {
            value.upper(): value for value in get_args(wire)
        }


def test_public_error_choices_describe_the_outcome_of_a_failed_request() -> None:
    failure = Failure.DEADLINE

    error = ClientError(failure)

    assert error.reason is failure
    assert error.outcome is Outcome.UNKNOWN


def test_public_client_operations_expose_documented_typed_signatures() -> None:
    operations = [
        method
        for name, method in inspect.getmembers(KoraClient, inspect.isfunction)
        if not name.startswith("_")
    ]

    signatures = [
        (method, inspect.signature(method), get_type_hints(method))
        for method in operations
    ]

    assert signatures
    assert KoraClient.__doc__
    for method, signature, hints in signatures:
        assert method.__doc__, method.__name__
        assert "return" in hints, method.__name__
        assert set(signature.parameters) - {"self"} <= hints.keys(), method.__name__
        response = hints["return"]
        if inspect.isclass(response) and response.__module__ == KoraClient.__module__:
            assert response.__doc__, response
            assert get_type_hints(response), response

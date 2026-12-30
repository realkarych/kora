from pydantic import ValidationError

from kora.client.run_filters import NAME
from kora.client.validation import ArgumentIssue
from kora.ir.parameter_issue import ParameterRule
from kora.models.launchable_graphs import GraphName
from kora.models.run_events import RunIdentity
from kora.models.run_patches import (
    PATCH_CHUNK_BYTES,
    RunPatches,
    RunPatchesQuery,
)


class PatchArguments(RunPatchesQuery):
    namespace: GraphName
    run_id: RunIdentity


OFFSET_ISSUE = ArgumentIssue(
    "offset",
    ParameterRule.INVALID_CURSOR,
    f"0 or the next_offset in {PATCH_CHUNK_BYTES}-byte steps",
)
ISSUES = {
    "namespace": ArgumentIssue("namespace", ParameterRule.INVALID_ID, NAME),
    "run_id": ArgumentIssue(
        "run_id", "invalid_run_id", "run_ followed by a 26-character ULID"
    ),
    "attempt_id": ArgumentIssue(
        "attempt_id", ParameterRule.INVALID_ID, "att_ followed by a 26-character ULID"
    ),
    "offset": OFFSET_ISSUE,
}


def patch_issue(error: ValidationError) -> ArgumentIssue:
    location = error.errors(include_input=False, include_context=False)[0]["loc"]
    if location and location[0] in ISSUES:
        return ISSUES[str(location[0])]
    return ArgumentIssue(
        "arguments",
        ParameterRule.UNSUPPORTED_OPTION,
        "namespace and run_id, optionally with both attempt_id and offset",
    )


def decode_patches(target: PatchArguments, value: object) -> RunPatches:
    response = RunPatches.model_validate(value)
    if response.namespace != target.namespace or response.run_id != target.run_id:
        raise ValueError("Mismatched patch source.")
    if response.chunk is None:
        if target.attempt_id is not None:
            raise ValueError("Missing patch page.")
    elif (
        response.chunk.offset != target.offset
        or response.items[0].attempt_id != target.attempt_id
    ):
        raise ValueError("Unexpected patch page.")
    return response

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from kora.protocols.deadlines import ExecutionDeadline
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import (
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.identity import ProcessIdentity
from kora.runner.identity import mount_hides_processes
from kora.runner.registry import (
    HEAD_LIMIT,
    PREFIX_ARGUMENTS,
    PREFIX_BYTES,
    AttemptKey,
    Completed,
    Entry,
    Fence,
    Retired,
    Retiring,
    Running,
    Starting,
    Submitter,
    Transition,
    Unsubmitted,
    attempt_name,
    bind_workspace,
    lookup_cell,
    register_cell,
    retire_cell,
    status_cell,
    submit_cell,
    takeover_cell,
    tombstone_cell,
    with_entry,
)

MOMENT = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)
DIGEST = "sha256:" + "1" * 64
OTHER_DIGEST = "sha256:" + "2" * 64
KEY = AttemptKey("domain-1", "attempt-1")
DEADLINE = ExecutionDeadline(
    at=MOMENT,
    scope_kind="attempt",
    scope_id="attempt-1",
    clock_uncertainty=timedelta(0),
    grace=timedelta(seconds=30),
)
RUNNER = ProcessIdentity(
    host_id="h",
    boot_id="b",
    pid_namespace="n",
    pid=10,
    start_time=1,
    leads_group=True,
)
FENCE = Fence(retirement_id="retirement-1", fenced_at=MOMENT)
SUBMITTER = Submitter(dispatcher_id="dispatcher-1", process=RUNNER)
QUIESCENCE = NormalCompletionQuiescence(
    kind="normal_completion",
    attempt_id="attempt-1",
    execution_domain_id="domain-1",
    record_ref="record-1",
    observed_at=MOMENT,
    scope=EvidenceScope.LEADER_GROUP_ENV_SWEEP,
)
RECEIPT = TerminationReceipt(
    kind="termination",
    attempt_id="attempt-1",
    execution_domain_id="domain-1",
    retirement_id="retirement-0",
    stopped_at=MOMENT,
    evidence_ref="registry:x",
    scope=EvidenceScope.NO_RUNNER_STARTED,
)
STATES: dict[str, Entry | None] = {
    "none": None,
    "unsubmitted": Unsubmitted(
        state="unsubmitted", deadline=DEADLINE, gate_closed=False
    ),
    "starting": Starting(
        state="starting",
        request_digest=DIGEST,
        workload_digest=DIGEST,
        submitter=SUBMITTER,
        nonce="e" * 32,
        started_at=MOMENT,
        socket_directory="/run/kora",
        runner_prefix=("/usr/bin/python3", "/state"),
        fence=None,
        deadline=DEADLINE,
        gate_closed=False,
    ),
    "running": Running(
        state="running",
        request_digest=DIGEST,
        workload_digest=DIGEST,
        submitter=SUBMITTER,
        runner=RUNNER,
        socket_path="/run/kora/socket",
        deadline=DEADLINE,
        gate_closed=False,
    ),
    "completed": Completed(
        state="completed",
        result=None,
        exit_code=None,
        request_digest=DIGEST,
        runner=RUNNER,
        quiescence=QUIESCENCE,
        fence=FENCE,
        released_at=None,
        deadline=DEADLINE,
        gate_closed=False,
    ),
    "released_completed": Completed(
        state="completed",
        result=None,
        exit_code=None,
        request_digest=DIGEST,
        runner=RUNNER,
        quiescence=QUIESCENCE,
        fence=FENCE,
        released_at=MOMENT,
        deadline=DEADLINE,
        gate_closed=False,
    ),
    "retiring": Retiring(state="retiring", runner=RUNNER, fence=FENCE),
    "retired": Retired(
        state="retired",
        runner=None,
        receipt=RECEIPT,
        phase="failed",
        normal_completion=None,
        released_at=None,
    ),
}


def starting() -> Starting:
    entry = STATES["starting"]
    assert isinstance(entry, Starting)
    return entry


def outcome(transition: Transition) -> tuple[str | None, str | None]:
    written = None if transition.entry is None else transition.entry.state
    return written, transition.refusal


def looked_up(entry: Entry | None) -> str:
    try:
        handle = lookup_cell(entry, KEY)
    except KoraProtocolError as error:
        return error.code
    return "none" if handle is None else "handle"


def observed_status(entry: Entry | None) -> str:
    try:
        status = status_cell(entry, MOMENT)
    except KoraProtocolError as error:
        return error.code
    return status.phase


@pytest.mark.parametrize(
    ("state", "same", "different", "expired"),
    [
        ("none", (None, None), (None, None), ("unsubmitted", "deadline_expired")),
        (
            "unsubmitted",
            (None, None),
            (None, "workload_conflict"),
            ("unsubmitted", "deadline_expired"),
        ),
        (
            "starting",
            (None, None),
            (None, "workload_conflict"),
            ("starting", "deadline_expired"),
        ),
        (
            "running",
            (None, None),
            (None, "workload_conflict"),
            ("running", "deadline_expired"),
        ),
        (
            "completed",
            (None, None),
            (None, "workload_conflict"),
            ("completed", "deadline_expired"),
        ),
        (
            "released_completed",
            (None, "attempt_retired"),
            (None, "attempt_retired"),
            (None, "attempt_retired"),
        ),
        (
            "retiring",
            (None, "attempt_retired"),
            (None, "attempt_retired"),
            (None, "attempt_retired"),
        ),
        (
            "retired",
            (None, "attempt_retired"),
            (None, "attempt_retired"),
            (None, "attempt_retired"),
        ),
    ],
)
def test_workspace_binding_cells(
    state: str,
    same: tuple[str | None, str | None],
    different: tuple[str | None, str | None],
    expired: tuple[str | None, str | None],
) -> None:
    entry = STATES[state]

    equal = bind_workspace(entry, DEADLINE, False)
    changed = bind_workspace(entry, None, False)
    closed = bind_workspace(entry, DEADLINE, True)

    expected_same = ("unsubmitted", None) if state == "none" else same
    expected_different = ("unsubmitted", None) if state == "none" else different
    assert outcome(equal) == expected_same
    assert outcome(changed) == expected_different
    assert outcome(closed) == expired
    if closed.entry is not None:
        assert closed.entry.model_dump()["gate_closed"] is True


@pytest.mark.parametrize(
    "state", ["none", "unsubmitted", "starting", "running", "completed"]
)
def test_closed_gate_refuses_every_later_binding_and_submit(state: str) -> None:
    gated = bind_workspace(STATES[state], DEADLINE, True).entry

    later = bind_workspace(gated, DEADLINE, False)
    submitted = submit_cell(gated, DIGEST, DIGEST, DEADLINE, False, starting)

    assert outcome(later) == (None, "deadline_expired")
    assert outcome(submitted) == (None, "deadline_expired")


@pytest.mark.parametrize(
    ("state", "same", "other", "overdue"),
    [
        (
            "none",
            ("starting", None),
            ("starting", None),
            ("unsubmitted", "deadline_expired"),
        ),
        (
            "unsubmitted",
            ("starting", None),
            ("starting", None),
            ("unsubmitted", "deadline_expired"),
        ),
        (
            "starting",
            (None, "runner_starting"),
            (None, "workload_conflict"),
            ("starting", "deadline_expired"),
        ),
        (
            "running",
            (None, None),
            (None, "workload_conflict"),
            ("running", "deadline_expired"),
        ),
        ("completed", (None, None), (None, "workload_conflict"), (None, None)),
        (
            "released_completed",
            (None, "attempt_retired"),
            (None, "attempt_retired"),
            (None, "attempt_retired"),
        ),
        (
            "retiring",
            (None, "attempt_retired"),
            (None, "attempt_retired"),
            (None, "attempt_retired"),
        ),
        (
            "retired",
            (None, "attempt_retired"),
            (None, "attempt_retired"),
            (None, "attempt_retired"),
        ),
    ],
)
def test_submit_cells(
    state: str,
    same: tuple[str | None, str | None],
    other: tuple[str | None, str | None],
    overdue: tuple[str | None, str | None],
) -> None:
    entry = STATES[state]

    equal = submit_cell(entry, DIGEST, DIGEST, DEADLINE, False, starting)
    changed = submit_cell(entry, OTHER_DIGEST, DIGEST, DEADLINE, False, starting)
    rebound = submit_cell(entry, DIGEST, DIGEST, None, False, starting)
    expired = submit_cell(entry, DIGEST, DIGEST, DEADLINE, True, starting)

    assert outcome(equal) == same
    assert outcome(changed) == other
    assert outcome(expired) == overdue
    if expired.entry is not None:
        assert expired.entry.model_dump()["gate_closed"] is True
    if state not in ("none", "released_completed", "retiring", "retired"):
        assert outcome(rebound) == (None, "workload_conflict")


@pytest.mark.parametrize(
    ("state", "lookup", "status", "retire"),
    [
        ("none", "none", "attempt_not_submitted", ("retired", None)),
        ("unsubmitted", "none", "attempt_not_submitted", ("retired", None)),
        ("starting", "runner_starting", "runner_starting", ("starting", None)),
        ("fenced", "runner_starting", "runner_starting", (None, None)),
        ("running", "handle", "runner_unreachable", (None, "retirement_unavailable")),
        ("completed", "handle", "complete", (None, "retirement_unavailable")),
        ("released_completed", "handle", "complete", (None, "attempt_retired")),
        ("retiring", "handle", "runner_unreachable", (None, "retirement_unavailable")),
        ("retired", "handle", "failed", (None, None)),
    ],
)
def test_read_and_retire_cells(
    state: str, lookup: str, status: str, retire: tuple[str | None, str | None]
) -> None:
    entry = fenced() if state == "fenced" else STATES[state]

    looked = looked_up(entry)
    observed = observed_status(entry)
    retired = retire_cell(entry, KEY, "retirement-2", MOMENT)

    assert looked == lookup
    assert observed == status
    assert outcome(retired) == retire
    if isinstance(retired.entry, Retired):
        assert retired.entry.receipt.scope is EvidenceScope.NO_RUNNER_STARTED
        assert retired.entry.phase == "failed"
        assert retired.entry.receipt.evidence_ref == f"registry:{KEY.name}"
    if isinstance(retired.entry, Starting):
        assert isinstance(entry, Starting)
        assert retired.entry == entry.model_copy(
            update={"fence": Fence(retirement_id="retirement-2", fenced_at=MOMENT)}
        )


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("fenced", ("retired", None)),
        ("other_fence", (None, "retirement_unavailable")),
        ("starting", (None, "retirement_unavailable")),
        ("running", (None, "retirement_unavailable")),
        ("retired", (None, None)),
    ],
)
def test_tombstone_cell_needs_the_same_fence(
    state: str, expected: tuple[str | None, str | None]
) -> None:
    other = Fence(retirement_id="retirement-9", fenced_at=MOMENT)
    entries = {
        "fenced": fenced(),
        "other_fence": starting().model_copy(update={"fence": other}),
    }
    entry = entries.get(state, STATES.get(state))

    tombstoned = tombstone_cell(entry, KEY, FENCE, MOMENT)

    assert outcome(tombstoned) == expected
    if isinstance(tombstoned.entry, Retired):
        assert tombstoned.entry.receipt.retirement_id == FENCE.retirement_id
        assert tombstoned.entry.receipt.scope is EvidenceScope.NO_RUNNER_STARTED
        assert tombstoned.entry.phase == "failed"


def test_fenced_starting_entry_still_refuses_submit_as_starting() -> None:
    submitted = submit_cell(fenced(), DIGEST, DIGEST, DEADLINE, False, starting)

    assert outcome(submitted) == (None, "runner_starting")


@pytest.mark.parametrize(
    "prefix", [("/usr/bin/python3", "x"), ("/usr/bin/python3", "-c\0x", "/state")]
)
def test_runner_prefix_must_end_in_an_absolute_root(prefix: tuple[str, ...]) -> None:
    document = {**starting().model_dump(), "runner_prefix": prefix}

    with pytest.raises(ValidationError, match="runner prefix"):
        Starting.model_validate(document)


def test_maximal_starting_entry_fits_the_head_bound() -> None:
    argument = "/" + "x" * (PREFIX_BYTES // PREFIX_ARGUMENTS - 2)
    prefix = (argument,) * PREFIX_ARGUMENTS
    entry = Starting.model_validate({**fenced().model_dump(), "runner_prefix": prefix})

    head = with_entry(AttemptKey("d" * 256, "a" * 256), entry)

    assert len(head) <= HEAD_LIMIT


def fenced() -> Starting:
    return starting().model_copy(update={"fence": FENCE})


@pytest.mark.parametrize(
    ("state", "nonce", "expected"),
    [
        ("starting", "e" * 32, ("running", None)),
        ("starting", "f" * 32, (None, "registration_refused")),
        ("fenced", "e" * 32, (None, "registration_refused")),
        ("unsubmitted", "e" * 32, (None, "registration_refused")),
        ("running", "e" * 32, (None, "registration_refused")),
        ("retired", "e" * 32, (None, "registration_refused")),
    ],
)
def test_register_cell_needs_the_unfenced_nonce(
    state: str, nonce: str, expected: tuple[str | None, str | None]
) -> None:
    entry = fenced() if state == "fenced" else STATES[state]

    registered = register_cell(entry, nonce, RUNNER, "/run/kora/name")

    assert outcome(registered) == expected
    if isinstance(registered.entry, Running):
        assert registered.entry.submitter == SUBMITTER
        assert registered.entry.socket_path == "/run/kora/name"


@pytest.mark.parametrize(
    "attempt", ["../x", "a/b", "..", "\x00", "x" * 256, "attempt-1"]
)
def test_attempt_names_are_fixed_length_hex(attempt: str) -> None:
    name = attempt_name("domain-1", attempt)

    assert len(name) == 32
    assert int(name, 16) >= 0
    assert name != attempt_name("domain-2", attempt)


def test_attempt_name_separates_its_inputs() -> None:
    joined = attempt_name("a", "bc")

    split = attempt_name("ab", "c")

    assert joined != split


@pytest.mark.parametrize(
    ("options", "hidden"),
    [
        ("rw,nosuid,nodev,noexec,relatime", False),
        ("rw,relatime,hidepid=2", True),
        ("rw,relatime,hidepid=invisible", True),
        ("rw,relatime,subset=pid", True),
        ("rw,relatime,hidepid=0", False),
        ("rw,relatime,hidepid=off", False),
        ("rw,relatime,hidepid=ptraceable", True),
        ("rw,relatime,hidepid=4", True),
        ("rw,relatime,hidepid=noaccess", True),
    ],
)
def test_procfs_mount_options_decide_visibility(options: str, hidden: bool) -> None:
    table = (
        "22 1 0:5 / /proc rw,nosuid shared:12 - proc proc " + options + "\n"
        "23 1 8:1 / / rw shared:1 - ext4 /dev/sda1 rw\n"
    ).encode()

    observed = mount_hides_processes(table)

    assert observed is hidden


def test_procfs_mount_of_another_type_hides_processes() -> None:
    table = b"22 1 0:5 / /proc rw shared:12 - tmpfs tmpfs rw\n"

    observed = mount_hides_processes(table)

    assert observed


def test_procfs_visibility_crosses_read_blocks_and_keeps_the_input_limit() -> None:
    prefix = b"22 1 0:5 / /proc rw "
    details = b" - proc proc rw,hidepid=invisible\n"
    padding = b"a" * (1023 - len(prefix))
    assert mount_hides_processes(prefix + padding + details)

    unrelated = b"23 1 8:1 / / rw " + b"a" * 20_000 + b" - ext4 /dev/sda1 rw\n"
    visible = b"22 1 0:5 / /proc rw - proc proc rw,hidepid=off\n"
    assert not mount_hides_processes(unrelated + visible)
    assert mount_hides_processes(visible + b" " * (1_048_577 - len(visible)))


@pytest.mark.parametrize(
    "change", ["runner", "submitter", "gate", "digest", "expired", "equal"]
)
def test_takeover_checks_current_binding(change: str) -> None:
    original = STATES["running"]
    assert isinstance(original, Running)
    successor = Submitter(dispatcher_id="successor", process=RUNNER)
    current = original
    if change == "runner":
        current = original.model_copy(
            update={"runner": RUNNER.model_copy(update={"start_time": 2})}
        )
    elif change == "submitter":
        current = original.model_copy(update={"submitter": successor})
    elif change == "gate":
        current = original.model_copy(update={"gate_closed": True})
    elif change == "digest":
        current = original.model_copy(update={"workload_digest": OTHER_DIGEST})

    transition = takeover_cell(current, original, successor, change == "expired")

    if change == "equal":
        assert isinstance(transition.entry, Running)
        assert transition.entry.submitter == successor
        assert transition.entry.workload_digest == original.workload_digest
        assert transition.refusal is None
    elif change in {"gate", "expired"}:
        assert isinstance(transition.entry, Running)
        assert transition.entry.gate_closed
        assert transition.refusal == "deadline_expired"
    else:
        assert transition.entry is None
        assert transition.refusal == "runner_unreachable"


@pytest.mark.parametrize("state", ["starting", "running"])
def test_submit_rejects_different_logical_workload(state: str) -> None:
    entry = STATES[state]

    transition = submit_cell(entry, DIGEST, OTHER_DIGEST, DEADLINE, False, starting)

    assert transition.entry is None
    assert transition.refusal == "workload_conflict"


@pytest.mark.parametrize("state", ["starting", "running"])
def test_old_head_without_workload_digest_cannot_be_reinterpreted(state: str) -> None:
    entry = STATES[state]
    assert isinstance(entry, Starting | Running)
    document = entry.model_dump(mode="json", exclude={"workload_digest"})

    with pytest.raises(ValidationError) as refused:
        type(entry).model_validate(document)

    assert [error["loc"] for error in refused.value.errors()] == [("workload_digest",)]

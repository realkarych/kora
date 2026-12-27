# Check one flaky checkout test offline

The `e2e-checkout` job sometimes reads the banner before the submitted order
updates. Reproduce the failure and check two proposed edits from a trusted
checkout with the development environment installed. The checker handles one
proposal at a time without a model, server, Git remote or wall-clock sleep.

## Reproduce the failure

From the repository root, prepare the [proposal graph](graph.py) input.

```sh
uv run --no-sync python -I -B examples/flaky-test/check.py --params
```

The checker runs `test_order_ready_banner` on fresh orders. It emits the job,
synthetic failure log and unchanged test source only after observing both a pass
and `AssertionError: expected ready, got pending`. Try the control where the
update always precedes the read.

```sh
uv run --no-sync python -I -B examples/flaky-test/check.py --already-ready --params
```

Expect `not_reproduced` and exit 2. Hand the observations to an engineer.
The checker stops before reading a proposal or producing a diff.

## Compare the two edits

Run each command separately. The first intentionally exits 1.

```sh
uv run --no-sync python -I -B examples/flaky-test/check.py < examples/flaky-test/sleep.json
```

```sh
uv run --no-sync python -I -B examples/flaky-test/check.py < examples/flaky-test/wait.json
```

| Update after submission | Original | `time.sleep(2)` | `order.wait_for_update(timeout=4)` |
| --- | --- | --- | --- |
| Already ready | Pass | Pass at 2 s | Pass at 0 s |
| 1 s | Pending | Pass at 2 s | Pass at 1 s |
| 3 s or 4 s | Pending | Pending at 2 s | Pass at the update |

The verifier advances a virtual clock before calling the same assertion.
It also checks that a missing event times out and that a delivered update
with a stale banner still fails the assertion. A four-second sleep passes
all four ordinary trials, but it delays fast orders and fails to signal a
timeout when the update never arrives. The checker rejects every fixed delay.
Look for `verified` and exit 0 only on the second edit. Try changing the wait
to three seconds on standard input to see the last trial time out.

## Inspect the graph contract

```sh
uv run --no-sync kora compile examples/flaky-test/graph.py --format json
```

The single agent proposes an insertion before the first banner read. Both
sample answers fit its schema. The independent checker accepts a single JSON
object of at most 512 bytes. It fixes `file` to `tests/test_checkout.py`, the
synthetic test path, and permits only `sleep` or `wait_for_update` with an
integer `seconds` from 1 through 4. Extra fields, duplicate keys and malformed
input produce `invalid_proposal` and exit 2.

The diff illustrates the modeled insertion. The checker never imports the graph,
executes submitted code, changes files, opens an Inbox review or publishes a PR.
Compiling the graph does not run it. A live personal agent would retain the
operator's local permissions. This exercise establishes no sandbox guarantee.

## Review the fix and improve the graph

On an opt-in Team installation, [verify one private commit](VERIFIER.md#prepare-a-commit-for-inbox). The proposed wait goes through an independent check and a teammate reviews the exact change in Inbox. Then [review the graph itself](learning/README.md). A change to its schema can prevent a future agent from proposing a sleep.

## Replay the saved answers on a local service

Run the [system test](../../tests/cli/test_flaky_test_example.py) with a
temporary SQLite database and recorded Codex replies. It needs no provider
account or running installation.

```sh
KORA_TEST_DATABASES=sqlite uv run --no-sync pytest -q tests/cli/test_flaky_test_example.py -k check_saved_proposal
```

For each recording the test passes the fields emitted by `check.py --params`
to `kora run` as repeated `--param KEY=JSON` arguments. It compares the input
delivered to the worker, repeats the launch with the same key and checks that
only one agent turn ran. After stopping the worker, it feeds the output of
`kora result RUN_ID` directly to the checker. Both runs succeed in Kora.
Only the event wait earns `verified`. The checker owns the schedule, assertion
and verdict. It rejects attempts to include any of them in the proposal.

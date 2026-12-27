# Review a change to the checkout repair graph

First confirm the [recorded failure](../README.md) with a reviewer. The repair
graph allowed `sleep(2)`, but the checker rejected it because the banner was
still pending at two seconds. A wait for the update with a four-second timeout
passed. Keep the repair and this rule change in separate reviews.

Manually start [review_checkout_learning](review.py) only for that confirmed
case, with `{"confirmed_case":"checkout_sleep_2"}`. The case ID records the
operator's selection. A person must check the evidence. The `propose` step
can suggest only the correction below or `"action":"abstain"` for the same
file. With the learning verifier, an abstention ends the run without a commit
or review. Only a verified change reaches a different teammate for approval.

```json
{"file":"examples/flaky-test/review.py","action":"require_wait_for_update"}
```

## Exercise the separate draft locally

From the checkout root, run the [publication test](../../../tests/team_authorization/test_learning_publication.py).
It uses both Team listeners in process, a recorded Codex response, a real
private Git repository, separate verifier and [publisher](../publisher/README.md)
processes and a loopback HTTPS simulation of GitHub. The success case also
exercises the GitHub App mode with temporary keys and the same local host.
No test connects to GitHub or a live model.

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q \
  tests/cli/test_flaky_learning.py tests/team_authorization/test_learning_publication.py
```

The Operator cannot approve their own request. With the simulated publisher
configured, Team replaces the graph's local review question with a request
to open one draft at the displayed destination. Check the exact commit,
diff and control results before approving.

* A reviewer can reject a verified change. The run ends without contacting
  the simulator.
* If a later commit restores the schema allowing `sleep` after approval,
  the branch no longer matches the approved commit. Publication is refused
  before the simulator receives a request.
* After approval, if the branch still matches, the publisher sends the reviewed graph
  source as the only file in one simulated draft from `kora/review/<run-id>`
  to `main`. The test recompiles the transmitted bytes. Only the action
  literal and prompt change. Both graph releases and `main` stay unchanged.
  No second run starts. Both graphs use the step name `review`. Even with a
  confirmed draft URL, the [pilot helper](../../outcomes/README.md#check-the-first-pr-offline)
  excludes this change to `examples/flaky-test/review.py` from test repairs.

## Inspect the verifier separately

From the checkout root, compile the local source, export the Docker JSON
for a separately configured Team deployment, and start a dedicated verifier.

```sh
private=$(mktemp -d)
private=$(cd "$private" && pwd -P)
uv run --offline --no-sync kora compile examples/flaky-test/learning/review.py --format json
.venv/bin/python -I -B examples/flaky-test/export_docker.py --learning > "$private/learning.json"
.venv/bin/python -I -B examples/flaky-test/learning/verifier.py --digest > "$private/digest"
.venv/bin/python -I -B examples/flaky-test/learning/verifier.py --original > "$private/original.py"
.venv/bin/python -I -B examples/flaky-test/learning/verifier.py --socket "$private/learning.sock"
```

Use the [same private socket protocol](../VERIFIER.md) with the learning
digest and exact bytes of [the reviewed graph](../review.py) pinned by the checker.
Send a null proposal to reproduce, then the raw proposal JSON string on
a new connection. Only `verified` returns replacement text. Apply it only to
`examples/flaky-test/review.py` in a separate evaluation copy. Restart and
repin both verifiers after changes to the shared code.

The verifier compiles both versions and checks every allowed duration.
The candidate schema blocks every sleep, while the original checker still
rejects short waits and requires timely updates, timeout on a missing event
and the original assertion on a stale banner. This deterministic guard applies
only to this exercise. It measures no change in model behavior. The checker never releases a version.

To exercise a second commit review on a separate Team installation, follow
[the repair setup](../VERIFIER.md#prepare-a-commit-for-inbox) with the learning
export, `learning.sock`, the learning checker digest and a private repository
containing `original.py` at `examples/flaky-test/review.py`. Set the allowed path
to that file. Trigger `review_checkout_learning` with its own version and key
and the single parameter `--param 'confirmed_case="checkout_sleep_2"'`.
Without a configured publisher, approval stops at the local review. A merge
and deployment of the revised repair graph require separate human action.

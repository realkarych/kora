# Review a change to the checkout repair graph

First confirm the [recorded failure](../README.md) with a reviewer. The repair
graph allowed `sleep(2)`, but the checker rejected it because the banner was
still pending at two seconds. A wait for the update with a four-second timeout
passed. Keep the repair and this rule change in separate reviews.

Manually start [review_checkout_learning](review.py) only for that confirmed
case, with `{"confirmed_case":"checkout_sleep_2"}`. The case ID records the
operator's selection. A person must check the evidence. The `propose` step
can suggest only the correction below or `"action":"abstain"` for the same
file. The `review` step asks for a separate human decision.

```json
{"file":"examples/flaky-test/review.py","action":"require_wait_for_update"}
```

From the checkout root, compile the local source, export the Docker JSON
for a separately configured Team deployment, and start a dedicated verifier.

```sh
private=$(mktemp -d)
uv run --offline --no-sync kora compile examples/flaky-test/learning/review.py --format json
.venv/bin/python -I -B examples/flaky-test/export_docker.py --learning > "$private/learning.json"
.venv/bin/python -I -B examples/flaky-test/learning/verifier.py --digest
.venv/bin/python -I -B examples/flaky-test/learning/verifier.py --original > "$private/original.py"
.venv/bin/python -I -B examples/flaky-test/learning/verifier.py --socket "$private/learning.sock"
```

Use the [same private socket protocol](../VERIFIER.md) with the learning
digest and exact bytes of [the reviewed graph](../review.py) at `8996f92c`.
Send a null proposal to reproduce, then the raw proposal JSON string on
a new connection. Only `verified` returns replacement text. Apply it only to
`examples/flaky-test/review.py` in a separate evaluation copy. Restart and
repin both verifiers after changes to the shared code.

The verifier compiles both versions and checks every allowed duration.
The candidate schema blocks every sleep, while the original checker still
rejects short waits and requires timely updates, timeout on a missing event
and the original assertion on a stale banner. This deterministic guard applies
only to this exercise. It measures no change in model behavior. The example
does not connect the graph to Git, publish a version or release a change.

```sh
KORA_TEST_DATABASES=sqlite uv run --offline --no-sync pytest -q tests/cli/test_flaky_learning.py
```

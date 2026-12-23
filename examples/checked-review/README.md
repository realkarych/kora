# Check a support quote before review

This is an **automated exercise**. The tests shut down the isolated team installation when they finish. No running server, Console session or Inbox remains to open. The sections below describe what the tests exercise.

Run it in a trusted checkout with the [development tools](../../design/verification.md#local-checks) and locked dependencies installed. The graph is a static declaration. Kora reads its syntax without running the file.

```sh
export KORA_BUILD_OFFLINE=1
PYTHONPATH=src uv run --no-sync python -m kora compile examples/checked-review/graph.py --format json
KORA_TEST_DATABASES=sqlite uv run --no-sync pytest -v tests/team_authorization/test_checked_*.py
```

Set `KORA_TEST_DATABASES=sqlite,postgresql` for both engines with the repository's PostgreSQL test service available. The [stand](../../tests/team_authorization/checked_stand.py) sets up an isolated team, recorded Codex worker, protected graph and synthetic inputs. It exercises HTTP, Python, CLI and MCP through the same API. The worker has no provider connection or tools. The ordinary server, Pi and personal installs cannot run this graph.

## Review one answer

[The graph](graph.py) asks for a topic and an exact quote. For `📦 Hello courier, hello courier.`, the first `courier` starts at Unicode code point 8 and ends just before 15. Count the parcel as one code point. The original text, including spaces and punctuation, stays intact.

The [Inbox test](../../tests/team_authorization/test_checked_inbox.py) reads the question as a reviewer with Viewer, transcripts and approve in the example namespace. The reviewer can compare the quote and proposed topic with the full message and inspect the saved sources, run and agent attempt. Approval completes only that run. Rejection or expiry fails it. Nothing is sent or published. If the quote is absent, the run fails with `manual_source_verification` and creates no question. Unreadable or inconsistent evidence blocks a decision.

## Compare two prompts

The [paired test](../../tests/team_authorization/test_checked_review.py) uses the first two cases in the [support suite](../support-topic/evals/suite.json) with [checked rules](rules.json). Only the literal prompt changes. Each evaluation run stops before a person would be asked to act.

| Message | Expected topic | A | First B | Corrected B |
| --- | --- | --- | --- | --- |
| I was charged twice for delivery. | billing | billing, “charged twice” | billing, “refunded” | billing, “twice” |
| My order is paid for. The courier is three days late. | delivery | delivery, “courier” | billing, “paid” | delivery, “three days late” |

The first B invents “refunded” and misclassifies the late delivery despite quoting “paid” exactly. Both block release. The corrected B uses different valid quotes from A. The [existing decision flow](../../design/interfaces.md#evaluate-a-recorded-team-candidate) still requires an independent confirmation and a manual release decision. An evaluation never grants Inbox approval. The original topic-only graph and rules remain separate.

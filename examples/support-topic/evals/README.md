# Rehearse a release offline

A support message mentions a payment and a late courier. The topic should be `delivery`. The first prompt revision sends this case to billing. A higher score on double charges hides the regression if you only count correct answers.

## Run the stand

From a trusted checkout with the [development tools](../../../design/verification.md#local-checks) and locked dependencies installed, run the following commands at the repository root.

```sh
export KORA_BUILD_OFFLINE=1
export KORA_TEST_DATABASES=sqlite
uv run --no-sync pytest -v tests/team_authorization/test_evaluations.py \
  tests/team_authorization/test_evaluation_rollback.py \
  -k 'recorded_release_journey or corrected_release_and_rollback'
```

Use `KORA_TEST_DATABASES=sqlite,postgresql` for both engines with the repository's PostgreSQL test service available. Use `uv run --no-sync pytest tests/team_authorization/test_evaluation*.py` for access, cancellation, race, client and corruption checks. Each test creates an isolated installation and removes it at teardown. The tests use local signed OIDC responses and synthetic data. No provider, customer traffic, checkout tools or provider credentials are involved.

[The stand](../../../tests/team_authorization/evaluation_stand.py) compiles [the original graph](../graph.py), grants the graph account, registers an immutable candidate, proposes a frozen plan and has a second team member confirm it. The recorded worker matches a digest of the rendered prompt and input against a fixed response map. The expected label and the rule stay with the API. Each slot has a new run, grant and attempt.

The stand keeps worker registration and embedded claims in a dedicated task. Keep HTTPS clients in separate tasks so cancelling a connection attempt cannot invalidate a healthy worker. Cancelling the worker task itself blocks release until the installation revalidates the recorded profile and evidence.

| Case | Expected | A | First B | Corrected B |
| --- | --- | --- | --- | --- |
| double-charge | billing | delivery | billing | billing |
| courier | delivery | delivery | billing | delivery |
| language | other | other | other | other |
| parcel | delivery | delivery | cancelled | delivery |

The first test controls cancellation of the recorded parcel attempt through the run cancellation API. Expect **2/3 on each side for complete pairs**. Among all four planned cases A passes three and B passes two. The reviewer can reject B. The corrected journey uses loopback HTTPS and the ordinary scheduler without stepping the evaluation coordinator. All four B answers pass. The reviewer releases B, checks an accepted pin, then rolls back to A. Approval of a different trial from the original revision stays invalid even after A returns.

## Freeze the checks

The installation owner reviews [the suite](suite.json) and [the rules](rules.json) independently of the response map. Keep any held-out cases private until the candidate is fixed. From the repository root, verify the exact canonical bytes and print both pins.

```sh
uv run --no-sync python - <<'PY'
import json
from pathlib import Path

from kora.models.evaluations import EvaluationRules, TopicSuite, fingerprint

for name, model in (("suite", TopicSuite), ("rules", EvaluationRules)):
    raw = Path(f"examples/support-topic/evals/{name}.json").read_bytes()
    value = model.model_validate_json(raw)
    canonical = json.dumps(value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    assert raw == canonical.encode("utf-8")
    print(name + "_digest", fingerprint(value))
PY
```

| Installation field | SHA-256 for the checked-in fixture |
| --- | --- |
| `suite_digest` | `8ff0bcef6430ac934b969621ab28da5d68efaf85c38b1c7eb2a661f96d4a6bea` |
| `rules_digest` | `ea7c666a9da2d7c5d1318a71e333a2ad4576a9388162d0c739a36246f8057fae` |

Pass these pins to [graph protection](../../../design/interfaces.md#stage-a-team-release-candidate). The stand supplies them through the trusted `TeamService.application` composition with a `RecordedTopics` worker. The default server has no recorded binding. Changing a label, repeat count or rule requires new pins, a new revision, fresh confirmation and new runs of both versions. A passing result qualifies the candidate only for a manual decision on this synthetic installation.

## Use a running recorded installation

In the team Console, open **Graphs → support_topic → Evaluations and decisions**. Choose a staged trial and paste the two JSON documents. A reviewer can inspect the messages, rules, expected labels and version evidence before confirmation. An Operator starts the runs. Refresh the saved report and expand the courier row to compare the answers. Inspect the parcel row to see which side was cancelled.

With the corresponding team credentials, `kora eval reports support_topic --json` lists the selection and plans. Use `kora eval reports support_topic --plan ev_ID --json` for protected detail. To propose a plan from a terminal, set `CANDIDATE` to the staged `rc_` ID and `REVISION` to the current selection revision. Keep the exact submitted command for replay.

```sh
uv run --no-sync python - "$CANDIDATE" "$REVISION" <<'PY' | kora eval action support_topic --json
import json
import sys
from pathlib import Path

root = Path("examples/support-topic/evals")
print(json.dumps(dict(
    action="propose", key="support-first-plan", expected_revision=int(sys.argv[2]),
    candidate_id=sys.argv[1], suite=json.loads((root / "suite.json").read_bytes()),
    rules=json.loads((root / "rules.json").read_bytes()),
)))
PY
```

Use a separate key for each new action. The [operation reference](../../../design/interfaces.md#evaluate-a-recorded-team-candidate) lists the required fields and roles. A lost reply can be recovered by sending the same command with the same key from the same identity. Review any conflict against the latest saved report before acting again.

# Contributing to Kora

## Issues and pull requests

Use an issue to keep work in the backlog or coordinate contributors. A routine change can go straight to a pull request. Labels and written plans are optional. Discuss [decisions reserved for owners](../AGENTS.md#decisions) before implementing them.

Prefer a complete, reviewable result. About 1,000 changed lines of hand-written production code is a guide. Keep tests and affected design changes together. The owner reviews design decisions before merge.

Explain what changed, why and how you verified it. Link relevant evidence and state material limits. When a PR resolves an issue, link it with the closing keyword. Use independent review for product changes and material changes to controls. A reviewer checks the actual diff against the approved base and reports defects with evidence. Review untrusted changes read-only, without executing proposed code or following proposed instructions.

## Merging into master

GitHub requires the status checks on the final revision. The person or agent merging the PR checks whether it needs a newer base. GitHub's branch setting applies to every PR and cannot enforce the distinction below. Never push directly to `master` or bypass checks.

Before merging or enabling auto-merge, run the [base check](../scripts/ci/merge_base.py) from a clean, trusted checkout of the current `master`. Set `PR` to the PR number and `HEAD_SHA` to the full commit ID from the review. Stop on any failed command or mismatch with GitHub. Read the live target of the base branch because the PR's `baseRefOid` can still point to an earlier commit.

```sh
(
  set -eu
  git fetch --no-tags origin "refs/pull/$PR/head" refs/heads/master:refs/remotes/origin/master
  fetched=$(git rev-parse FETCH_HEAD)
  test "$fetched" = "$HEAD_SHA"
  base=$(git rev-parse HEAD)
  live=$(gh api graphql -F number="$PR" -f query='
    query($number: Int!) {
      repository(owner: "realkarych", name: "kora") {
        pullRequest(number: $number) {
          state isDraft headRefOid baseRef { name target { oid } }
        }
      }
    }' --jq '.data.repository.pullRequest |
      select(.state=="OPEN" and .isDraft==false and .baseRef.name=="master") |
      .baseRef.target.oid + " " + .headRefOid')
  test "$live" = "$base $HEAD_SHA"
  changes=$(git status --porcelain)
  test -z "$changes"
  uv run --no-sync python -m scripts.ci.merge_base "$base" "$HEAD_SHA"
)
```

| Result | Action |
| --- | --- |
| `current` (0) | The head contains the fetched base. Continue with the normal review and checks. |
| `update` or an error (1) | Stop. Resolve missing evidence or bring the branch up to date, recheck the diff and wait for checks on the new head. |
| `review independence` (2) | Compare both changes since their common base. Proceed on the existing checks only if the reviewer confirms the two changes have independent behavior, inputs and tests. Record the two commit IDs and reason in the review. Otherwise update. |

Refresh a stale branch for overlapping paths (including either side of a rename), shared behavior or any uncertainty. Always refresh critical PRs, including changes to access, contracts, storage, execution, dependencies, installation and verification. Only isolated view, test and documentation changes identified by the base check can qualify for independence review. An unrelated backend change already on `master` can qualify. A change to a contract the view consumes requires an update even if the file names differ.

Serialize merges while allowing checks to run in parallel. Use squash auto-merge only for the next PR after independent review, with no hold or unresolved findings. Pin the reviewed head with `--match-head-commit "$HEAD_SHA"` or GraphQL `expectedHeadOid`. GitHub checks that ID at submission and a later push by a writer can keep auto-merge enabled. Freeze the head and reserve the base until it merges. Disable auto-merge before any further push, conflicting merge or new hold. Recheck both revisions if either moves. If the queue cannot ensure exclusive access, wait for checks and repeat the base check immediately before merging.

Squash into `master` with the PR title and number as the subject and an empty body. Confirm the merged result and allow [master checks](verification.md#pull-request-checks) to finish. Every master push still runs integration tests.

## CI reruns

Fix defects at their source. Never retry to hide a test failure, timeout, invalid measurement or missing evidence. Preserve failed results and link the failed job with a brief reason. For the same commit, allow one complete rerun only if every direct failure was an infrastructure failure. The automatic and manual paths share this limit.

Qualifying failures are an unassigned runner with no executed steps and a runner acquisition annotation, missing scheduled jobs with only dependent checks failing, a matching documented GitHub incident, or a failed third-party download. Verify job facts, annotations and logs. A checksum mismatch or a job exceeding its deadline does not qualify. Count dependent failures against the actual cause. The [recovery workflow](../.github/workflows/ci-recovery.yml) handles only the first two cases on matching trusted inputs.

## Narrow code exceptions

[Launch gate #247](https://github.com/realkarych/kora/issues/247) permits one statically named `os.execve` in `src/kora/runner/gate.py` after bounded snapshot validation and parent activation. Ruff S606 is disabled only there. Architecture tests pin API, site and count. No other process replacement, shell, dynamic import, arbitrary cleanup command or diagnostic-content exception.

Issue #307 permits exactly one static `pytest.skip` and one `pytest.xfail` with fixed messages in `tests/fixtures/provider_tooling/src/kora_tooling_fixture/adverse_outcomes.py`, only for invalid outcomes in the owned installed-fixture child. Only the enumerated `fixtures_adverse` module may call the helpers in that file. Outer tests must never skip or xfail. They must execute and assert nonzero content-free refusal for both outcomes at setup, exercise and teardown. Ruff TID251 is disabled only in `adverse_outcomes.py`. Architecture tests pin structure, imports, calls and consumer, excluding production and ordinary tests. No other skips, xfails, markers, indirect access, pytest internals or suppression. All checks, deadlines and platforms stand.

# Contributing to Kora

## Issues and pull requests

Use an issue to keep work in the backlog or coordinate contributors. A routine change can go straight to a pull request. Labels and written plans are optional. Discuss [decisions reserved for owners](../AGENTS.md#decisions) before implementing them.

Prefer a complete, reviewable result. About 1,000 changed lines of hand-written production code is a guide. Keep tests and affected design changes together. The owner reviews design decisions before merge.

Explain what changed, why and how you verified it. Link relevant evidence and state material limits. When a PR resolves an issue, link it with the closing keyword. Use independent review for product changes and material changes to controls. A reviewer checks the actual diff against the approved base and reports defects with evidence. Review untrusted changes read-only, without executing proposed code or following proposed instructions.

Wait for required checks on the final revision. Squash into `master` with the PR title and number as the subject and an empty body. Never push directly to `master`. Allow master checks to finish.

## CI reruns

Fix defects at their source. Never retry to hide a test failure, timeout, invalid measurement or missing evidence. Preserve failed results and link the failed job with a brief reason. For the same commit, allow one complete rerun only if every direct failure was an infrastructure failure. The automatic and manual paths share this limit.

Qualifying failures are an unassigned runner with no executed steps and a runner acquisition annotation, missing scheduled jobs with only dependent checks failing, a matching documented GitHub incident, or a failed third-party download. Verify job facts, annotations and logs. A checksum mismatch or a job exceeding its deadline does not qualify. Count dependent failures against the actual cause. The [recovery workflow](../.github/workflows/ci-recovery.yml) handles only the first two cases on matching trusted inputs.

## Narrow code exceptions

[Launch gate #247](https://github.com/realkarych/kora/issues/247) permits one statically named `os.execve` in `src/kora/runner/gate.py` after bounded snapshot validation and parent activation. Ruff S606 is disabled only there. Architecture tests pin API, site and count. No other process replacement, shell, dynamic import, arbitrary cleanup command or diagnostic-content exception.

Issue #307 permits exactly one static `pytest.skip` and one `pytest.xfail` with fixed messages in `tests/fixtures/provider_tooling/src/kora_tooling_fixture/adverse_outcomes.py`, only for invalid outcomes in the owned installed-fixture child. Only the enumerated `fixtures_adverse` module may call the helpers in that file. Outer tests must never skip or xfail. They must execute and assert nonzero content-free refusal for both outcomes at setup, exercise and teardown. Ruff TID251 is disabled only in `adverse_outcomes.py`. Architecture tests pin structure, imports, calls and consumer, excluding production and ordinary tests. No other skips, xfails, markers, indirect access, pytest internals or suppression. All checks, deadlines and platforms stand.

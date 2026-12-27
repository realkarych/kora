# Did the team save time?

Run the synthetic pilot from the checkout with Python 3.11+. This offline script reads three CSV files and prints JSON using only the standard library.

```sh
.venv/bin/python -I -S -B examples/outcomes/report.py examples/outcomes/sample 2026-01-22T00:00:00Z
```

Keep [SYNTHETIC.md](sample/SYNTHETIC.md) with the practice files when copying the folder. Its presence marks the JSON report as `"source": "synthetic_exercise"`. Without the marker the source is `unverified_worksheet`. Neither label authenticates the evidence.

| Synthetic results | Kora | Usual process |
| --- | ---: | ---: |
| Accepted / assigned | 9/12 | 9/12 |
| Resolved / assigned | 8/12 | 9/12 |
| Confirmed regressions / assessed | 1/9 | 0/9 |
| Person-minutes / accepted | 720/9 = 80 | 900/9 = 100 |
| Estimated USD | 42 (partial) | 30 |

**Withhold a benefit claim.** Quality fell and two runs lack full pricing. In `issue101`, `e2e-checkout` failed on `test_order_ready_banner` with `AssertionError: expected ready, got pending`. Two runs covering three attempts cost $4. After PR 201 was squash merged, the failure returned. PR 301 replaced `time.sleep(2)` with a bounded wait for the order update and kept the original assertion. The correction adds 30 minutes to the same task. It earns no second acceptance.

## Start a private worksheet

```sh
pilot=$(mktemp -d "$HOME/kora-pilot.XXXXXXXX") &&
  (umask 077 && cp examples/outcomes/template/*.csv "$pilot/") &&
  printf '%s\n' "$pilot"
```

Keep the journal and reports outside Git. Use unique aliases (letters, digits, hyphens and underscores). Omit names, logs and credentials. Separately protect the mapping to issue IDs, base commits, failure signatures, criteria versions and evidence.

1. **Assign before work starts.** In one repository, pair 24 tasks by difficulty and failure frequency. Flip a coin per pair. Fill all `task` and `assigned` slots in `tasks.csv`. Freeze checks and budgets. Keep failures, cancellations and manual takeovers in their original groups.
2. **Count active person-minutes.** In `groups.csv`, charge graph setup and maintenance once to Kora and split shared overhead equally. For 21 days from assignment, record investigation, review and failed work in `work_min`, manual corrections and regression work in `rework_min`. Exclude passive waits. Enter explicit zeros. Blanks mean unknown.
3. **Verify acceptance.** Enter `first_pr`, `merged_pr` and space-separated additional PR numbers in `followups`. Link the final `head` to the target branch’s `merge_sha` through the merge record, even for squash. Use full lowercase hashes. Acceptance requires independent approval of that head (`verified`) before merge and `merged` within seven days of assignment. Use `none` for confirmed absence of verification or merge. Without a merge, leave final PR and hashes blank.
4. **Watch accepted fixes for 14 days from merge.** Record the first independent target-branch stress pass (`stress_passed_at`) and first matching failure (`returned_at`). Use `none` for confirmed absence, blank for skipped checks. Set `ci_through` to the end of uninterrupted daily CI. Enter `fix_intact` at day 14 and `regression` after comparing versions, each `yes` or `no`. Resolution requires full CI, a stress pass, no return and an intact fix. A return alone cannot prove causation.

## Reconcile both groups

Use authorized records. These optional [Kora reads](../../design/interfaces.md#find-runs) run separately. Follow `next_cursor` with `--cursor` until null.

| Source | Transfer by hand |
| --- | --- |
| `kora runs --namespace default --json` and `kora events run_ID --namespace default --json` | Match explicit task links. Independently count distinct runs and attempts in `run_count` and `attempt_count`, including retries and discarded work. Retain graph versions separately. |
| [`kora cost run_ID --namespace default --json`](../../design/interfaces.md#inspect-recorded-run-cost) | One `runs.csv` row per run. Copy `nodes[].attempts[].attempt_id` separated by spaces. Take only the top-level `cost.known_usd_estimate` once. |
| [`kora actions run_ID --namespace default --json`](../../design/interfaces.md#inspect-external-actions) | Check `confirmed_draft`, repository `external_id` and PR `number`. Retain `approval_id` and `bound_commit_sha` separately. Reconcile uncertain actions. A draft cannot prove merge. |

### Check the first PR offline

Start with the task's recorded `run`. Verify its ID and pinned version in `kora runs --namespace default --graph review_checkout_repair --json`. Stop if you cannot confirm the match. The actions page omits the graph name and a [graph improvement](../flaky-test/learning/review.py) can also have a `review` step.

Set `repo_id` to the numeric repository ID and `approved_sha` to the full commit hash from independent review. Read actions from the beginning without `--cursor`. A last page alone can look complete. Use the single action’s `approval_id` for the detail read. The CLI accepts `--status approved` only when listing items.

```sh
actions=$(mktemp "$pilot/actions.XXXXXXXX") &&
  kora actions "$run" --namespace default --json > "$actions"
```

Use snapshots from the trusted Team installation. The offline helper cannot authenticate files or distinguish a local GitHub App test double from GitHub. Keep both snapshots private. The review can contain a diff, logs and costs. With permission to read it, run the following after setting `approval_id`.

```sh
inbox=$(mktemp "$pilot/inbox.XXXXXXXX") &&
  kora bound-inbox "$approval_id" --namespace default --json > "$inbox" &&
  .venv/bin/python -I -B examples/outcomes/first_pr.py "$run" "$repo_id" "$approved_sha" --bound-inbox "$inbox" < "$actions"
```

The offline helper requires one confirmed draft matching the approved [Checkout review](../flaky-test/review.py) by approval ID, run, step and commit. Team must report `created` or `reconciled` for its own draft. A lookup of an existing PR is insufficient. Only `tests/test_checkout.py` may have changed. The approved GitHub destination must match the numeric repository ID and the full PR URL. The helper prints only the number or exits with code 2. Check earlier PRs across linked runs before copying up to nine digits into an empty `first_pr` in `tasks.csv`. A draft cannot establish merge, acceptance, resolution or savings.

For an exercise, replace `--bound-inbox "$inbox"` with `--simulation` and skip the inbox read. This requires `url: null`, prints a warning to stderr and returns the simulated number on stdout. Keep it out of the pilot.

### Prepare one cost row offline

Use the checkout's Kora environment for this optional helper. Save the JSON privately. Replace `run_ID` with the linked run and `issue101` with your local alias.

```sh
run=run_ID
cost=$(mktemp "$pilot/cost.XXXXXXXX") &&
  kora cost "$run" --namespace default --json > "$cost" &&
  .venv/bin/python -I -B examples/outcomes/cost_row.py issue101 < "$cost"
```

Only `kora cost` contacts the configured service. The helper validates the saved response and prints one CSV row without a header. The cost snapshot lacks run status. By default, known amounts are `partial`, including interim zeros. Missing or subscription-only prices yield `unknown` with blank USD.

If `kora runs` confirmed this run finished **before** the snapshot, pass its ID again. This manual confirmation permits `complete` only for a nonempty history of settled attempts with full coverage and estimated pricing throughout.

```sh
.venv/bin/python -I -B examples/outcomes/cost_row.py issue101 --terminal "$run" < "$cost"
```

Check the task link and attempt inventory against history before copying one row into `runs.csv`. Replace late totals in place. Keep observation times with the protected sources. Use equivalent records for other tools. Leave inventory counts blank if uncertain.

## Read the report

Refresh before reporting. Use UTC seconds throughout.

```sh
.venv/bin/python -I -S -B examples/outcomes/report.py "$pilot" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
```

Check `source` first. A `synthetic_exercise` can never establish savings, even when `benefit_blocked` is false. That flag checks the figures and their completeness. For an `unverified_worksheet`, reconcile the records with independent evidence before drawing conclusions.

Exit 2 means invalid input. A valid report can contain unknowns (`null`). Missing effort, uncertain acceptance or zero accepted tasks suppress the ratio. Check `benefit_blocked` and `concerns` before interpreting any savings. A smaller share of accepted fixes that survive the checks blocks a benefit claim even when the number of resolved tasks holds steady. Even with complete data, verify deadlines and evidence manually. This small pilot cannot establish causality.

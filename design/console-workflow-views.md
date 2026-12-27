# Task waits and process review

The [Console run page](../web/src/RunTimeline.tsx) mounts these views through [RunReview](../web/src/RunReview.tsx). Its [reader](../web/src/api/runReview.ts) uses the [run review API](run-review.md). Their [view models](../web/src/workflowViews.ts) describe already authorized observations. The enclosing console page owns access checks, removes protected details during revalidation and supplies fresh data only for the same selection. A disclosure hides detail visually and provides no access control.

## Product engineer

[TaskWait](../web/src/TaskWait.tsx) puts the task, waiting step and cause first. It identifies the evidence, its limits, the next step and who can act. A stale checkout banner after an update calls for inspecting the product. A missing update or a disconnected runner requires different evidence. The same assertion text alone cannot identify the cause. Only a confirmed review wait gets the human review indicator.

## Process author

The [review components](../web/src/ProcessReview.tsx) can be mounted independently.

- **ProcessTiming** positions observed intervals on a shared clock. Two overlapping branches can account for 17 minutes of work in a 10-minute stage. The example takes 21 minutes overall. Five minutes waiting for review leave human effort unknown.
- **DualAssessment** shows the required code check and the judge's answer to one question. A literal quote can describe a consequence without explaining the failure. Show the recorded `needs_human_review` flag, judge coverage and missing evidence. A favorable judgment cannot override a failed check.
- **VariantComparison** shows each case, change from A to B, recorded release decision and price coverage. In the CI example both graphs pass one of three cases. B fixes the first and regresses on the second. Plain code has no recorded result in that example. A known subtotal leaves the total unknown when a price is missing.
- **RecurringCause** counts affected tasks separately from runs and attempts. A hypothesis and its proposed check stay outside the publication queues. Open **Evidence for and against** to compare examples.

The [offline cases](../web/tests/browser/workflow-cases.ts) include synthetic observations and illustrative judgments. Run `pnpm --dir web exec node --test tests/browser/workflow-views.test.ts` for the rendering checks. These examples provide no evidence of live model quality or pilot results.

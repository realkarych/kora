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

### Quality vs Cost

Open **Build a Quality vs Cost benchmark** from process review. Import a reviewed case file or an array of cases from Git. Include the current run. The [builder](../web/src/BenchmarkBuilder.tsx) fills the baseline version and defaults every variant to that pin. Choose recorded runs from the sample or enter their IDs. For [live trials](eval-analysis.md#compare-models-on-one-pinned-version), select the configured model profiles. Choose repeats, parallelism, optional plain code and a USD threshold. Changing the form discards the preview. Review any incompatible cells, acknowledge missing or excessive prices and authorize live spend separately.

The [scatter plot](../web/src/BenchmarkScatter.tsx) shows pass rate vertically and total estimated USD, total tokens or mean latency horizontally. The [initial axis](console.md#reviewing-a-saved-run) depends on coverage. The plot fits its container and separates missing values from zero in an unknown band. Letters link points to model settings and keyboard-accessible buttons. A connecting line locates a displaced marker when points coincide. Only **Cost USD** shows the reported Pareto frontier for complete, priced, unmasked options. Warnings identify masked defects and incomplete evidence.

Select a point or card to see the same compact mean latency with milliseconds in parentheses when the values differ, rounded to microseconds at or above 1 ms and to nanoseconds below 1 ms without displaying a nonzero value as zero. The API preserves the raw numeric value. Compare the exact cost difference, first-round quality, all-round stability, and each case and repeat with the baseline. Equal scores can include both a fix and a regression. An unpaired result stays visible after interruption.

The [offline cases](../web/tests/browser/workflow-cases.ts) include synthetic observations and illustrative judgments. Run `pnpm --dir web exec node --test tests/browser/workflow-views.test.ts` for the rendering checks. These examples provide no evidence of live model quality or pilot results.

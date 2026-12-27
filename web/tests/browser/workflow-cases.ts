import type { AssessmentView, ComparisonView, ProcessTimingView, RecurringCauseView, TaskWaitView } from '../../src/workflowViews.ts'

export const wait: TaskWaitView = {
  task: 'Checkout banner still shows pending',
  step: 'checkout / diagnose',
  reason: 'next_step',
  waitingMinutes: null,
  cause: 'The order update arrived, but the banner still showed pending.',
  evidence: [
    { source: 'Checkout test', observation: 'expected ready, got pending' },
    { source: 'Fresh checkout', observation: 'The banner stayed stale after the update.' },
  ],
  limitation: 'Adding a delay could hide a product defect. Leave the test unchanged.',
  owner: 'Checkout engineer',
  nextStep: 'Trace the update from the order event to the banner.',
}

export const parallel: ProcessTimingView = {
  version: 'checkout / example',
  period: 'One offline run',
  tasks: 1,
  runs: 1,
  elapsedMinutes: 21,
  parallelMinutes: 10,
  branchWorkMinutes: 17,
  humanMinutes: null,
  intervals: [
    { kind: 'transition', path: 'Start to workers', activity: 'queue', startMinute: 0, minutes: 5 },
    { kind: 'node', path: 'Branch A', activity: 'work', startMinute: 5, minutes: 7 },
    { kind: 'node', path: 'Branch B', activity: 'work', startMinute: 5, minutes: 10 },
    { kind: 'transition', path: 'Join to review', activity: 'review', startMinute: 15, minutes: 5 },
    { kind: 'node', path: 'Publish', activity: 'work', startMinute: 20, minutes: 1 },
  ],
}

export const disagreement: AssessmentView = {
  run: 'cites-consequence',
  question: 'Does the quote explain why packaging stopped?',
  checker: 'action-and-quote / v1',
  check: 'pass',
  finding: 'The action requests the upstream log. “Upload cancelled” appears in the log.',
  rubric: 'cause / v1',
  model: null,
  required: true,
  judgment: 'does_not_support',
  explanation: 'The cancellation is a consequence. The upstream build failed before packaging.',
  source: 'package.log, line 1',
  needs_human_review: true,
  price: { totalUsd: null, knownUsd: null },
  sample: 'Offline examples',
  coverage: { eligible: 10, selected: 4, scored: 3, unknown: 1, notSelected: 6 },
}

export const comparison: ComparisonView = {
  suite: 'ci-decision / 67dac119',
  criterion: 'Expected action and a literal quote in the log',
  total: 3,
  decision: 'Candidate B blocked by a regression in ci-2.',
  variants: {
    code: { version: 'No recorded run', passed: null, price: { totalUsd: null, knownUsd: null } },
    graph: { version: 'Recorded A', passed: 1, price: { totalUsd: null, knownUsd: null } },
    candidate: { version: 'Recorded B', passed: 1, price: { totalUsd: null, knownUsd: null } },
  },
  cases: [
    { id: 'ci-1', code: 'not_run', graph: 'fail', candidate: 'pass', change: 'fixed',
      evidence: 'B identifies the failed assertion.' },
    { id: 'ci-2', code: 'not_run', graph: 'pass', candidate: 'fail', change: 'regressed',
      evidence: 'B invents “during tests”. The runner disconnected before tests started.' },
    { id: 'ci-3', code: 'not_run', graph: 'fail', candidate: 'fail', change: 'still_failing',
      evidence: 'Neither answer requests the upstream log.' },
  ],
}

export const recurring: RecurringCauseView = {
  version: 'ci-decision / example',
  period: 'Synthetic history',
  step: 'Choose a quote',
  tasks: 2,
  eligibleTasks: null,
  runs: 3,
  attempts: 4,
  cause: 'The agent quotes a symptom instead of the cause.',
  status: 'hypothesis',
  impact: 'A reviewer had to locate the original failure.',
  gaps: 'Human effort was not recorded.',
  example: 'Upload cancelled',
  counterexample: 'Upstream build failed',
  proposedCheck: 'Compare both quotes against the same packaging log.',
}

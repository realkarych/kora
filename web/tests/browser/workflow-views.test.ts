import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement, type FunctionComponent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { runnerImport } from 'vite'
import { minutes, type AssessmentView, type ComparisonView, type ProcessTimingView,
  type RecurringCauseView, type TaskWaitView } from '../../src/workflowViews.ts'
import { comparison, disagreement, parallel, recurring, wait } from './workflow-cases.ts'

const renderConfig = { resolve: { alias: { './workflowViews.css': './workflowViews.css?raw' } } }
const { module: { default: TaskWait } } = await runnerImport<{ default: FunctionComponent<TaskWaitView> }>('./src/TaskWait.tsx', renderConfig)
const { module: { ProcessTiming, DualAssessment, VariantComparison, RecurringCause } } = await runnerImport<{
  ProcessTiming: FunctionComponent<ProcessTimingView>
  DualAssessment: FunctionComponent<AssessmentView>
  VariantComparison: FunctionComponent<ComparisonView>
  RecurringCause: FunctionComponent<RecurringCauseView>
}>('./src/ProcessReview.tsx', renderConfig)

await test('unknown effort is distinct from measured zero', () => {
  const values = [null, 0, 10, -1, Infinity]

  const labels = values.map(minutes)

  assert.deepEqual(labels, ['Unknown', '0 min', '10 min', 'Unknown', 'Unknown'])
})

await test('task waits identify the blocker, evidence, limit and owner without author controls', () => {
  const reasons = ['queue', 'ci', 'review', 'next_step', 'unknown'] as const

  const cards = reasons.map(reason => renderToStaticMarkup(createElement(TaskWait, { ...wait, reason })))

  assert.deepEqual(cards.map(card => /Waiting · ([^<]+)/u.exec(card)?.[1]),
    ['Worker queue', 'CI', 'Review', 'Next step', 'Unknown reason'])
  for (const card of cards) {
    assert.match(card, /expected ready, got pending/u)
    assert.ok(card.includes(wait.limitation) && card.includes(wait.nextStep))
    assert.match(card, /Checkout engineer/u)
    assert.doesNotMatch(card, /<button|LLM judge|Candidate B/u)
  }
})

await test('overlapping branches keep independent timing and unknown human effort', () => {
  const view = parallel

  const html = renderToStaticMarkup(createElement(ProcessTiming, view))

  assert.match(html, /Elapsed time · 21 min/u)
  assert.match(html, /Parallel stage elapsed<\/dt><dd>10 min/u)
  assert.match(html, /Combined branch work<\/dt><dd>17 min/u)
  assert.match(html, /Human effort<\/dt><dd>Unknown/u)
  assert.match(html, /Wait · Review.*5 min/u)
  assert.equal(html.match(/Active work/gu)?.length, 3)
  assert.doesNotMatch(html, /Some wait or step intervals could not be confirmed/u)
})

await test('incomplete timing data explains that some intervals could not be confirmed', () => {
  const view: ProcessTimingView = { ...parallel, period: 'Incomplete timing data' }

  const html = renderToStaticMarkup(createElement(ProcessTiming, view))

  assert.match(html, /Incomplete timing data.*Some wait or step intervals could not be confirmed\. Open Events to inspect recorded updates\./u)
})

await test('literal evidence and an unsupported diagnosis require human review with explicit sampling gaps', () => {
  const view = disagreement

  const html = renderToStaticMarkup(createElement(DualAssessment, view))

  assert.match(html, /Needs human review.*<details>.*<code>needs_human_review<\/code>/u)
  assert.match(html, /Passed.*Upload cancelled.*Does not support.*package.log/u)
  assert.match(html, /Model version unknown/u)
  assert.match(html, /Eligible<\/dt><dd>10.*Selected<\/dt><dd>4.*Scored<\/dt><dd>3.*Unknown<\/dt><dd>1.*Not selected<\/dt><dd>6/u)
})

await test('a favorable judge cannot overrule a failed code check', () => {
  const view: AssessmentView = { ...disagreement, check: 'fail', finding: 'Invented quote', judgment: 'supports',
    explanation: null, needs_human_review: false }

  const html = renderToStaticMarkup(createElement(DualAssessment, view))

  assert.match(html, /Failed.*Invented quote.*Supports.*cannot override/u)
  assert.doesNotMatch(html, /Passed|needs_human_review/u)
})

await test('incomplete evidence and unscored samples cannot suggest success', () => {
  const view: AssessmentView = { ...disagreement, check: 'incomplete', finding: 'Truncated log',
    judgment: 'insufficient_evidence', source: null, explanation: null, needs_human_review: false,
    coverage: { eligible: 1, selected: 1, scored: 0, unknown: 1, notSelected: 0 } }

  const html = renderToStaticMarkup(createElement(DualAssessment, view))

  assert.match(html, /Incomplete evidence.*Insufficient evidence.*No runs scored/u)
  assert.doesNotMatch(html, /Passed|package.log|needs_human_review/u)
})

await test('missing, skipped and failed reviews have distinct labels without a judge narrative', () => {
  const judgments = ['unavailable', 'not_selected', 'not_applicable', 'error'] as const

  const cards = judgments.map(judgment => renderToStaticMarkup(createElement(DualAssessment, {
    ...disagreement, judgment, explanation: null, source: null, needs_human_review: false,
  })))

  assert.deepEqual(cards.map(card => /LLM judge · Required<\/h3><strong>([^<]+)/u.exec(card)?.[1]),
    ['Unavailable', 'Not selected', 'Not applicable', 'Judge error'])
  for (const card of cards) assert.doesNotMatch(card, /package.log|workflow-prose/u)
  assert.match(cards[0] ?? '', /No judge verdict was completed.*enabled and reachable/u)
})

await test('insufficient evidence explains the step size limit only when no step judge call ran', () => {
  const stepSkipped = renderToStaticMarkup(createElement(DualAssessment, {
    ...disagreement, rubric: 'step_review.v1', model: null, judgment: 'insufficient_evidence',
    explanation: null, source: null, needs_human_review: true,
  }))
  const judged = renderToStaticMarkup(createElement(DualAssessment, {
    ...disagreement, rubric: 'step_review.v1', model: 'gpt-judge', judgment: 'insufficient_evidence',
    explanation: null, source: null, needs_human_review: true,
  }))

  assert.match(stepSkipped, /No judge call was sent.*2,048 UTF-8 bytes/u)
  assert.match(judged, /Available evidence did not establish a verdict/u)
  assert.doesNotMatch(judged, /2,048 UTF-8 bytes/u)
})

await test('equal pass counts keep both the fix and the release-blocking regression visible', () => {
  const view = comparison

  const html = renderToStaticMarkup(createElement(VariantComparison, view))

  assert.match(html, /Plain code.*Graph A.*Candidate B/u)
  assert.match(html, /ci-1.*Fixed.*ci-2.*during tests.*Regressed.*ci-3.*Still failing/u)
  assert.equal(html.match(/1 of 3/gu)?.length, 2)
  assert.match(html, /blocked by a regression/u)
  assert.doesNotMatch(html, /USD 0/u)
})

await test('a subtotal stays distinct from a total and an unpaired case from a failure', () => {
  const view: ComparisonView = { ...comparison, total: 1, decision: 'Incomplete',
    variants: { ...comparison.variants, code: { version: 'rule', passed: 1, price: { totalUsd: null, knownUsd: '0.15' } } },
    cases: [{ id: 'checkout', code: 'correct_abstention', graph: 'pass', candidate: 'not_run',
      change: 'unpaired', evidence: 'Original failure did not reproduce.' }] }

  const html = renderToStaticMarkup(createElement(VariantComparison, view))

  assert.match(html, /Correct abstention.*Not run.*Missing pair/u)
  assert.match(html, /Missing price · Total unknown.*Known subtotal USD 0.15/u)
})

await test('process hypotheses separate tasks, runs and attempts and provide no publication action', () => {
  const view = { ...recurring, example: '<script>approve()</script>' }

  const html = renderToStaticMarkup(createElement(RecurringCause, view))

  assert.match(html, /Tasks 2 · Runs 3.*Hypothesis.*Eligible tasks unknown · Attempts 4/u)
  assert.match(html, /&lt;script&gt;.*Counterexample.*separate review/u)
  assert.doesNotMatch(html, /<script>|<button|<form|href=/u)
})

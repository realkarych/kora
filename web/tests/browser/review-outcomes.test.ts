import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'

const { module: { intake, queue } } = await runnerImport<typeof import('../../src/api/experiments.ts')>('./src/api/experiments.ts')
const { module: { checked } } = await runnerImport<typeof import('../../src/api/evaluations.ts')>('./src/api/evaluations.ts')
const digest = 'a'.repeat(64)
const id = '1'.repeat(26)
const plan_id = 'ev_' + id
const at = '2026-12-29T10:00:00.000000Z'
const outcomes = ['hold', 'ship']
const critical = [{ expected: 'hold', observed: 'ship' }]
const series = { plan_id, environment: 'recorded_staging', intake_until: at, cutoff: at, expires_at: at,
  role: 'required', hypothesis: 'Reduce delays', baseline: { number: 1 }, trial: { number: 2 } }
const experiment = { plan_id, digest, state: 'open', planned: 2, assigned: 0, actions: ['deliver'], report: null }

await test('only a bounded, unique vocabulary and blind fields reach the labeling form', () => {
  const row = { item: id, deadline: at, revision: 0, source: { message: 'When will it arrive?' } }
  const blind = { instructions: 'Label the first message', outcomes, items: [row] }
  const invalid = [undefined, [], [''], ['hold', 'hold'], ['hold\n'], ['a'.repeat(65)], ['ghp_example'],
    Array.from({ length: 33 }, (_, i) => String(i))]

  const attempts = invalid.map(outcomes => queue({ ...blind, outcomes }))

  assert(queue(blind))
  assert(queue({ ...blind, outcomes: ['billing', 'delivery', 'other'] }))
  assert(!attempts.some(Boolean))
  assert(!queue({ ...blind, critical }))
  assert(!queue({ ...blind, items: [{ ...row, expected: { topic: 'ship' } }] }))
  assert(!queue({ ...blind, items: [{ ...row, source: { ...row.source, output: 'hold' } }] }))
})

await test('the previous two-field queue accepts no extra evidence or malformed choices', () => {
  const previous = { instructions: 'Choose a support topic.', items: [] }

  const original = queue(previous)
  const leaked = queue({ ...previous, answer: 'billing' })
  const broken = queue({ ...previous, outcomes: null })

  assert(original)
  assert(!leaked)
  assert(!broken)
})

await test('series freeze distinct critical mistakes in their own vocabulary and retain the billing safeguard', () => {
  const legacy = { ...series, critical: 'billing_as_other' }
  const custom = { ...series, outcomes, critical }
  const topics = ['billing', 'delivery', 'other']
  const invalid = [series, { ...legacy, outcomes }, { ...series, critical }, { ...custom, critical: [] },
    { ...custom, critical: [...critical, ...critical] }, { ...custom, critical: [{ expected: 'hold', observed: 'hold' }] },
    { ...custom, critical: [{ expected: 'ship', observed: 'billing' }] },
    { ...custom, critical: [{ expected: 'hold', observed: 'ship', answer: true }] },
    { ...custom, outcomes: topics, critical: [{ expected: 'other', observed: 'billing' }] }]

  const attempts = invalid.map(series => intake({ ...experiment, series }))

  assert(intake({ ...experiment, series: legacy }))
  assert(intake({ ...experiment, series: custom }))
  assert(intake({ ...experiment, series: { ...series, outcomes: topics, critical: [{ expected: 'billing', observed: 'other' }] } }))
  assert(!attempts.some(Boolean))
})

await test('paired checks bind both observed topics and expected topics to the checker on the plan', () => {
  const target = { version: 'gv_' + id, number: 1, deployment_digest: digest, prompt_digest: digest, contract_digest: digest }
  const rules = { check: 'review.exact.v1', repeats: 1, seconds: 60, require_price: false }
  const example = { id: 'one', rule: 'Wait', params: { message: 'Later' }, expected: { topic: 'hold' } }
  const candidate = { number: 1, candidate_id: 'rc_' + id, graph: 'orders' }
  const plan = { id: plan_id, namespace: 'default', namespace_id: id, graph_id: id, environment: 'recorded_staging',
    revision: 1, baseline: target, trial: { ...target, number: 2 }, candidate, rules, max_runs: 2, outcomes,
    suite: { name: 'orders', cases: [example] }, expires_at: at }
  const cost = { completeness: 'partial', pricing_status: 'unpriced', usd_estimate: null }
  const observation = { run_id: null, summary_id: null, session_id: null, model: null, evidence_digest: null, cost,
    attempts: [], output: example.expected, outcome: 'pass', events: 2 }
  const scores = { planned: 1, complete: 1, fixed: 0, regressions: 0, baseline: 1, candidate: 1, baseline_paired: 1,
    candidate_paired: 1, baseline_cost: cost, candidate_cost: cost }
  const pair = { case_id: example.id, repeat: 1, baseline: observation, candidate: observation, change: 'still_passing' }
  function accepts(policy: object, observations: object = pair) {
    const report = { plan: policy, scores, pairs: [observations], history: [], blockers: [], actions: ['release'],
      eligible: true, state: 'finished', report_digest: digest }
    return checked({ environment: plan.environment, report, revision: 1, selected: target.version, selected_number: 1,
      available: true, can_propose: false, can_read: true, rollback: null, items: [] }, 'default', 'orders', plan_id)
  }

  const invalid = [{ ...plan, outcomes: undefined }, { ...plan, outcomes: ['ship'] }, { ...plan, critical: 'billing_as_other' },
    { ...plan, rules: { ...rules, outcomes } }, { ...plan, rules: { ...rules, check: 'support_topic.exact.v1' } },
    { ...plan, rules: { ...rules, check: 'support_topic.quote.v1' } }].map(policy => accepts(policy))

  assert(accepts(plan))
  assert(accepts({ ...plan, critical }))
  assert(!invalid.some(Boolean))
  for (const side of ['baseline', 'candidate']) {
    assert(!accepts(plan, { ...pair, [side]: { ...observation, output: { topic: 'billing' } } }))
    assert(!accepts(plan, { ...pair, [side]: { ...observation, output: { ...example.expected, quote: 'Later' } } }))
  }
})

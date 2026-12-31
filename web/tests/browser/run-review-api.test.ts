import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as Api from '../../src/api/runReview.ts'

const { module: { exchangeReview, parseReview } } = await runnerImport<typeof Api>('./src/api/runReview.ts')
const scope = { namespace: 'default', run: 'run_' + '1'.repeat(26), version: 'gv_' + '2'.repeat(26),
  marker: 'a'.repeat(64), expire: () => assert.fail(), onAccessLost: () => assert.fail() }
const report = {
  run_id: scope.run, version_id: scope.version, graph: 'ci_decision', sample: [scope.run],
  partial: true, elapsed_seconds: null, work_seconds: 60, active_seconds: 60, human_minutes: null,
  usd_estimate: null, known_usd: '0.4', evidence_expires_at: null, steps: [], intervals: [],
  pending: [{ path: 'triage', kind: 'worker' }], entries: [], causes: [],
  can_review: false, judge_enabled: false,
}

await test('run review retains incomplete spend and routes a queue wait to an operator', () => {
  const snapshot = structuredClone(report)

  const view = parseReview(scope, snapshot)

  assert.equal(view.spend, 'Total unknown · Known USD 0.4')
  assert.equal(view.waits[0]?.owner, 'Operator')
  assert.equal(view.timing.humanMinutes, null)
  assert.equal(view.operator, false)
  assert.equal(view.outcomes, null)
})

await test('the server supplies review outcomes independently of the graph name', () => {
  const snapshot = { ...report, graph: 'renamed', can_review: true, outcomes: ['domestic', 'customs', 'hold'] }

  const view = parseReview(scope, snapshot)

  assert.deepEqual(view.outcomes, snapshot.outcomes)
  assert.equal(view.operator, true)
})

await test('foreign, expired and mismatched review entries are discarded', () => {
  const foreign = 'run_' + '3'.repeat(26)
  const inputs = [{ ...report, run_id: foreign }, { ...report, version_id: foreign },
    { ...report, evidence_expires_at: '2001-02-01T00:00:00.000000Z' },
    { ...report, entries: [{ run_id: foreign, version_id: scope.version }] }]

  const attempts = inputs.map(value => () => parseReview(scope, value))

  for (const attempt of attempts) assert.throws(attempt)
})

await test('review actions use the scoped console route, send CSRF and reject stale receipts', async () => {
  const calls: { path: string; init: RequestInit }[] = []
  Object.assign(globalThis, {
    document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('http://127.0.0.1:8100'), fetch: (path: string, init: RequestInit) => {
      calls.push({ path, init })
      return Promise.resolve(Response.json({ run_id: scope.run, key: 'different' }))
    } },
  })
  const command = { key: 'expected', operation: { action: 'draft' } }

  const result = exchangeReview(scope, new AbortController().signal, command)

  await assert.rejects(result)
  assert.equal(calls[0]?.path, '/console/api/v1/namespaces/default/runs/' + scope.run + '/review')
  assert.equal(calls[0].init.method, 'POST')
  assert.equal(calls[0].init.referrerPolicy, 'strict-origin')
  assert.equal(new Headers(calls[0].init.headers).get('x-csrf-token'), scope.marker)
  assert.equal(calls[0].init.cache, 'no-store')
  assert.equal(calls[0].init.redirect, 'error')
})

await test('an unreadable run history needs different guidance from an invalid review action', async () => {
  const failure = { error: { details: { errors: [{ path: ['run_id'], message: 'private-canary' }] } } }
  Object.assign(globalThis, {
    document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () =>
      Promise.resolve(Response.json(failure, { status: 422 })) },
  })
  const signal = new AbortController().signal

  const view = exchangeReview(scope, signal)
  const action = exchangeReview(scope, signal, { key: 'preview', operation: { action: 'preview' } })

  await Promise.all([
    assert.rejects(view, { message: 'Review timing unavailable. Ask an operator to check the saved event order for this version.' }),
    assert.rejects(action, { message: 'Invalid review request. Check the case pins, rule, inputs and limits.' }),
  ])
})

await test('a forbidden or unavailable review does not expire the Console session', async () => {
  const events: string[] = []
  const session = { ...scope, expire: () => events.push('expired'), onAccessLost: () => events.push('denied') }
  const statuses = [403, 503]
  Object.assign(globalThis, {
    document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () =>
      Promise.resolve(Response.json({}, { status: statuses.shift() })) },
  })

  const first = await exchangeReview(session, new AbortController().signal).catch(() => null)
  const second = await exchangeReview(session, new AbortController().signal).catch(() => null)

  assert.equal(first, null)
  assert.equal(second, null)
  assert.deepEqual(events, ['denied'])
})

await test('only the two original graphs use built-in choices when the server omits outcomes', () => {
  const ready = { ...report, can_review: true }
  const collision = { ...ready, outcomes: ['pay', 'investigate'] }

  const ci = parseReview(scope, ready)
  const checkout = parseReview(scope, { ...ready, graph: 'flaky_test' })
  const custom = parseReview(scope, collision)
  const unknown = parseReview(scope, { ...ready, graph: 'claims_routing', judge_enabled: true })

  assert.deepEqual(ci.choices.map(choice => choice.label), ['Inspect test', 'Inspect runner', 'Get upstream log'])
  assert.deepEqual(checkout.choices, [{ value: 'change', label: 'Change the wait' }])
  assert.deepEqual(custom.choices.map(choice => choice.value), collision.outcomes)
  assert.deepEqual(unknown.choices, [])
  assert.equal(unknown.operator, false)
  assert.equal(unknown.judge, false)
  assert.match(unknown.unavailable ?? '', /No expected outcomes/u)
})

await test('non-production runs and unavailable reviews never enable actions from labels or judge settings', () => {
  const snapshot = { ...report, outcomes: ['pay'], judge_enabled: true }

  const views = [snapshot, { ...snapshot, can_review: true, origin: 'experiment' },
    { ...snapshot, can_review: true, status: 'running' }].map(value => parseReview(scope, value))

  for (const view of views) {
    assert.equal(view.operator, false)
    assert.equal(view.judge, false)
    assert.ok(view.unavailable)
  }
})

await test('invalid outcome lists cannot fall back to a tutorial', () => {
  const invalid = [[], [''], ['pay', 'pay'], ['pay now'], Array.from({ length: 33 }, (_, i) => String(i))]

  const attempts = invalid.map(outcomes => () => parseReview(scope, { ...report, can_review: true, outcomes }))

  for (const attempt of attempts) assert.throws(attempt)
})

const entry = { run_id: scope.run, version_id: scope.version, at: '2026-12-29T10:00:00.000000Z' }

await test('a paired benchmark cancelled before scoring keeps one receipt and no release action', () => {
  const comparison = { checker: 'ci_decision.v1', trials: 3, scores: [], cases: [], state: 'cancelled', reason: 'result_unavailable' }
  const benchmark = { ...entry, action: 'benchmark', key: 'pair', comparison }
  const snapshot = { ...report, can_review: true, entries: [benchmark,
    { ...benchmark, key: 'interrupted', comparison: { ...comparison, reason: 'stopped' } },
    { ...benchmark, action: 'stop', key: 'stop', benchmark_key: 'interrupted' },
    { ...benchmark, key: 'pending', comparison: { ...comparison, state: 'running', reason: 'partial' } },
  ] }

  const view = parseReview(scope, snapshot)

  assert.deepEqual(view.unscored, [
    { key: 'pair', checker: 'ci_decision.v1', trials: 3, state: 'cancelled', reason: 'result_unavailable' },
    { key: 'interrupted', checker: 'ci_decision.v1', trials: 3, state: 'cancelled', reason: 'stopped' },
    { key: 'pending', checker: 'ci_decision.v1', trials: 3, state: 'running', reason: null },
  ])
  assert.deepEqual(view.comparisons, [])
  assert.deepEqual(view.running, ['pending'])
  assert.deepEqual(view.finished, [])
})

await test('claims assessment and dependency waits have no unrelated quote or worker diagnosis', () => {
  const assessment = { task_id: 'claim-1', step: 'route', checker: 'a'.repeat(64), rubric: 'field_equals.v1',
    check: 'pass', reason: null, judge: 'not_selected', judge_microusd: null, model: null, needs_human_review: false }
  const snapshot = { ...report, graph: 'claims_routing', can_review: true, outcomes: ['pay', 'investigate'],
    pending: [{ path: 'payout', kind: 'dependency' }], entries: [{ ...entry, action: 'assess', assessment }] }

  const view = parseReview(scope, snapshot)

  assert.equal(view.assessments[0]?.question, '')
  assert.equal(view.assessments[0].step, 'route')
  assert.equal(view.waits[0]?.owner, null)
  assert.match(view.waits[0].cause, /dependency/u)
})

await test('a custom prompt revision requires a proposal and follow-up warnings stay visible', () => {
  const candidate = 'gv_' + '3'.repeat(26)
  const edit = { rule: 'append_review_instruction' }
  const proposal = { baseline: scope.version, candidate, edit, step: 'route' }
  const cause = { cause_id: 'a'.repeat(64), runs: [scope.run], attempts: 1, tasks: 1, step: 'route',
    status: 'confirmed', reason: 'wrong_action', proposed_change: null, allowed_changes: [edit],
    follow_up: { pinned_version: candidate, checked: 1, recurred: 1, unknown: 0, status: 'recurred', rollback_recommended: true } }

  const view = parseReview(scope, { ...report, causes: [cause], entries: [
    { ...entry, action: 'propose', proposal }, { ...entry, action: 'graph_draft', graph_draft: { proposal } },
  ] })

  assert.equal(view.causes[0]?.handoff, false)
  assert.match(view.causes[0].proposedCheck, /explicit proposal/u)
  assert.match(view.causes[0].impact, /Rollback recommended/u)
  assert.match(view.changes.join(' '), /Proposed change.*Local graph draft.*Release remains manual/u)
})

await test('recorded pairs keep measured zero separate from effort missing for graph review', () => {
  const scores = ['code', 'graph', 'candidate'].map(variant => ({ variant, version: variant === 'code' ? 'plain.v1' : scope.version,
    passed: 1, human_minutes: variant === 'candidate' ? null : '0', usd_estimate: '0', known_usd: '0' }))
  const comparison = { checker: 'd'.repeat(64), plan_digest: 'b'.repeat(64), state: 'finished', reason: 'missing_evidence',
    scores, cases: [{ case_id: 'claim', repeat: 1, code: 'fail', graph: 'fail', candidate: 'pass', change: 'fixed' }] }

  const view = parseReview(scope, { ...report, entries: [{ ...entry, action: 'benchmark', key: 'pair', comparison }] })

  assert.equal(view.comparisons[0]?.plain, 'Constant baseline')
  assert.deepEqual(view.comparisons[0].effort, { code: '0', graph: '0', candidate: null })
  assert.match(view.finished[0]?.gap ?? '', /needs human minutes/u)
})

const { module: { judgeCommand, validQuestion } } = await runnerImport<typeof import('../../src/api/judgeSettings.ts')>('./src/api/judgeSettings.ts')
const settings = {
  revision: 'c'.repeat(64), step: 'triage', destination: null, enabled: false, criterion: null,
  include_input: false, include_output: false, allow_input: true, allow_output: true, criterion_from_graph: false,
}

await test('judge settings belong to an operator and supersede only the built-in CI opt-in', () => {
  const ci = { ...report, can_review: true, judge_enabled: true }
  const configured = { ...ci, judge_settings: settings }

  const view = parseReview(scope, configured)
  const restricted = parseReview(scope, { ...configured, can_review: false })

  assert.deepEqual(view.settings, settings)
  assert.equal(view.judge, false)
  assert.equal(restricted.settings, null)
  assert.equal(parseReview(scope, ci).judge, true)
  assert.equal(parseReview(scope, { ...ci, graph: 'flaky_test' }).judge, false)
  assert.equal(parseReview(scope, { ...ci, outcomes: ['pay'] }).judge, false)
})

await test('the verified checker follows a renamed CI graph and overrides tutorial names', () => {
  const ci = { ...report, can_review: true, judge_enabled: true, graph: 'shipment_check',
    checker: 'ci_decision.v1', outcomes: ['inspect_test', 'inspect_runner', 'get_upstream_log'] }

  const renamed = parseReview(scope, ci)
  const unrelated = parseReview(scope, { ...report, can_review: true, checker: 'd'.repeat(64) })

  assert.equal(renamed.judge, true)
  assert.deepEqual(renamed.choices.map(choice => choice.value), ci.outcomes)
  assert.equal(unrelated.judge, false)
  assert.equal(unrelated.operator, false)
})

await test('a malformed policy cannot silently restore the one-shot judge', () => {
  const enabled = { ...settings, enabled: true, destination: 'router', include_output: true, criterion: 'Is it supported?' }
  const malformed = [null, { ...enabled, destination: null }, { ...enabled, revision: 'x'.repeat(64) }, { ...enabled, allow_output: false },
    { ...enabled, include_output: false }, { ...enabled, criterion: null }, { ...enabled, destination: 42 },
    { ...enabled, include_input: 'false' }, { ...enabled, evidence: 'private' }]

  const attempts = malformed.map(judge_settings => () => parseReview(scope, { ...report, can_review: true, judge_enabled: true, judge_settings }))

  for (const attempt of attempts) assert.throws(attempt)
})

await test('judge questions count printable code points and commands clear inactive fields', () => {
  const question = '🧭'.repeat(512)
  const graph = { ...settings, enabled: true, include_input: true, criterion: question, criterion_from_graph: true }

  const enabled = judgeCommand(graph)
  const disabled = judgeCommand({ ...graph, enabled: false, criterion_from_graph: false })

  assert.equal(validQuestion(question), true)
  for (const value of ['  ', 'a\nb', 'a\u202eb', 'a\u00a0b', question + '?']) assert.equal(validQuestion(value), false)
  assert.deepEqual(enabled, { action: 'judge_settings', revision: settings.revision, enabled: true,
    include_output: false, include_input: true, criterion: null })
  assert.deepEqual(disabled, { ...enabled, enabled: false, include_input: false })
})

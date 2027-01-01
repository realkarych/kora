import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as Api from '../../src/api/runReview.ts'

const { module: { classifyReviewFailure, exchangeReview, parseReview, reconcileMatrixRun, reconcileReviewReceipt, reconcileStop, ReviewRefusal } } = await runnerImport<typeof Api>('./src/api/runReview.ts')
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
  assert.equal(view.timing.period, 'Incomplete timing data')
  assert.equal(view.timing.humanMinutes, null)
  assert.equal(view.operator, false)
  assert.equal(view.outcomes, null)
  assert.equal(parseReview(scope, { ...snapshot, partial: false }).timing.period, 'Selected run')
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

  for (const badEntry of [
    { run_id: scope.run, version_id: scope.version, key: 'other', action: 'stop', at: '2026-12-29T10:00:00.000000Z' },
    { run_id: scope.run, version_id: scope.version, key: 'expected', action: 'assess', at: '2026-12-29T10:00:00.000000Z' },
    { run_id: scope.run, version_id: 'gv_' + '9'.repeat(26), key: 'expected', action: 'stop', at: '2026-12-29T10:00:00.000000Z' },
  ]) {
    Object.assign(globalThis, {
      document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
      window: { location: new URL('http://127.0.0.1:8100'), fetch: () =>
        Promise.resolve(Response.json({ run_id: scope.run, key: 'expected', entry: badEntry })) },
    })
    await assert.rejects(exchangeReview(scope, new AbortController().signal, { key: 'expected', operation: { action: 'stop', benchmark_key: 'm-1' } }))
  }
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

await test('recordedTask comes only from assessments or remarks on this run without inventing values', () => {
  const savedAssessment = { task_id: 'ticket-42', step: 'route', checker: 'a'.repeat(64), rubric: 'field_equals.v1',
    check: 'pass', reason: null, judge: 'not_selected', judge_microusd: null, model: null, needs_human_review: false }
  const savedRemark = { task_id: 'ticket-99', attempt_id: 'att_' + '1'.repeat(26), reason: 'manual', step: 'route' }

  const empty = parseReview(scope, { ...report, can_review: true, entries: [] })
  const fromAssessment = parseReview(scope, { ...report, can_review: true,
    entries: [{ ...entry, action: 'assess', assessment: savedAssessment }] })
  const fromRemark = parseReview(scope, { ...report, can_review: true,
    entries: [{ ...entry, action: 'remark', remark: savedRemark }] })
  const mixed = parseReview(scope, { ...report, can_review: true,
    entries: [{ ...entry, action: 'assess', assessment: savedAssessment }, { ...entry, action: 'remark', remark: savedRemark }] })

  assert.equal(empty.recordedTask, null)
  assert.deepEqual(empty.entryKeys, [])
  assert.equal(fromAssessment.recordedTask, 'ticket-42')
  assert.equal(fromRemark.recordedTask, 'ticket-99')
  assert.equal(mixed.recordedTask, null)
})

await test('insufficient evidence assessments are counted as unknown rather than scored', () => {
  const oversized = { task_id: 'ticket-42', step: 'route', checker: 'a'.repeat(64), rubric: 'step_review.v1',
    check: 'pass', reason: null, judge: 'insufficient_evidence', citation: null, judge_microusd: null,
    model: null, needs_human_review: true }

  const view = parseReview(scope, { ...report, can_review: true,
    entries: [{ ...entry, action: 'assess', assessment: oversized }] })

  assert.deepEqual(view.assessments[0]?.coverage, { eligible: 1, selected: 1, scored: 0, unknown: 1, notSelected: 0 })
})

await test('read_budget_exceeded distinguishes unsaved operations, stop, judge_settings, saved POST commands and ordinary 409 conflicts', async () => {
  const budget = { error: { code: 'API002', message: 'limit', retryable: false, details: { reason: 'read_budget_exceeded' } } }
  const conflict = { error: { code: 'API002', message: 'conflict', retryable: false } }
  const replies = [budget, budget, budget, budget, budget, budget, budget, conflict]
  Object.assign(globalThis, {
    document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () =>
      Promise.resolve(Response.json(replies.shift(), { status: 409 })) },
  })
  const signal = new AbortController().signal

  const getBudget = exchangeReview(scope, signal)
  const previewBudget = exchangeReview(scope, signal, { key: 'k0', operation: { action: 'matrix_preview' } })
  const draftBudget = exchangeReview(scope, signal, { key: 'kd', operation: { action: 'draft' } })
  const stopBudget = exchangeReview(scope, signal, { key: 'ks', operation: { action: 'stop', benchmark_key: 'k2' } })
  const settingsBudget = exchangeReview(scope, signal, { key: 'kj', operation: { action: 'judge_settings' } })
  const postBudget = exchangeReview(scope, signal, { key: 'k1', operation: { action: 'assess' } })
  const runBudgetReply = exchangeReview(scope, signal, { key: 'k2', operation: { action: 'matrix_run' } })
  const getConflict = exchangeReview(scope, signal)

  await Promise.all([
    assert.rejects(getBudget, { status: 409, reason: 'read_budget_exceeded',
      message: 'Review timed out or exceeded the response limit. Retry in a moment.' }),
    assert.rejects(previewBudget, { status: 409, reason: 'read_budget_exceeded',
      message: 'Review timed out or exceeded the response limit. Retry in a moment.' }),
    assert.rejects(draftBudget, { status: 409, reason: 'read_budget_exceeded',
      message: 'Review timed out or exceeded the response limit. Retry in a moment.' }),
    assert.rejects(stopBudget, { status: 409, reason: 'read_budget_exceeded',
      message: 'Stop timed out or exceeded the response limit. Refresh review to check whether the benchmark stopped before retrying.' }),
    assert.rejects(settingsBudget, { status: 409, reason: 'read_budget_exceeded',
      message: 'AI judge settings timed out or exceeded the response limit. Refresh review to check the current settings before retrying with the same request key.' }),
    assert.rejects(postBudget, { status: 409, reason: 'read_budget_exceeded',
      message: 'Review timed out or exceeded the response limit. Refresh review to check for a saved entry before retrying with the same request key.' }),
    assert.rejects(runBudgetReply, { status: 409, reason: 'read_budget_exceeded',
      message: 'Review timed out or exceeded the response limit. Refresh review to check for a saved entry before retrying with the same request key.' }),
    assert.rejects(getConflict, { status: 409, reason: null,
      message: 'Review conflict. Refresh to check for changes before retrying.' }),
  ])
})

await test('reconcileReviewReceipt applies confirmed stop progress, assessment, settings and ignores superseded replays', () => {
  const scores = ['code', 'baseline'].map((variant_id, index) => ({
    variant_id, version_id: index ? scope.version : null, profile: null,
    pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
    defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
    human_minutes: null, tokens: index ? 10 : 0, latency_ms: 10,
  }))
  const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
    state: 'running', completed: 0, trials: 2, scores, rows: [] }
  const cancelledMatrix = { ...runningMatrix, state: 'cancelled', completed: 1 }
  const pairScores = ['code', 'graph', 'candidate'].map(variant => ({
    variant, version: variant === 'code' ? 'plain.v1' : scope.version,
    passed: 1, human_minutes: '0', usd_estimate: '0', known_usd: '0',
  }))
  const runningPair = { checker: 'ci_decision.v1', plan_digest: 'b'.repeat(64), trials: 2,
    scores: pairScores, cases: [{ case_id: 'c1', repeat: 1, code: 'pass', graph: 'pass', candidate: 'pass', change: 'still_passing' }],
    state: 'running', reason: 'partial' }
  const cancelledPair = { ...runningPair, state: 'cancelled', reason: 'stopped' }
  const cause = { cause_id: 'a'.repeat(64), runs: [scope.run], attempts: 1, tasks: 1, step: 'route',
    status: 'hypothesis', reason: 'wrong_action', proposed_change: null, allowed_changes: [], follow_up: null }
  const secondCause = { ...cause, cause_id: 'c'.repeat(64), status: 'confirmed' }
  const initial = parseReview(scope, {
    ...report, can_review: true, judge_settings: settings, evidence_expires_at: '2099-01-03T00:00:00.000000Z',
    causes: [cause, secondCause], entries: [
      { ...entry, action: 'matrix_run', key: 'm-1', matrix: runningMatrix },
      { ...entry, action: 'benchmark', key: 'p-1', comparison: runningPair },
      { ...entry, action: 'confirm', key: 'c-old', cause_id: secondCause.cause_id, at: '2026-12-29T10:00:00.000000Z' },
    ],
  })
  const nextSettings = { ...settings, enabled: true, destination: 'router', include_output: true,
    criterion: 'Valid?', revision: 'd'.repeat(64) }
  const savedAssess = { task_id: 'task-1', step: 'route', checker: 'a'.repeat(64), rubric: 'field_equals.v1',
    check: 'pass', reason: null, judge: 'not_selected', judge_microusd: null, model: null, needs_human_review: false }

  const afterSettings = reconcileReviewReceipt(scope, initial, 'judge_settings',
    { action: 'judge_settings' }, { judge_settings: nextSettings })
  const afterMatrixStop = reconcileReviewReceipt(scope, afterSettings, 'stop',
    { action: 'stop', benchmark_key: 'm-1' }, { entry: { key: 'stop-1', action: 'stop', benchmark_key: 'm-1',
      at: '2026-12-29T10:01:00.000000Z', expires_at: '2099-01-01T00:00:00.000000Z', matrix: cancelledMatrix } })
  const afterPairStop = reconcileReviewReceipt(scope, afterMatrixStop, 'stop',
    { action: 'stop', benchmark_key: 'p-1' }, { entry: { key: 'stop-2', action: 'stop', benchmark_key: 'p-1',
      at: '2026-12-29T10:05:00.000000Z', expires_at: '2099-01-02T00:00:00.000000Z', comparison: cancelledPair } })
  const afterAssess = reconcileReviewReceipt(scope, afterPairStop, 'assess',
    { action: 'assess', task_id: 'task-1' }, { entry: { key: 'assess-1', at: '2026-12-29T10:03:00.000000Z', assessment: savedAssess } })
  const afterReject = reconcileReviewReceipt(scope, afterAssess, 'reject',
    { action: 'reject', cause_id: cause.cause_id }, { entry: { key: 'reject-1', at: '2026-12-29T10:04:00.000000Z' } })
  const afterStaleReplay = reconcileReviewReceipt(scope, afterReject, 'confirm',
    { action: 'confirm', cause_id: cause.cause_id }, { entry: { key: 'confirm-old', at: '2026-12-29T10:03:30.000000Z' } })
  const afterSameTimeConfirm = reconcileReviewReceipt(scope, afterStaleReplay, 'confirm',
    { action: 'confirm', cause_id: cause.cause_id }, { entry: { key: 'confirm-tie', at: '2026-12-29T10:04:00.000000Z' } })
  const afterRecoveredReject = reconcileReviewReceipt(scope, afterSameTimeConfirm, 'reject',
    { action: 'reject', cause_id: secondCause.cause_id }, { entry: { key: 'reject-2', at: '2026-12-29T10:02:00.000000Z' } })
  const finishedMatrix = { ...runningMatrix, state: 'finished', completed: 2 }
  const afterMatrixRun = reconcileReviewReceipt(scope, initial, 'matrix_run',
    { action: 'matrix_run' }, { entry: { key: 'm-1', action: 'matrix_run',
      at: '2026-12-29T10:06:00.000000Z', expires_at: '2099-01-01T00:00:00.000000Z', matrix: finishedMatrix } })

  assert.deepEqual(afterSettings?.settings, nextSettings)
  assert.ok(afterMatrixStop)
  assert.equal(afterMatrixStop.expires, Date.parse('2099-01-01T00:00:00.000000Z'))
  assert.deepEqual(afterMatrixStop.running, ['p-1'])
  const [stoppedMatrix] = afterMatrixStop.matrices
  assert.ok(stoppedMatrix)
  assert.equal(stoppedMatrix.state, 'cancelled')
  assert.equal(stoppedMatrix.completed, 1)
  assert.ok(afterPairStop)
  assert.equal(afterPairStop.expires, Date.parse('2099-01-01T00:00:00.000000Z'))
  assert.deepEqual(afterPairStop.running, [])
  const [stoppedPair] = afterPairStop.comparisons
  assert.ok(stoppedPair)
  assert.match(stoppedPair.decision, /cancelled · stopped/u)
  assert.equal(afterAssess?.recordedTask, 'task-1')
  assert.equal(afterAssess.assessments.length, 1)
  assert.equal(afterReject?.causes[0]?.status, 'rejected')
  assert.equal(afterStaleReplay?.causes[0]?.status, 'rejected')
  assert.equal(afterSameTimeConfirm?.causes[0]?.status, 'rejected')
  assert.equal(afterRecoveredReject?.causes[1]?.status, 'rejected')
  assert.ok(afterMatrixRun)
  assert.deepEqual(afterMatrixRun.running, ['p-1'])
  assert.equal(afterMatrixRun.expires, Date.parse('2099-01-01T00:00:00.000000Z'))
  const [completedMatrix] = afterMatrixRun.matrices
  assert.ok(completedMatrix)
  assert.equal(completedMatrix.state, 'finished')
  assert.equal(completedMatrix.completed, 2)
  assert.throws(() => reconcileReviewReceipt(scope, initial, 'stop',
    { action: 'stop', benchmark_key: 'm-1' }, { key: 'stop-b', entry: { key: 'stop-b', action: 'stop', benchmark_key: 'm-other',
      at: '2026-12-29T10:01:00.000000Z', matrix: cancelledMatrix } }))
  assert.throws(() => reconcileReviewReceipt(scope, initial, 'stop',
    { action: 'stop', benchmark_key: 'm-1' }, { key: 'stop-expected', entry: { key: 'stop-nested-other', action: 'stop', benchmark_key: 'm-1',
      at: '2026-12-29T10:01:00.000000Z', matrix: cancelledMatrix } }))
  assert.throws(() => reconcileReviewReceipt(scope, initial, 'stop',
    { action: 'stop', benchmark_key: 'm-1' }, { key: 'stop-empty', entry: { key: 'stop-empty', action: 'stop', benchmark_key: 'm-1',
      at: '2026-12-29T10:01:00.000000Z' } }))
  assert.throws(() => reconcileReviewReceipt(scope, initial, 'stop',
    { action: 'stop', benchmark_key: 'm-1' }, { key: 'stop-both', entry: { key: 'stop-both', action: 'stop', benchmark_key: 'm-1',
      at: '2026-12-29T10:01:00.000000Z', matrix: cancelledMatrix, comparison: cancelledPair } }))
  assert.throws(() => reconcileReviewReceipt(scope, initial, 'stop',
    { action: 'stop', benchmark_key: 'p-1' }, { key: 'stop-pair-run', entry: { key: 'stop-pair-run', action: 'stop', benchmark_key: 'p-1',
      at: '2026-12-29T10:01:00.000000Z', comparison: runningPair } }))
  assert.throws(() => reconcileReviewReceipt(scope, initial, 'stop',
    { action: 'stop', benchmark_key: 'm-1' }, { key: 'stop-run', entry: { key: 'stop-run', action: 'stop', benchmark_key: 'm-1',
      at: '2026-12-29T10:01:00.000000Z', matrix: runningMatrix } }))
  assert.throws(() => reconcileReviewReceipt(scope, initial, 'stop',
    { action: 'stop', benchmark_key: 'm-1' }, { key: 'stop-wrong', entry: { key: 'stop-wrong', action: 'matrix_run', benchmark_key: 'm-1',
      at: '2026-12-29T10:01:00.000000Z', matrix: cancelledMatrix } }))
  assert.throws(() => parseReview(scope, {
    ...report, evidence_expires_at: null,
    entries: [{ ...entry, action: 'stop', key: 'expired-entry', expires_at: '2001-02-01T00:00:00.000000Z' }],
  }))
})

await test('benchmark evidence validates matrix states, refuses terminal regressions, recovers stop-only history and enforces stop target kinds', () => {
  const scores = ['code', 'baseline'].map((variant_id, index) => ({
    variant_id, version_id: index ? scope.version : null, profile: null,
    pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
    defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
    human_minutes: null, tokens: index ? 10 : 0, latency_ms: 10,
  }))
  const makeMatrix = (state: string, completed = 1) => ({
    mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
    state, completed, trials: 2, scores, rows: [],
  })
  const pairScores = ['code', 'graph', 'candidate'].map(variant => ({
    variant, version: variant === 'code' ? 'plain.v1' : scope.version,
    passed: 1, human_minutes: '0', usd_estimate: '0', known_usd: '0',
  }))
  const cancelledScored = {
    checker: 'ci_decision.v1', plan_digest: 'b'.repeat(64), trials: 2,
    scores: pairScores,
    cases: [{ case_id: 'c1', repeat: 1, code: 'pass', graph: 'pass', candidate: 'pass', change: 'still_passing' }],
    state: 'cancelled', reason: 'stopped',
  }
  const cancelledUnscored = {
    checker: 'ci_decision.v1', trials: 2, scores: [], cases: [],
    state: 'cancelled', reason: 'stopped',
  }
  const runningScored = { ...cancelledScored, state: 'running', reason: 'partial' }
  const runningUnscored = { ...cancelledUnscored, state: 'running', reason: 'partial' }
  const origAt = '2026-12-29T10:00:00.000000Z'
  const stopAt = '2026-12-29T10:05:00.000000Z'

  const allKnownStates = parseReview(scope, {
    ...report, can_review: true,
    entries: (['running', 'finished', 'cancelled', 'failed', 'timeout'] as const).map((state, index) => ({
      ...entry, at: origAt, action: 'matrix_run', key: 'm-' + String(index), matrix: makeMatrix(state),
    })),
  })
  const stopOnlyView = parseReview(scope, {
    ...report, can_review: true,
    entries: [
      { ...entry, at: stopAt, action: 'stop', key: 'stop-m', benchmark_key: 'm-rot', matrix: makeMatrix('cancelled') },
      { ...entry, at: stopAt, action: 'stop', key: 'stop-s', benchmark_key: 'p-scored-rot', comparison: cancelledScored },
      { ...entry, at: stopAt, action: 'stop', key: 'stop-u', benchmark_key: 'p-unscored-rot', comparison: cancelledUnscored },
    ],
  })
  const dedupStopFirst = parseReview(scope, {
    ...report, can_review: true,
    entries: [
      { ...entry, at: stopAt, action: 'stop', key: 'stop-m', benchmark_key: 'm-both', matrix: makeMatrix('cancelled', 1) },
      { ...entry, at: origAt, action: 'matrix_run', key: 'm-both', matrix: makeMatrix('running', 0) },
      { ...entry, at: stopAt, action: 'stop', key: 'stop-p', benchmark_key: 'p-both', comparison: cancelledScored },
      { ...entry, at: origAt, action: 'benchmark', key: 'p-both', comparison: runningScored },
    ],
  })
  const dedupOriginalFirst = parseReview(scope, {
    ...report, can_review: true,
    entries: [
      { ...entry, at: origAt, action: 'matrix_run', key: 'm-both', matrix: makeMatrix('cancelled', 1) },
      { ...entry, at: stopAt, action: 'stop', key: 'stop-m', benchmark_key: 'm-both', matrix: makeMatrix('cancelled', 1) },
    ],
  })
  const baseWithTargets = parseReview(scope, {
    ...report, can_review: true, evidence_expires_at: '2099-01-05T00:00:00.000000Z',
    entries: [
      { ...entry, at: origAt, action: 'matrix_run', key: 'm-1', matrix: makeMatrix('running', 0) },
      { ...entry, at: origAt, action: 'benchmark', key: 'p-1', comparison: runningScored },
      { ...entry, at: origAt, action: 'benchmark', key: 'u-1', comparison: runningUnscored },
    ],
  })
  const stoppedMatrixView = reconcileStop(baseWithTargets, 'm-1', {
    key: 'stop-1', action: 'stop', benchmark_key: 'm-1', at: stopAt, matrix: makeMatrix('cancelled', 1),
  }, 'stop-1', 'matrix')
  const afterDelayedCheckpoint = reconcileMatrixRun(stoppedMatrixView, 'm-1', {
    key: 'm-1', action: 'matrix_run', at: origAt, expires_at: '2099-01-02T00:00:00.000000Z', matrix: makeMatrix('running', 0),
  }, 'm-1', true)
  const finishedFromGet = parseReview(scope, {
    ...report, can_review: true, evidence_expires_at: '2099-01-05T00:00:00.000000Z',
    entries: [{ ...entry, at: origAt, action: 'matrix_run', key: 'm-done', matrix: makeMatrix('finished', 2) }],
  })
  const afterLateTerminalOverride = reconcileMatrixRun(finishedFromGet, 'm-done', {
    key: 'm-done', action: 'matrix_run', at: stopAt, expires_at: '2099-01-03T00:00:00.000000Z', matrix: makeMatrix('timeout', 1),
  }, 'm-done')
  const afterSettledAbsent = reconcileMatrixRun(parseReview(scope, { ...report, can_review: true }), 'm-gone', {
    key: 'm-gone', action: 'matrix_run', at: origAt, matrix: makeMatrix('running', 0),
  }, 'm-gone', true)
  const stoppedScoredView = reconcileStop(baseWithTargets, 'p-1', {
    key: 'stop-p1', action: 'stop', benchmark_key: 'p-1', at: stopAt, comparison: cancelledScored,
  }, 'stop-p1', 'comparison')
  const stoppedUnscoredView = reconcileStop(stoppedScoredView, 'u-1', {
    key: 'stop-u1', action: 'stop', benchmark_key: 'u-1', at: stopAt, comparison: cancelledUnscored,
  }, 'stop-u1', 'comparison')
  const afterDelayedBenchmark = reconcileReviewReceipt(scope, stoppedScoredView, 'benchmark', { action: 'benchmark' }, {
    key: 'p-1', entry: { key: 'p-1', action: 'benchmark', at: origAt, comparison: runningScored },
  })

  assert.deepEqual(allKnownStates.matrices.map(item => item.state), ['running', 'finished', 'cancelled', 'failed', 'timeout'])
  assert.deepEqual(allKnownStates.running, ['m-0'])
  for (const invalidState of ['preview', 'done', '']) {
    assert.throws(() => parseReview(scope, {
      ...report, can_review: true,
      entries: [{ ...entry, at: origAt, action: 'matrix_run', key: 'm-bad', matrix: makeMatrix(invalidState) }],
    }))
    assert.throws(() => reconcileMatrixRun(baseWithTargets, 'm-1', {
      key: 'm-1', action: 'matrix_run', at: origAt, matrix: makeMatrix(invalidState),
    }))
  }
  assert.equal(stopOnlyView.matrices.length, 1)
  assert.equal(stopOnlyView.matrices[0]?.key, 'm-rot')
  assert.equal(stopOnlyView.matrices[0].state, 'cancelled')
  assert.equal(stopOnlyView.matrices[0].at, stopAt)
  assert.equal(stopOnlyView.comparisons.length, 1)
  assert.equal(stopOnlyView.comparisons[0]?.key, 'p-scored-rot')
  assert.equal(stopOnlyView.unscored.length, 1)
  assert.equal(stopOnlyView.unscored[0]?.key, 'p-unscored-rot')
  assert.deepEqual(stopOnlyView.running, [])
  assert.equal(dedupStopFirst.matrices.length, 1)
  assert.equal(dedupStopFirst.matrices[0]?.state, 'cancelled')
  assert.equal(dedupStopFirst.matrices[0].at, origAt)
  assert.equal(dedupStopFirst.comparisons.length, 1)
  assert.match(dedupStopFirst.comparisons[0]?.decision ?? '', /cancelled · stopped/u)
  assert.deepEqual(dedupStopFirst.running, [])
  assert.equal(dedupOriginalFirst.matrices.length, 1)
  assert.equal(dedupOriginalFirst.matrices[0]?.at, origAt)
  assert.equal(afterDelayedCheckpoint.matrices.find(item => item.key === 'm-1')?.state, 'cancelled')
  assert.equal(afterDelayedCheckpoint.matrices.find(item => item.key === 'm-1')?.completed, 1)
  assert.equal(afterDelayedCheckpoint.running.includes('m-1'), false)
  assert.equal(afterDelayedCheckpoint.expires, Date.parse('2099-01-02T00:00:00.000000Z'))
  assert.equal(afterLateTerminalOverride.matrices.find(item => item.key === 'm-done')?.state, 'finished')
  assert.equal(afterLateTerminalOverride.matrices.find(item => item.key === 'm-done')?.completed, 2)
  assert.equal(afterLateTerminalOverride.running.includes('m-done'), false)
  assert.equal(afterLateTerminalOverride.expires, Date.parse('2099-01-03T00:00:00.000000Z'))
  assert.deepEqual(afterSettledAbsent.matrices, [])
  assert.deepEqual(afterSettledAbsent.running, [])
  assert.equal(stoppedUnscoredView.unscored.find(item => item.key === 'u-1')?.state, 'cancelled')
  assert.match(stoppedUnscoredView.comparisons.find(item => item.key === 'p-1')?.decision ?? '', /cancelled · stopped/u)
  assert.equal(afterDelayedBenchmark?.running.includes('p-1'), false)
  assert.throws(() => reconcileStop(baseWithTargets, 'm-1', {
    key: 'stop-wrong-kind', action: 'stop', benchmark_key: 'm-1', at: stopAt, comparison: cancelledScored,
  }))
  assert.throws(() => reconcileStop(baseWithTargets, 'm-1', {
    key: 'stop-wrong-kind-u', action: 'stop', benchmark_key: 'm-1', at: stopAt, comparison: cancelledUnscored,
  }))
  assert.throws(() => reconcileStop(baseWithTargets, 'p-1', {
    key: 'stop-wrong-kind-m', action: 'stop', benchmark_key: 'p-1', at: stopAt, matrix: makeMatrix('cancelled'),
  }))
  assert.throws(() => reconcileStop(baseWithTargets, 'u-1', {
    key: 'stop-wrong-kind-um', action: 'stop', benchmark_key: 'u-1', at: stopAt, matrix: makeMatrix('cancelled'),
  }))
  assert.throws(() => reconcileStop(parseReview(scope, { ...report, can_review: true }), 'm-unseen', {
    key: 'stop-builder-wrong', action: 'stop', benchmark_key: 'm-unseen', at: stopAt, comparison: cancelledScored,
  }, 'stop-builder-wrong', 'matrix'))
  assert.throws(() => parseReview(scope, {
    ...report, can_review: true,
    entries: [
      { ...entry, at: stopAt, action: 'stop', key: 'stop-x', benchmark_key: 'm-x', comparison: cancelledScored },
      { ...entry, at: origAt, action: 'matrix_run', key: 'm-x', matrix: makeMatrix('running') },
    ],
  }))
  assert.throws(() => parseReview(scope, {
    ...report, can_review: true,
    entries: [{ ...entry, at: stopAt, action: 'stop', key: 'stop-exp', benchmark_key: 'm-exp',
      expires_at: '2001-02-01T00:00:00.000000Z', matrix: makeMatrix('cancelled') }],
  }))
})

await test('classifyReviewFailure consolidates auth, definitive refusals, transient statuses and real unreadable POST decoders', async () => {
  const doc = { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null }
  const capture = async (reply: () => Promise<Response>, command?: { key: string; operation: object }) => {
    Object.assign(globalThis, {
      document: doc,
      window: { location: new URL('http://127.0.0.1:8100'), fetch: reply },
    })
    return exchangeReview(scope, new AbortController().signal, command).catch((error: unknown) => error)
  }
  const assess = { key: 'k-post', operation: { action: 'assess' } }
  const network = await capture(() => Promise.reject(new TypeError('offline')), assess)
  const truncatedJson = await capture(() => Promise.resolve(
    new Response('{"run_id":', { status: 200, headers: { 'Content-Type': 'application/json' } }),
  ), assess)
  const wrongContentType = await capture(() => Promise.resolve(
    new Response('<html>ok</html>', { status: 200, headers: { 'Content-Type': 'text/html' } }),
  ), assess)
  const emptyBody = await capture(() => Promise.resolve(
    new Response('', { status: 200, headers: { 'Content-Type': 'application/json' } }),
  ), assess)
  const oversized = await capture(() => Promise.resolve(
    new Response('x'.repeat(524289), { status: 200, headers: { 'Content-Type': 'application/json' } }),
  ), assess)
  const wrongReceipt = await capture(() => Promise.resolve(
    Response.json({ run_id: scope.run, key: 'different' }),
  ), assess)
  const unexpectedCreated = await capture(() => Promise.resolve(
    Response.json({ run_id: scope.run, key: 'k-post' }, { status: 201 }),
  ), assess)
  const cases: [unknown, 'GET' | 'POST', string][] = [
    [new ReviewRefusal(401, 'POST'), 'POST', 'expired'],
    [new ReviewRefusal(403, 'GET'), 'GET', 'denied'],
    [new ReviewRefusal(404, 'POST'), 'POST', 'missing'],
    [new ReviewRefusal(422, 'POST'), 'POST', 'definitive'],
    [new ReviewRefusal(422, 'GET'), 'GET', 'invalid'],
    [new ReviewRefusal(400, 'POST'), 'POST', 'definitive'],
    [new ReviewRefusal(409, 'POST', null), 'POST', 'definitive'],
    [new ReviewRefusal(409, 'GET', null), 'GET', 'definitive'],
    [new ReviewRefusal(409, 'POST', 'read_budget_exceeded', 'matrix_run'), 'POST', 'transient'],
    [new ReviewRefusal(408, 'GET'), 'GET', 'transient'],
    [new ReviewRefusal(429, 'POST'), 'POST', 'transient'],
    [new ReviewRefusal(500, 'GET'), 'GET', 'transient'],
    [new ReviewRefusal(502, 'GET'), 'GET', 'transient'],
    [new ReviewRefusal(503, 'POST'), 'POST', 'transient'],
    [new ReviewRefusal(504, 'POST'), 'POST', 'transient'],
    [network, 'POST', 'transient'],
    [truncatedJson, 'POST', 'transient'],
    [truncatedJson, 'GET', 'invalid'],
    [wrongContentType, 'POST', 'transient'],
    [wrongContentType, 'GET', 'invalid'],
    [emptyBody, 'POST', 'transient'],
    [emptyBody, 'GET', 'invalid'],
    [oversized, 'POST', 'transient'],
    [oversized, 'GET', 'invalid'],
    [wrongReceipt, 'POST', 'transient'],
    [wrongReceipt, 'GET', 'invalid'],
    [unexpectedCreated, 'POST', 'transient'],
    [unexpectedCreated, 'GET', 'invalid'],
  ]

  const actual = cases.map(([error, method]) => classifyReviewFailure(error, scope.marker, method))
  doc.cookie = 'kora_csrf=' + 'b'.repeat(64)
  const changed = classifyReviewFailure(truncatedJson, scope.marker, 'POST')

  assert.deepEqual(actual, cases.map(([, , expected]) => expected))
  assert.equal(changed, 'expired')
})

await test('identity change expires the session immediately at stalled 403 and 200 headers', async () => {
  const stalled = (status: number) => new Response(new ReadableStream({ start() { return undefined } }),
    { status, headers: { 'Content-Type': 'application/json' } })
  const events: string[] = []
  const session = { ...scope, expire: () => events.push('expired'), onAccessLost: () => events.push('denied') }
  const doc = { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null }
  let releaseHeaders!: (response: Response) => void
  Object.assign(globalThis, {
    document: doc,
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () => new Promise<Response>(resolve => {
      releaseHeaders = resolve
    }) },
  })

  const changedOn403 = exchangeReview(session, new AbortController().signal)
  doc.cookie = 'kora_csrf=' + 'b'.repeat(64)
  releaseHeaders(stalled(403))
  await assert.rejects(changedOn403, { status: 401 })

  doc.cookie = 'kora_csrf=' + scope.marker
  const changedOn200 = exchangeReview(session, new AbortController().signal)
  doc.cookie = 'kora_csrf=' + 'c'.repeat(64)
  releaseHeaders(stalled(200))
  await assert.rejects(changedOn200, { status: 401 })

  doc.cookie = 'kora_csrf=' + scope.marker
  const cancelled = new AbortController()
  const abortedOnChange = exchangeReview(session, cancelled.signal)
  doc.cookie = 'kora_csrf=' + 'd'.repeat(64)
  cancelled.abort()
  releaseHeaders(stalled(403))
  await assert.rejects(abortedOnChange, { reason: 'cancelled' })

  assert.deepEqual(events, ['expired', 'expired'])
})

await test('a 403 notifies access loss promptly on an active request but never after caller cancellation', async () => {
  const stalled = (status: number) => new Response(new ReadableStream({ start() { return undefined } }),
    { status, headers: { 'Content-Type': 'application/json' } })
  const events: string[] = []
  const session = { ...scope, expire: () => events.push('expired'), onAccessLost: () => events.push('denied') }
  const active = new AbortController()
  const activeUnauth = new AbortController()
  const cancelled = new AbortController()
  const cancelledUnauth = new AbortController()
  Object.assign(globalThis, {
    document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () => Promise.resolve(stalled(403)) },
  })

  const promptDenial = exchangeReview(session, active.signal)
  await assert.rejects(promptDenial, { status: 403, message: 'Check Operator and transcript access.' })

  Object.assign(globalThis, {
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () => Promise.resolve(stalled(401)) },
  })
  const promptExpiry = exchangeReview(session, activeUnauth.signal)
  await assert.rejects(promptExpiry, { status: 401 })

  Object.assign(globalThis, {
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () => {
      cancelled.abort()
      return Promise.resolve(stalled(403))
    } },
  })
  const abortedDenial = exchangeReview(session, cancelled.signal)
  await assert.rejects(abortedDenial, { reason: 'cancelled' })

  Object.assign(globalThis, {
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () => {
      cancelledUnauth.abort()
      return Promise.resolve(stalled(401))
    } },
  })
  const abortedExpiry = exchangeReview(session, cancelledUnauth.signal)
  await assert.rejects(abortedExpiry, { reason: 'cancelled' })

  assert.deepEqual(events, ['denied', 'expired'])
})

await test('interrupted response streams preserve transient 200, deny 403 and preserve definitive 422 for GET and POST', async () => {
  const broken = (status: number) => new Response(new ReadableStream({
    pull(controller) { controller.error(new TypeError('stream dropped')) },
  }), { status, headers: { 'Content-Type': 'application/json' } })
  const events: string[] = []
  const session = { ...scope, expire: () => events.push('expired'), onAccessLost: () => events.push('denied') }
  const replies = [broken(200), broken(403), broken(422), broken(422), broken(500)]
  Object.assign(globalThis, {
    document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () => Promise.resolve(replies.shift()) },
  })
  const signal = new AbortController().signal

  const interrupted = exchangeReview(session, signal)
  const denied = exchangeReview(session, signal)
  const invalidGet = exchangeReview(session, signal)
  const invalidPost = exchangeReview(session, signal, { key: 'k-422', operation: { action: 'matrix_run' } })
  const serverError = exchangeReview(session, signal)

  await assert.rejects(interrupted, { reason: 'stream' })
  await assert.rejects(denied, { status: 403, message: 'Check Operator and transcript access.' })
  await assert.rejects(invalidGet, { status: 422,
    message: 'Review timing unavailable. Ask an operator to check the saved event order for this version.' })
  const postError = await invalidPost.catch((error: unknown) => error)
  assert(postError instanceof ReviewRefusal)
  assert.equal(postError.status, 422)
  assert.equal(classifyReviewFailure(postError, scope.marker, 'POST'), 'definitive')
  await assert.rejects(serverError, { status: 500, message: 'Service unavailable. Refresh review and retry.' })
  assert.deepEqual(events, ['denied'])
})

const local = { ...settings, enabled: true, destination: 'personal_pi_v1', include_output: true, criterion: 'Correct?' }
const step = { action: 'assess', judge_revision: settings.revision }
const ci = { action: 'assess', judge: true }

for (const [name, operation, saved, duration] of [
  ['read', undefined, null, 6500],
  ['benchmark', { action: 'benchmark' }, local, 17000],
  ['save settings', { action: 'judge_settings' }, local, 17000],
  ['skip', { action: 'assess', judge: false }, null, 17000],
  ['disabled', step, settings, 17000],
  ['remote', step, { ...local, destination: 'remote' }, 17000],
  ['prefixed remote', step, { ...local, destination: 'personal_remote' }, 17000],
  ['team', ci, null, 17000],
  ['step pi', step, local, 40000],
  ['step codex', step, { ...local, destination: 'personal_codex_v1' }, 40000],
  ['step claude', step, { ...local, destination: 'personal_claude_v1' }, 40000],
  ['CI', ci, null, 40000],
  ['caller abort', step, local, 100],
] as const) {
  await test(`review deadline for ${name}`, async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] })
    const secure = name === 'team' || name === 'CI'
    const cookie = (secure ? '__Host-kora_csrf=' : 'kora_csrf=') + scope.marker
    const location = new URL(secure ? 'https://127.0.0.1:8100' : 'http://127.0.0.1:8100')
    const calls: AbortSignal[] = []
    Object.assign(globalThis, {
      document: { cookie, querySelector: () => name === 'team' ? { getAttribute: () => 'oidc' } : null },
      window: { location, fetch: (_path: string, init: RequestInit) => {
        const signal = init.signal
        assert.ok(signal)
        calls.push(signal)
        return new Promise<Response>((_, reject) => {
          signal.addEventListener('abort', () => { reject(new Error()) })
        })
      } },
    })
    const caller = new AbortController()
    const command = operation && { key: 'test', operation }
    if (name === 'caller abort') setTimeout(() => { caller.abort() }, duration)

    const request = exchangeReview(scope, caller.signal, command, saved)
    t.mock.timers.tick(duration - 1)
    const pending = calls[0]?.aborted === false
    t.mock.timers.tick(1)

    assert.equal(pending, true)
    assert.equal(calls[0]?.aborted, true)
    await assert.rejects(request)
    assert.equal(calls.length, 1)
  })
}

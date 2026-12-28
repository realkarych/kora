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

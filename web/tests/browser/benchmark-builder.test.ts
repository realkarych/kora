import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as Api from '../../src/api/benchmark.ts'

const { module: { effort, matrixLimits, previewMatrix, recordingLimit } } = await runnerImport<typeof Api>('./src/api/benchmark.ts')

await test('effort is optional per graph variant and follows case and repeat order', () => {
  const variants = [[], ['0', '2', '1', '10080']]

  const fields = variants.map(values => effort(values, 4))

  assert.deepEqual(fields, [{}, { human_minutes: [0, 2, 1, 10080] }])
})

await test('partial, fractional, negative and out-of-range effort cannot become a zero or reach preview', () => {
  const inputs = [['0'], ['0', ''], ['1', ' '], ['1', '0.5'], ['1', '-1'], ['0', '10081'], ['0', '2e2'], ['0', '0', '1']]

  const attempts = inputs.map(values => () => effort(values, 2))

  for (const attempt of attempts) assert.throws(attempt)
})

const request = { mode: 'live', repeats: 1, plain: true, soft_usd: null, variants: [{ variant_id: 'routing' }],
  limits: { max_trials: 36, max_attempts: 4, max_events: 400, max_parallel: 1, timeout_seconds: 10 } }
const cell = { case_id: 'claim', repeat: 1, variant_id: 'routing', issue: null }
const preview = { ...request, baseline: 'routing', checker: 'f'.repeat(64), state: 'preview', plan_digest: 'a'.repeat(64),
  publication: false, external_writes: false, production_triggers: false, inbox_waits: 0, trials: 2, with_model: 1,
  without_model: 1, usd_estimate: null, known_usd: '0', budget: 'unknown', preflight: [{ ...cell, variant_id: 'code' }, cell] }

await test('recorded previews and hints use the recording limits and keep live inference unchanged', () => {
  const recorded = { ...request, mode: 'recorded', limits: matrixLimits(false, 2) }
  const response = { ...preview, ...recorded, preflight: [preview.preflight[0], { ...cell, issue: 'recording_limit' }] }

  const blocked = previewMatrix(response, recorded, ['claim'])
  const changed = () => previewMatrix({ ...response, limits: matrixLimits(true, 2) }, recorded, ['claim'])

  assert.deepEqual(matrixLimits(true, 1), request.limits)
  assert.deepEqual(recorded.limits, { ...request.limits, max_attempts: 64, max_parallel: 2 })
  assert.equal(recordingLimit(), '64 attempts and 400 events')
  assert.match(blocked.hints[0] ?? '', /64 attempts and 400 events/u)
  assert.throws(changed)
})

await test('eligibility comes from preflight for the selected rule, version and profile', () => {
  const issues = ['unsupported_graph', 'profile_unavailable', 'input_mismatch', 'recording_limit', 'recording_mismatch']

  const blocked = issues.map(issue => previewMatrix({ ...preview, preflight: [preview.preflight[0], { ...cell, issue }] }, request, ['claim']))
  const accepted = previewMatrix(preview, request, ['claim'])

  assert.deepEqual(accepted.issues, [])
  assert.equal(accepted.cost, null)
  assert.equal(accepted.known, '0')
  assert.equal(accepted.budget, 'unknown')
  for (const result of blocked) assert.match(result.issues[0] ?? '', /claim · Round 1 · routing/u)
  assert.match(blocked[0]?.hints[0] ?? '', /one isolated structured agent/u)
  assert.match(blocked[1]?.hints[0] ?? '', /profile/u)
  assert.match(blocked[2]?.hints[0] ?? '', /input schema/u)
  assert.match(blocked[3]?.hints[0] ?? '', /400 events/u)
  assert.match(blocked[4]?.hints[0] ?? '', /matching inputs/u)
})

await test('a changed workload or incomplete risk check cannot authorize the preview', () => {
  const changes = [{ mode: 'recorded' }, { baseline: 'another' }, { limits: { ...request.limits, max_parallel: 2 } },
    { repeats: 2 }, { budget: 'within' }, { external_writes: true }, { production_triggers: true }, { publication: true },
    { inbox_waits: 1 }, { with_model: 0 }, { preflight: [cell, cell] }, { preflight: [{ ...cell, case_id: 'other' }, cell] }]

  const attempts = changes.map(change => () => previewMatrix({ ...preview, ...change }, request, ['claim']))

  for (const attempt of attempts) assert.throws(attempt)
})

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement, type FunctionComponent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { runnerImport } from 'vite'
import type { Matrix } from '../../src/api/benchmark.ts'

const { module: { default: Scatter } } = await runnerImport<{ default: FunctionComponent<{ report: Matrix }> }>('./src/BenchmarkScatter.tsx')

const base = {
  id: 'original', version: 'gv_example', profile: 'alpha', quality: 0.5, first: 0.5, stable: 0.5,
  incomplete: 0, masked: false, pareto: false, cost: '0.3', known: '0.3', minutes: null, tokens: 300, latency: 17,
}
const report: Matrix = {
  key: 'comparison', checker: 'checkout.v1', baseline: 'original', state: 'finished', mode: 'live', completed: 8, trials: 8,
  scores: [base, { ...base, id: 'small', profile: 'beta', cost: '0.1', known: '0.1', pareto: true },
    { ...base, id: 'subscription', cost: null, known: null, masked: true },
    { ...base, id: 'incomplete', cost: null, incomplete: 1 }],
  rows: [
    { id: 'original', name: 'checkout', repeat: 1, change: 'still_passing', outcome: 'pass', masked: false },
    { id: 'original', name: 'upstream', repeat: 1, change: 'still_failing', outcome: 'fail', masked: false },
    { id: 'small', name: 'checkout', repeat: 1, change: 'regressed', outcome: 'fail', masked: false },
    { id: 'small', name: 'upstream', repeat: 1, change: 'fixed', outcome: 'pass', masked: false },
  ],
}

await test('zero completed trials have unknown pass rates until there is an observation', () => {
  const states = ['timeout', 'running', 'failed', 'cancelled'] as const
  const scores = report.scores.slice(0, 2).map(score => ({ ...score, quality: 0, first: 0, stable: 0, incomplete: 4 }))
  const empty = { ...report, scores, completed: 0, rows: [] }

  const receipts = states.map(state => renderToStaticMarkup(createElement(Scatter, { report: { ...empty, state } })))
  const partial = renderToStaticMarkup(createElement(Scatter, { report: { ...empty, state: 'timeout', completed: 1 } }))

  for (const html of receipts) {
    assert.match(html, /0 of 8 trials completed.*Pass rates are unknown/u)
    assert.doesNotMatch(html, /0%|benchmark-plot|Horizontal axis|Unknown state/u)
  }
  assert.match(receipts.join(''), /Timed out.*Running.*Refresh review.*Failed.*Cancelled/u)
  assert.match(partial, /timeout · 1 of 8 trials.*benchmark-plot.*0%/u)
})

await test('graph prices take priority, then coverage, with ties going to tokens', () => {
  const code = { ...base, id: 'code', cost: '0', version: null, profile: null, tokens: 0 }
  const subscription = { ...base, cost: null, known: '0' }
  const other = { ...subscription, id: 'other' }
  const cases = [
    [code, subscription, other],
    [code, subscription, { ...other, tokens: null }],
    [code, { ...subscription, tokens: null, latency: null }],
    [code, { ...base, cost: '0' }, other],
    [code, subscription, { ...other, cost: '0.1' }],
    [base, { ...base, id: 'other' }],
  ]

  const charts = cases.map(scores => renderToStaticMarkup(createElement(Scatter, { report: { ...report, scores } })))

  assert.deepEqual(charts.map(html => /aria-label="Pass rate by ([^"]+)"/u.exec(html)?.[1]),
    ['Tokens', 'Latency (ms)', 'Cost USD', 'Cost USD', 'Cost USD', 'Cost USD'])
})

await test('mean latency trims floating-point tails while keeping nonzero sub-nanosecond values distinct from zero', () => {
  const values: [number | null, string | null][] = [
    [0, '0 ms'],
    [0.0000004, '&lt;0.000001 ms'],
    [0.009925000000000002, '0.009925 ms'],
    [12.3456789, '12.346 ms'],
    [30930.788, '30930.788 ms'],
    [257586.66899999997, '257586.669 ms'],
    [5400000, '5400000 ms'],
    [null, null],
  ]
  const scores = values.map(([latency], i) =>
    ({ ...base, id: i ? 'variant-' + String(i) : base.id, cost: null, tokens: null, latency }))

  const html = renderToStaticMarkup(createElement(Scatter, { report: { ...report, scores } }))

  assert.match(html, /0 ms.*&lt;0\.001 µs.*9\.925 µs.*12\.35 ms.*30\.9 s.*4\.3 min.*1\.5 h.*Unknown latency/u)
  assert.doesNotMatch(html, /257586\.66899999997|0\.009925000000000002/u)
  for (const [, expectedMarkup] of values) {
    if (expectedMarkup !== null) {
      assert(html.includes('title="' + expectedMarkup + '"'))
      assert(html.includes('· ' + expectedMarkup + '</title>'))
      assert(html.includes('· ' + expectedMarkup + '"'))
    }
  }
})

await test('equal pass rates retain both changes and show exact savings', () => {
  const element = createElement(Scatter, { report })

  const html = renderToStaticMarkup(element)

  assert.match(html, /USD 0.2 less/u)
  assert.match(html, /50% → 50% passed · 1 regressed · 1 fixed/u)
  assert.match(html, /data-change="regressed".*checkout.*data-change="fixed".*upstream/u)
  assert.match(html, /Pareto frontier · USD/u)
})

await test('missing prices have separate keyboard controls outside the numeric axis', () => {
  const element = createElement(Scatter, { report })

  const html = renderToStaticMarkup(element)
  const positions = Array.from(html.matchAll(/<circle cx="(\d+)"/gu), match => Number(match[1]))

  assert.equal(html.match(/role="button"/gu)?.length, 4)
  assert.equal(html.match(/tabindex="0"/gu)?.length, 4)
  assert.equal(new Set(positions.filter(x => x > 477)).size, 2)
  assert.match(html, /subscription · 50% · Unknown price/u)
  assert.match(html, /Masked defect/u)
  assert.match(html, /Incomplete evidence · 1/u)
})

await test('recorded custom review distinguishes a constant, measured zero and unknown effort', () => {
  const recorded = { ...report, mode: 'recorded', checker: 'b'.repeat(64), scores: [
    { ...base, id: 'code', version: null, profile: null }, { ...base, profile: null, minutes: '0' },
    { ...base, profile: null, id: 'small', minutes: null },
  ] }

  const html = renderToStaticMarkup(createElement(Scatter, { report: recorded }))

  assert.match(html, /Recorded outputs · Model unverified · No live calls/u)
  assert.match(html, /Constant baseline.*Not collected for this baseline/u)
  assert.match(html, /Human minutes · 0.*Human minutes · Unknown/u)
  assert.doesNotMatch(html, /Plain code|Live inference|Configured profile/u)
})

await test('incomplete live reports show the configured profile without asserting model verification', () => {
  const partial: Matrix = { ...report, state: 'cancelled', completed: 1, scores: [
    { ...base, id: 'code', version: null, profile: null }, { ...base, incomplete: 1 },
  ] }

  const html = renderToStaticMarkup(createElement(Scatter, { report: partial }))

  assert.match(html, /Live inference · cancelled · 1 of 8 trials/u)
  assert.match(html, /Partial results.*Plain code.*Configured profile · alpha/u)
  assert.doesNotMatch(html, /Model verified|Constant baseline/u)
})

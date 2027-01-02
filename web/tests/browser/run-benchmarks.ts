import assert from 'node:assert/strict'
import { join } from 'node:path'
import type { Page } from 'playwright'
import { checkKeyboardFocus } from './page.ts'
import { loadBenchmarkCase, openReview, previewBenchmark, startHeldBenchmark } from './review-page.ts'
import {
  budgetExceeded, ConcurrentReview, heldResponse, matrixPreview, receipt, recordedMatrix, reviewEntry, reviewEnvelope,
  ReviewPosts, reviewPost, ReviewReads, unexpected,
} from './review-responses.ts'
import { journey, origin, root } from './run-list.ts'
import { button, history, pagePath, pin, recorded, run, topology, url, version } from './topology-fixture.ts'

export async function checkBenchmarkScatter(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const axis = page.getByLabel('Horizontal axis')
    const plot = page.locator('.benchmark-plot')
    const points = plot.getByRole('button')
    const cards = page.locator('.benchmark-key button')
    const scores = ['code', 'original', 'small', 'medium', 'large'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null,
      profile: index ? { name: variant_id, harness: 'local', model: 'test', skills: [], subscription: true } : null,
      pass_rate: index ? 1 : 0, first_round_pass: index ? 1 : 0, all_round_stability: index ? 1 : 0,
      incomplete: 0, defect_masked: false, pareto: !index, usd_estimate: index ? null : '0', known_usd: '0',
      human_minutes: null, tokens: [0, 45212, 36949, null, null][index],
      latency_ms: [0.01, 257586.66899999997, 489254.116, 223541.921, 546116.743][index],
    }))
    const matrix = { mode: 'live', checker: 'a'.repeat(64), baseline: 'original', state: 'finished',
      completed: 5, trials: 5, scores, rows: [] }
    const entry = { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key: 'sample', matrix }
    const complete = { ...entry, matrix: { ...matrix, scores: scores.map((score, i) => ({ ...score, tokens: i ? 12000 + i : 0 })) } }
    let current: typeof entry = complete
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route => route.fulfill({ json: {
      run_id: run, version_id: pin.graph_version_id, graph: pin.graph, sample: [run], can_review: false, judge_enabled: false,
      elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
      known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: [current], causes: [],
    } }))
    const checkPlot = async (width: number) => {
      await page.setViewportSize({ width, height: 844 })
      await plot.scrollIntoViewIfNeeded()
      await page.evaluate(async () => { await document.fonts.ready })
      const prefix = current === complete ? 'complete-' : 'mixed-'
      await plot.screenshot({ path: join(output, prefix + await axis.inputValue() + '-' + String(width) + '.png') })

      assert.equal(await points.count(), 5)
      assert.deepEqual(await plot.locator('.benchmark-mark').allTextContents(), ['A', 'B', 'C', 'D', 'E'])
      assert(await plot.evaluate(element => {
        const box = element.getBoundingClientRect()
        const circles = Array.from(element.querySelectorAll('circle'), circle => circle.getBoundingClientRect())
        return circles.length === 5 && box.right <= innerWidth && box.left >= 0 && element.scrollWidth <= element.clientWidth
          && Array.from(element.querySelectorAll('circle, text')).every(item => {
            const rect = item.getBoundingClientRect()
            return rect.left >= box.left && rect.right <= box.right && rect.top >= box.top && rect.bottom <= box.bottom && rect.height >= 12
          }) && circles.every((rect, i) => circles.slice(0, i).every(other => Math.hypot(rect.x - other.x, rect.y - other.y) >= rect.width))
      }))
    }
    await page.setViewportSize({ width: 320, height: 844 })
    await page.goto(url)
    await button('More').press('Enter')

    await button('Task waits and process review').press('Enter')
    await plot.waitFor()

    assert.equal(await axis.inputValue(), 'tokens')
    assert.equal(await page.getByText(/Pareto frontier/u).count(), 0)
    assert.equal(await plot.locator('polyline').count(), 0)
    assert.match(await cards.first().innerText(), /USD 0 · 0 tokens · 10 µs/u)
    assert.match(await cards.last().innerText(), /Unknown price · Known USD 0 · 12004 tokens · 9\.1 min/u)
    await checkPlot(320)
    await checkPlot(390)

    current = entry

    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await plot.waitFor()

    assert.equal(await axis.inputValue(), 'latency')
    assert.match(await cards.last().innerText(), /Unknown tokens · 9\.1 min/u)
    await checkPlot(320)
    await checkPlot(390)
    await checkPlot(1280)

    await axis.selectOption('tokens')
    await points.last().press('Space')

    assert.equal(await cards.last().getAttribute('aria-pressed'), 'true')
    assert.match(await page.locator('.benchmark [aria-live]').innerText(), /Mean latency 9\.1 min \(546116\.743 ms\)/u)
    assert.equal(await plot.getByRole('button', { name: /Unknown tokens/iu }).count(), 2)
    await checkPlot(320)
    await checkPlot(390)

    await axis.selectOption('cost')
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await plot.waitFor()

    assert.equal(await axis.inputValue(), 'cost')
    assert.equal(await plot.locator('polyline').count(), 1)
    assert.equal(await cards.getByText('Pareto frontier · USD').count(), 1)
    assert(await plot.evaluate(element => {
      const edge = element.querySelector('rect')?.getBoundingClientRect().left
      return edge !== undefined && Array.from(element.querySelectorAll('circle')).every((circle, i) =>
        i ? circle.getBoundingClientRect().left > edge : circle.getBoundingClientRect().right < edge)
    }))
    await checkPlot(320)
    await checkPlot(390)
    await checkPlot(1280)

    await axis.selectOption('latency')
    await axis.press('Tab')
    await page.keyboard.press('Enter')

    await checkKeyboardFocus(points.first())
    assert.equal(await page.getByText(/Pareto frontier/u).count(), 0)
    assert.equal(await plot.locator('polyline').count(), 0)
    assert.equal(await cards.first().getAttribute('aria-pressed'), 'true')
    assert.match(await page.locator('.benchmark [aria-live]').innerText(), /Mean latency 10 µs \(0\.01 ms\)/u)

    await cards.nth(1).click()

    assert.equal(await cards.nth(1).getAttribute('aria-pressed'), 'true')
    assert.match(await page.locator('.benchmark [aria-live]').innerText(), /Mean latency 4\.3 min \(257586\.669 ms\)/u)
    assert.equal(await cards.nth(1).locator('.benchmark-time').getAttribute('title'), '257586.669 ms')
    assert.match(await points.nth(1).getAttribute('aria-label') ?? '', /257586\.669 ms/u)
    assert(!(await page.locator('.benchmark').innerText()).includes('257586.66899999997'))
    diagnostics.check()
  }, false, true)
}

export async function checkInterruptedComparisons() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const entry = { run_id: run, version_id: pin.graph_version_id, at: recorded }
    const checker = 'a'.repeat(64)
    const comparison = { checker, trials: 3, scores: [], cases: [], reason: 'result_unavailable', state: 'cancelled' }
    const scores = ['original', 'candidate'].map(variant_id => ({ variant_id, version_id: pin.graph_version_id,
      pass_rate: 0, first_round_pass: 0, all_round_stability: 0, incomplete: 1, defect_masked: false,
      pareto: false, usd_estimate: null, known_usd: null, human_minutes: null, tokens: null, latency_ms: null }))
    const matrix = { mode: 'recorded', checker, baseline: 'original', completed: 0, trials: 2, scores,
      rows: scores.map(({ variant_id }) => ({ variant_id, case_id: 'claim', repeat: 1, outcome: 'incomplete',
        change: 'unpaired', defect_masked: false })) }
    const entries = [
      { ...entry, action: 'benchmark', key: 'pair', comparison },
      { ...entry, action: 'matrix_run', key: 'matrix-failure', matrix: { ...matrix, state: 'failed' } },
      { ...entry, action: 'matrix_run', key: 'matrix-stop', matrix: { ...matrix, state: 'cancelled' } },
      { ...entry, action: 'matrix_run', key: 'matrix-timeout', matrix: { ...matrix, state: 'timeout' } },
    ]
    const pending = [
      { ...entry, action: 'benchmark', key: 'pair', comparison: { ...comparison, state: 'running', reason: 'partial' } },
      { ...entry, action: 'matrix_run', key: 'matrix-timeout', matrix: { ...matrix, state: 'running' } },
    ]
    let refreshed = false
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route => route.fulfill({ json: {
      run_id: run, version_id: pin.graph_version_id, graph: pin.graph, sample: [run], can_review: true, outcomes: ['accept'],
      elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
      known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], causes: [],
      entries: refreshed ? entries : pending,
    } }))
    const receipts = page.locator('.process-review .workflow-view').filter({ hasText: checker })
    const checkUnscored = async (count: number) => {
      await page.evaluate(async () => { await document.fonts.ready })
      assert.equal(await receipts.count(), count)
      assert.equal(await receipts.getByText(/Pass rates are unknown/u).count(), count)
      assert.equal(await receipts.locator('table, .benchmark-plot').count(), 0)
      assert.doesNotMatch((await receipts.allInnerTexts()).join(' '), /0%/u)
      assert(await receipts.evaluateAll(elements => elements.every(element => element.scrollWidth <= element.clientWidth
        && element.getBoundingClientRect().left >= 0 && element.getBoundingClientRect().right <= innerWidth)))
    }
    await page.setViewportSize({ width: 320, height: 844 })
    await page.goto(url)
    await button('More').press('Enter')

    await button('Task waits and process review').press('Enter')
    await button('Stop comparison pair').waitFor()

    assert(await button('Stop comparison matrix-timeout').isEnabled())
    assert.equal(await receipts.getByText('Running', { exact: true }).count(), 2)
    await checkUnscored(2)

    refreshed = true

    await button('Refresh review').press('Enter')
    await page.getByText('matrix-failure', { exact: true }).waitFor()

    await checkUnscored(4)
    const pair = page.getByRole('region', { name: 'Paired comparison' })
    assert(await pair.getByText('pair', { exact: true }).isVisible())
    assert.match(await pair.innerText(), /Cancelled[\s\S]*0 of 3 checks[\s\S]*result unavailable/iu)
    for (const [key, state] of [['matrix-failure', 'Failed'], ['matrix-stop', 'Cancelled'], ['matrix-timeout', 'Timed out']] as const) {
      const receipt = receipts.filter({ hasText: key })
      assert(await receipt.getByText(state, { exact: true }).isVisible())
      assert.match(await receipt.innerText(), /0 of 2 trials/u)
    }
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
    diagnostics.check()
  }, false, true)
}

const runningMatrix = recordedMatrix()
const evidenceAt = '2026-12-29T10:00:00.000000Z'
const stoppedAt = '2026-12-29T10:05:00.000000Z'
const evidenceMatrix = {
  ...runningMatrix,
  scores: runningMatrix.scores.map(score => score.variant_id === 'code' ? { ...score, pass_rate: 0.5 } : score),
}
const cancelledMatrix = { ...evidenceMatrix, state: 'cancelled', completed: 1 }
const pairScores = ['code', 'graph', 'candidate'].map(variant => ({
  variant, version: variant === 'code' ? 'plain.v1' : pin.graph_version_id,
  passed: 1, human_minutes: '0', usd_estimate: '0', known_usd: '0',
}))
const runningScored = { checker: 'ci_decision.v1', plan_digest: 'b'.repeat(64), trials: 2,
  scores: pairScores,
  cases: [{ case_id: 'c1', repeat: 1, code: 'pass', graph: 'pass', candidate: 'pass', change: 'still_passing' }],
  state: 'running', reason: 'partial' }
const cancelledScored = { ...runningScored, state: 'cancelled', reason: 'stopped' }
const runningUnscored = { checker: 'ci_decision.v1', trials: 2, scores: [], cases: [], state: 'running', reason: 'partial' }
const cancelledUnscored = { ...runningUnscored, state: 'cancelled', reason: 'stopped' }
const busyReview = { status: 503, json: { error: { code: 'API001', message: 'busy', retryable: true } } }

function evidencePreview(key: string, limits: unknown) {
  return receipt(reviewEntry(key, 'matrix_preview', { matrix: {
    mode: 'recorded', state: 'preview', plan_digest: '1'.repeat(64), baseline: 'baseline', checker: 'ci_decision.v1',
    repeats: 1, soft_usd: null, publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
    trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
    limits, variants: [{ variant_id: 'baseline' }],
    preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
      { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
  } }))
}

async function checkRetriedStop(page: Page) {
  const runKeys: string[] = []
  const stopKeys: string[] = []
  let get503 = false
  const posts = new ReviewPosts()
  await openReview(page, async route => {
    if (route.request().method() === 'GET') return route.fulfill(get503 ? busyReview : { json: reviewEnvelope([]) })
    const { key, operation } = reviewPost(route)
    if (operation.action === 'matrix_preview') return route.fulfill(evidencePreview(key, operation.limits))
    if (operation.action === 'matrix_run') {
      runKeys.push(key)
      if (runKeys.length === 1) return route.fulfill(busyReview)
      await posts.pause('matrix_run')
      return route.fulfill(receipt(reviewEntry(key, 'matrix_run', { matrix: evidenceMatrix })))
    }
    if (operation.action === 'stop') {
      stopKeys.push(key)
      const report = stopKeys.length === 1 ? { comparison: cancelledScored } : { matrix: cancelledMatrix }
      return route.fulfill(receipt(reviewEntry(key, 'stop', {
        at: stoppedAt, benchmark_key: String(operation.benchmark_key), ...report,
      })))
    }
    return route.fulfill(unexpected)
  })
  await loadBenchmarkCase(page)
  await previewBenchmark(page)
  await button(page, 'Check recordings').press('Enter')
  await button(page, 'Retry benchmark with same key').waitFor()

  const retry = posts.hold('matrix_run')

  await button(page, 'Retry benchmark with same key').press('Enter')
  await retry.started

  await button(page, 'Stop benchmark').press('Enter')
  await page.locator('.benchmark-builder').getByText('Stop unconfirmed. Refresh review to check progress.').waitFor()
  assert(await button(page, 'Stop benchmark').isVisible())

  get503 = true
  await button(page, 'Stop benchmark').press('Enter')
  await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()
  await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
  assert.equal(await button(page, 'Stop benchmark').count(), 0)

  const refresh503 = page.waitForResponse(res => res.request().method() === 'GET' && res.url().endsWith('/review') && res.status() === 503)
  retry.release()
  await refresh503
  await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()

  assert.equal(runKeys.length, 2)
  assert.equal(runKeys[0], runKeys[1])
  assert.equal(stopKeys.length, 2)
  assert.equal(stopKeys[0], stopKeys[1])
  assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())
  assert.equal(await page.getByRole('button', { name: /Stop /u }).count(), 0)
  assert.equal(await button(page, 'Retry benchmark with same key').count(), 0)
}

async function checkStopEvidence(page: Page) {
  const filler = Array.from({ length: 13 }, (_, index) => ({
    run_id: run, version_id: pin.graph_version_id, at: evidenceAt, action: 'remark', key: 'rem-' + String(index),
    remark: { task_id: 'task-1', attempt_id: 'att_' + '1'.repeat(26), reason: 'manual', step: 'route' },
  }))
  let entries: Record<string, unknown>[] = [
    ...filler,
    { run_id: run, version_id: pin.graph_version_id, at: evidenceAt, action: 'benchmark', key: 'p-scored', comparison: runningScored },
    { run_id: run, version_id: pin.graph_version_id, at: evidenceAt, action: 'benchmark', key: 'p-unscored', comparison: runningUnscored },
    { run_id: run, version_id: pin.graph_version_id, at: evidenceAt, action: 'matrix_run', key: 'm-oldest', matrix: evidenceMatrix },
  ]
  let expiresAt: string | null = null
  let status: 200 | 403 = 200
  let wrongKindOnce = true

  const reports = new Map<string, Record<string, unknown>>([
    ['m-oldest', { matrix: cancelledMatrix }],
    ['p-unscored', { comparison: cancelledUnscored }],
    ['p-scored', { comparison: cancelledScored }],
  ])
  await openReview(page, route => {
    if (route.request().method() === 'GET') {
      if (status !== 200) return route.fulfill({ status, json: { error: { code: 'API005', message: 'denied', retryable: false } } })
      return route.fulfill({ json: reviewEnvelope(entries, expiresAt) })
    }
    const { key, operation } = reviewPost(route)
    const target = String(operation.benchmark_key)
    const report = reports.get(target)
    if (operation.action !== 'stop' || !report) return route.fulfill(unexpected)
    const stop = { at: stoppedAt, benchmark_key: target }
    if (target === 'm-oldest' && wrongKindOnce) {
      wrongKindOnce = false
      return route.fulfill(receipt(reviewEntry(key, 'stop', { ...stop, comparison: cancelledScored })))
    }
    const entry = reviewEntry(key, 'stop', { ...stop, ...report })
    entries = [entry, ...entries.filter(item => item.key !== target)]
    return route.fulfill(receipt(entry))
  })
  await button(page, 'Stop comparison m-oldest').waitFor()

  await button(page, 'Stop comparison m-oldest').press('Enter')
  await page.getByText('Stop unconfirmed. Refresh review to check progress.').waitFor()
  assert(await button(page, 'Stop comparison m-oldest').isVisible())

  await button(page, 'Stop comparison m-oldest').press('Enter')
  await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · m-oldest' }).count(), 1)
  assert.equal(await button(page, 'Stop comparison m-oldest').count(), 0)

  entries = [
    { run_id: run, version_id: pin.graph_version_id, at: stoppedAt, action: 'stop', key: 'stop-dup',
      benchmark_key: 'm-oldest', matrix: cancelledMatrix },
    ...entries,
    { run_id: run, version_id: pin.graph_version_id, at: evidenceAt, action: 'matrix_run', key: 'm-oldest',
      matrix: cancelledMatrix },
  ]
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · m-oldest' }).count(), 1)
  assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · m-oldest' }).locator('time').getAttribute('datetime'), evidenceAt)

  await button(page, 'Stop comparison p-unscored').press('Enter')
  await page.getByText('Stopped before the first pair was complete.').waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await page.getByRole('region', { name: 'Paired comparison · p-unscored' }).count(), 1)
  assert.equal(await button(page, 'Stop comparison p-unscored').count(), 0)

  await button(page, 'Stop comparison p-scored').press('Enter')
  await page.getByText(/Manual release · cancelled · stopped/u).waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await page.getByText(/Recorded outputs · Model unverified · p-scored/u).count(), 1)
  assert.equal(await button(page, 'Stop comparison p-scored').count(), 0)

  entries = filler
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await page.locator('[data-benchmark-key]').count(), 0)
  assert.equal(await page.getByText(/Recorded outputs · Model unverified · p-scored/u).count(), 0)

  entries = [{ run_id: run, version_id: pin.graph_version_id, at: stoppedAt, action: 'stop',
    key: 'stop-final', benchmark_key: 'm-after', matrix: cancelledMatrix }]
  await button(page, 'Refresh review').press('Enter')
  await page.getByRole('region', { name: 'Quality vs Cost · m-after' }).waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

  expiresAt = '2001-02-01T00:00:00.000000Z'
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Review unavailable. Check your access and retry.').waitFor()
  assert.equal(await page.locator('[data-benchmark-key]').count(), 0)

  expiresAt = null
  await button(page, 'Refresh review').press('Enter')
  await page.getByRole('region', { name: 'Quality vs Cost · m-after' }).waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

  status = 403
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Check Operator and transcript access.').waitFor()
  assert.equal(await page.locator('[data-benchmark-key]').count(), 0)
}

async function checkLateMatrixReplies(page: Page) {
  const finishedMatrix = { ...evidenceMatrix, state: 'finished', completed: 2 }
  const timeoutMatrix = { ...evidenceMatrix, state: 'timeout', completed: 1 }
  const failedMatrix = { ...evidenceMatrix, state: 'failed', completed: 1 }
  let getEntries: Record<string, unknown>[] = []
  let get503 = false
  let pending: { response: ReturnType<typeof heldResponse>; outcome: '503' | '409' | 'running' } | undefined
  let activeKey = ''
  await openReview(page, async route => {
    if (route.request().method() === 'GET') return route.fulfill(get503 ? busyReview : { json: reviewEnvelope(getEntries) })
    const { key, operation } = reviewPost(route)
    if (operation.action === 'matrix_preview') return route.fulfill(evidencePreview(key, operation.limits))
    if (operation.action !== 'matrix_run') return route.fulfill(unexpected)
    activeKey = key
    const reply = pending
    pending = undefined
    if (!reply) return route.fulfill(unexpected)
    await reply.response.wait()
    if (reply.outcome === '503') return route.fulfill(busyReview)
    if (reply.outcome === '409') {
      return route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'conflict', retryable: false } } })
    }
    return route.fulfill(receipt(reviewEntry(key, 'matrix_run', { matrix: evidenceMatrix })))
  })
  await loadBenchmarkCase(page)

  for (const [terminalState, matrixPayload, expectedText, postOutcome] of [
    ['finished', finishedMatrix, /finished · 2 of 2 trials/u, '503'],
    ['timeout', timeoutMatrix, /timeout · 1 of 2 trials/u, 'running'],
    ['failed', failedMatrix, /failed · 1 of 2 trials/u, '409'],
  ] as const) {
    get503 = false
    await previewBenchmark(page)
    const response = heldResponse()
    pending = { response, outcome: postOutcome }

    await button(page, 'Check recordings').press('Enter')
    await response.started

    getEntries = [{ run_id: run, version_id: pin.graph_version_id, at: evidenceAt, action: 'matrix_run', key: activeKey, matrix: evidenceMatrix }]
    await button(page, 'Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(await page.locator('.benchmark-builder').getByText('Checking trials…').isVisible())
    assert(await button(page, 'Stop benchmark').isVisible())

    getEntries = [{ run_id: run, version_id: pin.graph_version_id, at: evidenceAt, action: 'matrix_run', key: activeKey, matrix: matrixPayload }]
    await button(page, 'Refresh review').press('Enter')
    await page.getByText(expectedText).waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.locator('.benchmark-builder').getByText('Checking trials…').count(), 0)
    assert.equal(await button(page, 'Stop benchmark').count(), 0)

    get503 = true
    const refresh503 = page.waitForResponse(res => res.request().method() === 'GET' && res.url().endsWith('/review') && res.status() === 503)
    response.release()
    await refresh503
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    assert(await page.getByText(expectedText).isVisible(), terminalState)
    assert.equal(await page.locator('.benchmark-builder').getByText('Checking trials…').count(), 0)
    assert.equal(await button(page, 'Stop benchmark').count(), 0)
    assert.equal(await button(page, 'Retry benchmark with same key').count(), 0)
    assert.equal(await page.locator('.benchmark-builder [role="status"]').count(), 0)
  }
}

export async function checkBenchmarkEvidenceLifecycle() {
  await journey('disabled', checkRetriedStop, false, true)
  await journey('disabled', checkStopEvidence, false, true)
  await journey('disabled', checkLateMatrixReplies, false, true)
}

const clockA = evidenceAt
const clockB = '2026-12-29T09:30:00.000000Z'
const clockC = '2026-12-29T10:15:00.000000Z'
const makeScores = (variants: string[]) => ['code', ...variants].map((variant_id, index) => ({
  variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
  pass_rate: index ? 1 : 0.5, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
  defect_masked: false, pareto: !index, usd_estimate: index ? null : '0', known_usd: index ? null : '0',
  human_minutes: null, tokens: index ? 120 : null, latency_ms: index ? 250 : 10,
}))
const matrixEntry = (
  key: string, state: 'finished' | 'running' | 'failed', completed = 2,
  at = clockA, variants: string[] = ['baseline'],
) => ({
  run_id: run, version_id: pin.graph_version_id, at, action: 'matrix_run', key,
  matrix: { mode: 'recorded', checker: 'ci_decision.v1', baseline: variants[0] ?? 'baseline',
    state, completed, trials: 2, scores: makeScores(variants), rows: [] },
})

async function checkHistoryFocus(page: Page) {
  const reads = new ReviewReads()
  const featured = matrixEntry('bench-only', 'finished')
  const newer = matrixEntry('newer', 'finished', 2, clockC)
  const axis = benchmarkAxis(page, featured.key)
  const toggle = page.locator('button[data-history-key="bench-only"]')
  const summary = page.locator('.benchmark-history > summary')
  reads.entries = [featured]

  await openReview(page, route => reads.reply(route))

  await axis.waitFor()
  assert.equal(await page.locator('.benchmark-history').count(), 0)

  await page.setViewportSize({ width: 375, height: 812 })
  const pending = reads.holdSnapshot([newer, featured])

  try {
    await button(page, 'Refresh review').press('Enter')
    await pending.started
    await page.getByText('Checking run evidence…').waitFor()
    await page.keyboard.press('Tab')
    await page.keyboard.press('Tab')
    await page.keyboard.press('l')

    await checkKeyboardFocus(axis)
    assert.equal(await axis.inputValue(), 'latency')
  } finally {
    pending.release()
  }

  await toggle.waitFor()
  await page.evaluate(async () => {
    await document.fonts.ready
    await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => { resolve() })))
  })

  await checkKeyboardFocus(toggle)
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  assert.equal(await axis.inputValue(), 'latency')

  await page.keyboard.press('Enter')
  await page.keyboard.press('Shift+Tab')
  await page.keyboard.press('Enter')
  await toggle.waitFor({ state: 'detached' })
  await page.keyboard.press('Enter')
  await toggle.waitFor()

  await checkKeyboardFocus(summary)
  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
}

function benchmarkAxis(page: Page, key: string) {
  return page.getByRole('region', { name: 'Quality vs Cost · ' + key }).getByLabel('Horizontal axis')
}

async function checkSimultaneousHistoryReplies(page: Page) {
  const review = new ConcurrentReview()
  review.reads.entries = [matrixEntry('featured', 'finished', 2, clockB)]
  await openReview(page, route => review.reply(route))
  await loadBenchmarkCase(page)
  await previewBenchmark(page)
  const axis = benchmarkAxis(page, 'featured')
  const toggle = page.locator('button[data-history-key="featured"]')
  const pair = await page.evaluateHandle(() => {
    const fetch = window.fetch.bind(window)
    const replies: (() => void)[] = []
    window.fetch = async (input, init) => {
      const received = await fetch(input, init)
      if (typeof input !== 'string' || !input.endsWith('/review')) return received
      const response = new Response(await received.arrayBuffer(), received)
      return new Promise<Response>(resolve => { replies.push(() => { resolve(response) }) })
    }
    return { replies, release() {
      window.fetch = fetch
      for (const reply of replies) reply()
    } }
  })

  try {
    await button(page, 'Check recordings').press('Enter')
    const receipt = await page.waitForFunction(pair => pair.replies.length === 1, pair)
    await receipt.dispose()
    await button(page, 'Refresh review').press('Enter')
    const refresh = await page.waitForFunction(pair => pair.replies.length === 2, pair)
    await refresh.dispose()
    await axis.press('l')
  } finally {
    await pair.evaluate(pair => { pair.release() })
    await pair.dispose()
  }

  await toggle.waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  await checkKeyboardFocus(toggle)
  assert.equal(await toggle.getAttribute('aria-expanded'), 'true')
  assert.equal(await axis.inputValue(), 'latency')
}

async function checkOlderPlots(page: Page) {
  await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).waitFor()
  await page.getByRole('region', { name: 'Quality vs Cost · bench-running' }).waitFor()
  await page.getByRole('region', { name: 'Quality vs Cost · bench-failed' }).waitFor()
  await button(page, 'Stop comparison bench-running').waitFor()
  assert.equal(await page.locator('section.benchmark').count(), 2)
  assert.equal(await page.locator('.benchmark-history-list').count(), 0)
  const summary = page.locator('.benchmark-history > summary')
  assert.equal(await summary.innerText(), 'Older completed Quality vs Cost results (7)')
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth))

  await summary.focus()
  await page.keyboard.press('Enter')
  const toggles = page.locator('.benchmark-history-list > li > button')
  await toggles.first().waitFor()
  assert.equal(await toggles.count(), 7)
  assert.equal(await page.locator('section.benchmark').count(), 2)
  const row5 = await toggles.nth(2).innerText()
  const row4 = await toggles.nth(3).innerText()
  assert.match(row5, /GMT|UTC/u)
  assert.match(row5, /codex vs claude, pi \+1/u)
  assert.match(row5, /Recorded · finished · 2\/2 trials · 5 variants/u)
  assert.match(row5, /bench-5.*Show plot/su)
  assert.match(row4, /bench-4.*Show plot/su)
  assert.notEqual(row5, row4)
  assert.equal(await toggles.nth(2).locator('time').getAttribute('datetime'), clockB)

  const toggle5 = toggles.filter({ hasText: 'bench-5' })
  const toggle2 = toggles.filter({ hasText: 'bench-2' })
  await toggle5.focus()
  await page.keyboard.press('Enter')
  assert.equal(await toggle5.getAttribute('aria-expanded'), 'true')
  assert(await toggle5.evaluate(element => document.activeElement === element))
  await page.getByRole('region', { name: 'Quality vs Cost · bench-5' }).waitFor()

  await toggle2.focus()
  await page.keyboard.press('Enter')
  assert.equal(await toggle2.getAttribute('aria-expanded'), 'true')
  await page.getByRole('region', { name: 'Quality vs Cost · bench-2' }).waitFor()
  assert.equal(await page.locator('section.benchmark').count(), 4)
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth))

  await benchmarkAxis(page, 'bench-8').selectOption('cost')
  await benchmarkAxis(page, 'bench-2').selectOption('latency')
  await toggle5.focus()
  await page.keyboard.press('Enter')
  assert.equal(await toggle5.getAttribute('aria-expanded'), 'false')
  assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-5' }).count(), 0)
  assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-2' }).count(), 1)

  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await benchmarkAxis(page, 'bench-8').inputValue(), 'cost')
  assert.equal(await benchmarkAxis(page, 'bench-2').inputValue(), 'latency')
  assert.equal(await toggle2.getAttribute('aria-expanded'), 'true')

  await summary.focus()
  await page.keyboard.press('Enter')
  await page.locator('.benchmark-history-list').waitFor({ state: 'detached' })

  return summary
}

async function checkHistoryWidths(page: Page) {
  for (const width of [1792, 1440, 800, 768, 540, 320]) {
    await page.setViewportSize({ width, height: 812 })
    const metrics = await page.evaluate(() => {
      const overflow = document.documentElement.scrollWidth > document.documentElement.clientWidth
      const context = document.querySelector('.process-review > .workflow-context')
      const contextCode = context?.querySelector('code')
      const contextDisplay = contextCode ? getComputedStyle(contextCode).display : ''
      const contextLine = context ? parseFloat(getComputedStyle(context).lineHeight) : 0
      const contextLines = context && contextLine > 0 ? Math.round(context.getBoundingClientRect().height / contextLine) : 0
      const idLines = Array.from(document.querySelectorAll('.benchmark-key button code')).map(code => {
        const line = parseFloat(getComputedStyle(code).lineHeight)
        return line > 0 ? Math.round(code.getBoundingClientRect().height / line) : 0
      })
      return { overflow, contextDisplay, contextLines, idLines }
    })
    assert.equal(metrics.overflow, false)
    assert.equal(metrics.contextDisplay, 'inline')
    if (width >= 768) assert.equal(metrics.contextLines, 1)
    assert(metrics.idLines.length > 0 && metrics.idLines.every(lines => lines === 1))
  }
}

async function checkHistoryAccess(page: Page) {
  let entries = [
    matrixEntry('bench-running', 'running', 0, clockA),
    matrixEntry('bench-8', 'finished', 2, clockA, ['codex-base', 'claude']),
    matrixEntry('bench-failed', 'failed', 1, clockA),
    matrixEntry('bench-7', 'finished', 2, clockA, ['baseline']),
    matrixEntry('bench-6', 'finished', 2, clockA, ['baseline', 'pi']),
    matrixEntry('bench-5', 'finished', 2, clockB, ['codex', 'claude', 'pi', 'gemini']),
    matrixEntry('bench-4', 'finished', 2, clockB, ['codex', 'claude', 'pi', 'gemini']),
    matrixEntry('bench-3', 'finished', 2, clockB),
    matrixEntry('bench-2', 'finished', 2, clockB),
    matrixEntry('bench-1', 'finished', 2, clockB),
  ]
  let status: 200 | 403 | 401 = 200
  let canReview = true
  await page.route(pagePath, route => route.fulfill({ json: history }))
  await page.route(version, route => route.fulfill({ json: topology }))
  await page.route(origin + root + 'runs/' + run + '/review', route => {
    if (status !== 200) {
      return route.fulfill({ status, json: { error: { code: 'API005', message: 'denied', retryable: false } } })
    }
    return route.fulfill({ json: { ...reviewEnvelope(entries), can_review: canReview } })
  })
  await page.setViewportSize({ width: 375, height: 812 })
  await page.goto(url)
  await page.locator('#map-manual').waitFor()
  await button(page, 'More').press('Enter')
  await button(page, 'Task waits and process review').press('Enter')

  const summary = await checkOlderPlots(page)
  const axis8 = benchmarkAxis(page, 'bench-8')
  await axis8.focus()
  entries = [matrixEntry('bench-9', 'finished', 2, clockC, ['new-base']), ...entries]
  await page.evaluate(() => {
    const refresh = Array.from(document.querySelectorAll('button')).find(item => item.textContent === 'Refresh review')
    refresh?.click()
  })
  await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
  const toggle8 = page.locator('button[data-history-key="bench-8"]')
  await toggle8.waitFor()
  assert.equal(await toggle8.getAttribute('aria-expanded'), 'true')
  assert.equal(await benchmarkAxis(page, 'bench-8').inputValue(), 'cost')
  assert(await toggle8.evaluate(element => document.activeElement === element))

  await checkHistoryWidths(page)
  await benchmarkAxis(page, 'bench-9').selectOption('cost')

  canReview = false
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
  assert.equal(await page.locator('.benchmark-builder').count(), 0)
  assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
  assert.equal(await page.locator('.benchmark-history-list').count(), 0)
  assert.equal(await benchmarkAxis(page, 'bench-9').inputValue(), 'tokens')
  await summary.focus()
  await page.keyboard.press('Enter')
  await toggle8.waitFor()
  assert.equal(await toggle8.getAttribute('aria-expanded'), 'false')
  await toggle8.focus()
  await page.keyboard.press('Enter')
  assert.equal(await benchmarkAxis(page, 'bench-8').inputValue(), 'tokens')

  await benchmarkAxis(page, 'bench-9').selectOption('cost')
  await benchmarkAxis(page, 'bench-8').selectOption('latency')
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await toggle8.getAttribute('aria-expanded'), 'true')
  assert.equal(await benchmarkAxis(page, 'bench-9').inputValue(), 'cost')
  assert.equal(await benchmarkAxis(page, 'bench-8').inputValue(), 'latency')

  canReview = true
  await button(page, 'Refresh review').press('Enter')
  await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(await page.locator('.benchmark-builder').count(), 1)
  assert.equal(await toggle8.getAttribute('aria-expanded'), 'true')
  assert.equal(await benchmarkAxis(page, 'bench-8').inputValue(), 'latency')

  status = 403
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Check Operator and transcript access.').waitFor()
  assert.equal(await page.locator('section.benchmark').count(), 0)
  assert.equal(await page.locator('.benchmark-history').count(), 0)

  status = 200
  await button(page, 'Refresh review').press('Enter')
  await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
  assert.equal(await page.locator('.benchmark-history-list').count(), 0)
  assert.equal(await page.locator('section.benchmark').count(), 2)

  status = 401
  await button(page, 'Refresh review').press('Enter')
  await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor({ state: 'detached' })
  assert.equal(await page.locator('.benchmark-history').count(), 0)
}

async function checkRotatedHistory(page: Page) {
  const posts = new ReviewPosts()
  let entries = [matrixEntry('bench-a', 'finished', 2, clockB, ['alpha'])]
  let runMode: 'budget_saved' | 'hold' = 'budget_saved'
  let lastRunKey = ''
  await openReview(page, async route => {
    if (route.request().method() === 'GET') return route.fulfill({ json: reviewEnvelope(entries) })
    const { key, operation } = reviewPost(route)
    if (operation.action === 'matrix_preview') return route.fulfill(matrixPreview(key, operation.limits, 'b', clockA))
    lastRunKey = key
    if (runMode === 'budget_saved') {
      entries = [matrixEntry(key, 'finished', 2, clockA, ['saved-retry']), ...entries]
      return route.fulfill(budgetExceeded)
    }
    await posts.pause('matrix_run')
    const savedMatrix = matrixEntry(key, 'finished', 2, clockC, ['bench-c'])
    entries = [savedMatrix, ...entries]
    await route.fulfill(receipt(savedMatrix))
  })
  await loadBenchmarkCase(page)
  await previewBenchmark(page)
  await button(page, 'Check recordings').press('Enter')
  await button(page, 'Retry benchmark with same key').waitFor()

  for (const phase of ['saved', 'rotated']) {
    if (phase === 'rotated') {
      entries = Array.from({ length: 16 }, (_, index) =>
        matrixEntry('rotated-' + String(index), 'finished', 2, clockA, ['rot-' + String(index)]))
    }

    await button(page, 'Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    assert.equal(await button(page, 'Retry benchmark with same key').count(), 0, phase)
    assert.equal(await page.locator('.benchmark-builder').getByText(/timed out|unconfirmed/u).count(), 0, phase)
  }

  runMode = 'hold'
  const releaseRun = await startHeldBenchmark(page, posts)

  entries = [matrixEntry('bench-b', 'finished', 2, clockA, ['beta']), ...entries]
  await button(page, 'Refresh review').press('Enter')
  await page.getByRole('region', { name: 'Quality vs Cost · bench-b' }).waitFor()
  await page.getByRole('region', { name: 'Quality vs Cost · bench-b' }).getByLabel('Horizontal axis').focus()

  releaseRun()
  await page.getByRole('region', { name: 'Quality vs Cost · ' + lastRunKey }).waitFor()
  const toggleB = page.locator('button[data-history-key="bench-b"]')
  await toggleB.waitFor()
  assert.equal(await toggleB.getAttribute('aria-expanded'), 'true')
  assert(await toggleB.evaluate(element => document.activeElement === element))
}

export async function checkBenchmarkHistory() {
  await journey('disabled', checkHistoryFocus, false, true)
  await journey('disabled', checkSimultaneousHistoryReplies, false, true)
  await journey('disabled', checkHistoryAccess, false, true)
  await journey('disabled', checkRotatedHistory, false, true)
}

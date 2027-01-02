import assert from 'node:assert/strict'
import { join } from 'node:path'
import type { Page, Request } from 'playwright'
import { checkKeyboardFocus } from './page.ts'
import {
  fillCaseDraft, fillComparison, loadBenchmarkCase, openReview, previewBenchmark, startHeldBenchmark,
} from './review-page.ts'
import {
  assessment, budgetExceeded, cancelled, caseDraft, comparisonPreview, ConcurrentReview, matrixPreview,
  receipt, recordedMatrix, reviewEntry, reviewEnvelope, ReviewPosts, reviewPost, ReviewReads, unexpected,
} from './review-responses.ts'
import { journey, origin, root } from './run-list.ts'
import { button, history, pagePath, pin, recorded, run, topology, url, version } from './topology-fixture.ts'

export async function checkJudgeSettings(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const toggle = page.getByRole('switch', { name: 'AI judge' })
    const settings = { enabled: false, include_output: false, include_input: false, criterion: null,
      allow_input: true, allow_output: true, revision: 'c'.repeat(64), criterion_from_graph: false,
      step: 'route', destination: 'Local model' }
    const question = 'Did the response follow the routing rule?'
    const updated = { ...settings, enabled: true, include_input: true, criterion: question, revision: 'd'.repeat(64) }
    const savedAgain = { ...updated, include_output: true, revision: 'e'.repeat(64) }
    let policy: unknown = settings
    let entries: { key: string; [name: string]: unknown }[] = []
    let failNextPost = false
    let failNextGet503 = false
    let postGate: { arrived: () => void; release: Promise<void> } | null = null
    const commands: Record<string, unknown>[] = []
    const keys: string[] = []
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (failNextGet503) {
          failNextGet503 = false
          await route.fulfill({ status: 503, json: { error: { code: 'API011', message: 'unavailable', retryable: true } } })
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: pin.graph, sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries, causes: [],
          can_review: true, outcomes: ['hold', 'process'], judge_settings: policy } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      commands.push(operation)
      keys.push(key)
      if (failNextPost) {
        failNextPost = false
        await route.abort('failed')
        return
      }
      if (postGate) {
        const gate = postGate
        postGate = null
        gate.arrived()
        await gate.release
      }
      if (operation.action === 'draft') {
        await route.fulfill({ status: 422, json: { error: { code: 'API003', message: 'invalid draft', retryable: false } } })
        return
      }
      if (operation.action === 'judge_settings') {
        policy = operation.revision === updated.revision ? savedAgain : updated
        await route.fulfill({ json: { run_id: run, key, judge_settings: policy } })
        return
      }
      const assessment = { task_id: operation.task_id, step: 'route', checker: 'a'.repeat(64), rubric: 'step_review.v1',
        check: 'pass', reason: null, judge: entries.length > 1 ? 'insufficient_evidence' : 'unavailable',
        citation: null, judge_microusd: null, model: null, needs_human_review: true }
      const savedEntry = { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'assess', key, assessment }
      entries = [...entries, savedEntry]
      await route.fulfill({ json: { run_id: run, key, entry: savedEntry } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('No pending task waits.', { exact: true }).waitFor()
    await page.getByText('Evaluate this run or prepare a case').press('Enter')

    await toggle.press('Space')

    assert(await page.getByLabel('Step output', { exact: true }).isChecked())
    assert(!(await page.getByLabel('Step inputs', { exact: true }).isChecked()))
    assert(await button('Assess').isDisabled())
    assert(await button('Save AI judge').isDisabled())

    await page.getByRole('textbox', { name: /Judge question/u }).fill(question)
    await page.getByLabel('Step output', { exact: true }).press('Space')

    assert(await button('Save AI judge').isDisabled())

    await page.getByLabel('Step inputs', { exact: true }).press('Space')
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      await page.setViewportSize({ width: colorScheme === 'light' ? 1280 : 320, height: 900 })
      const form = page.locator('.judge-settings')

      assert(await form.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth))
      await form.screenshot({ path: join(output, 'judge-' + colorScheme + '.png') })
    }
    await button('Save AI judge').press('Enter')
    await page.getByText('AI judge settings saved.').waitFor()

    assert.deepEqual(commands, [{ action: 'judge_settings', revision: settings.revision, enabled: true,
      include_output: false, include_input: true, criterion: question }])
    await checkKeyboardFocus(toggle)
    assert(await button('Assess').isEnabled())

    const assessTask = page.locator('.process-review input[name="task"]').first()
    const draftTask = page.locator('.process-review input[name="task"]').nth(1)
    assert.equal(await assessTask.inputValue(), '')
    assert(!(await assessTask.getAttribute('readonly') !== null))

    await assessTask.fill('routing')
    await page.locator('.process-review select[name="expected"]').selectOption('process')
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    assert.equal(await assessTask.inputValue(), 'routing')
    assert.equal(await page.locator('.process-review select[name="expected"]').inputValue(), 'process')

    failNextPost = true
    await button('Assess').press('Enter')
    await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()

    assert.equal(await assessTask.inputValue(), 'routing')
    assert.equal(await page.locator('.process-review select[name="expected"]').inputValue(), 'process')

    await draftTask.fill('other-task')
    await page.locator('.process-review input[name="case"]').fill('case-1')
    await page.locator('.process-review input[name="revision"]').fill('a'.repeat(40))
    await button('Prepare case draft').press('Enter')
    await page.getByText('Invalid review request. Check the case pins, rule, inputs and limits.').waitFor()

    entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'assess', key: 'other-operator',
      assessment: { task_id: 'routing', step: 'route', checker: 'a'.repeat(64), rubric: 'step_review.v1',
        check: 'pass', reason: null, judge: 'not_selected', citation: null, judge_microusd: null, model: null,
        needs_human_review: false } }]
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    let arrived!: () => void
    const entered = new Promise<void>(resolve => { arrived = resolve })
    let releasePost!: () => void
    const release = new Promise<void>(resolve => { releasePost = resolve })
    postGate = { arrived, release }
    const submitting = button('Assess').press('Enter')
    await entered
    assert(await button('Assess').isDisabled())
    await button('Assess').click({ force: true })
    assert.equal(commands.length, 4)
    releasePost()
    await submitting
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await page.getByText('Review saved. Release remains manual.').waitFor()

    assert.equal(keys[3], keys[1])
    assert.deepEqual(commands[3], { action: 'assess', expected: 'process', task_id: 'routing', judge_revision: updated.revision })
    assert.equal(await assessTask.inputValue(), 'routing')
    assert(await assessTask.getAttribute('readonly') !== null)
    assert.equal(await draftTask.inputValue(), 'other-task')
    assert(await page.getByText(/Using the task reference already recorded on this run/u).isVisible())
    assert(await page.getByText(/No judge verdict was completed/u).isVisible())

    await button('Assess').press('Enter')
    await page.getByText('No judge call was sent. Each selected step source must be present and fit within 2,048 UTF-8 bytes.').waitFor()
    assert.equal(commands.length, 5)
    assert.deepEqual(commands[4], { action: 'assess', expected: 'process', task_id: 'routing', judge_revision: updated.revision })
    assert.notEqual(keys[4], keys[3])
    assert.match(await page.locator('.process-review').innerText(), /Eligible\s+1[\s\S]*Selected\s+1[\s\S]*Scored\s+0[\s\S]*Unknown\s+1/u)

    await page.getByLabel('Step output', { exact: true }).press('Space')
    assert(await button('Save AI judge').isEnabled())
    failNextPost = true
    await button('Save AI judge').press('Enter')
    await page.getByText('AI judge settings outcome unknown. Refresh review to check the current settings before retrying.').waitFor()
    assert.equal(await page.getByText(/saved an entry/u).count(), 0)
    assert(await button('Save AI judge').isEnabled())

    failNextGet503 = true
    await button('Save AI judge').press('Enter')
    await page.getByText('AI judge settings saved, but refreshing the review failed. Choose Refresh review to sync the latest run evidence.').waitFor()
    assert.equal(keys[6], keys[5])
    assert.equal(await button('Save AI judge').count(), 0)
    assert.equal(await button('Discard changes').count(), 0)
    assert(await page.getByLabel('Step output', { exact: true }).isChecked())
    assert(await button('Assess').isEnabled())
    await button('Assess').press('Enter')
    await page.getByText('Review saved. Release remains manual.').waitFor()
    assert.equal(commands.length, 8)
    assert.deepEqual(commands[7], { action: 'assess', expected: 'process', task_id: 'routing', judge_revision: savedAgain.revision })

    policy = { ...settings, criterion_from_graph: true, criterion: question, allow_output: false }
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await toggle.press('Space')

    assert(await page.getByText(question).isVisible())
    assert.equal(await page.getByRole('textbox', { name: /Judge question/u }).count(), 0)
    assert(await page.getByLabel('Step output', { exact: true }).isDisabled())
    assert(!(await page.getByLabel('Step output', { exact: true }).isChecked()))
    assert(await button('Save AI judge').isDisabled())
    policy = { ...settings, allow_input: false, allow_output: false, destination: null }
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    assert(await page.getByText(/Ask an administrator to configure a judge/u).isVisible())
    assert(await toggle.isDisabled())
    assert(await button('Assess').isEnabled())
    assert.deepEqual(diagnostics.events, [
      { kind: 'requestfailed', detail: 'net::ERR_FAILED' },
      { kind: 'console', detail: 'Failed to load resource: net::ERR_FAILED' },
      { kind: 'http', detail: '422' },
      { kind: 'console', detail: 'Failed to load resource: the server responded with a status of 422 (Unprocessable Entity)' },
      { kind: 'requestfailed', detail: 'net::ERR_FAILED' },
      { kind: 'console', detail: 'Failed to load resource: net::ERR_FAILED' },
      { kind: 'http', detail: '503' },
      { kind: 'console', detail: 'Failed to load resource: the server responded with a status of 503 (Service Unavailable)' },
    ])
  }, false, true)
}

const refreshFailure = 'Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.'
const serviceUnavailable = 'Service unavailable. Refresh review and retry.'
const invalidReview = 'Invalid review request. Check the case pins, rule, inputs and limits.'
const reviewConflict = 'Review conflict. Refresh to check for changes before retrying.'

async function waitForBuilder(page: Page) {
  await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
  assert(await button(page, 'Preview benchmark').isEnabled())
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
}

async function checkNoRetry(page: Page) {
  assert.equal(await page.locator('.benchmark-builder').getByText(/Review conflict|Execution unconfirmed/u).count(), 0)
  assert.equal(await button(page, 'Retry benchmark with same key').count(), 0)
}

async function checkBenchmarkRefusals(page: Page, review: ConcurrentReview) {
  for (const [failure, message] of [['invalid', invalidReview], ['conflict', reviewConflict]] as const) {
    await previewBenchmark(page)
    review.nextRun = failure

    await button(page, 'Check recordings').press('Enter')

    await page.locator('.benchmark-builder').getByText(message).waitFor()
    if (failure === 'invalid') assert.equal(await page.locator('.benchmark-builder').getByText(/Execution unconfirmed/u).count(), 0)
    assert.equal(await button(page, 'Retry benchmark with same key').count(), 0)
  }
}

async function checkStopBudgetRetry(page: Page, review: ConcurrentReview) {
  const releaseRun = await startHeldBenchmark(page, review.posts)
  const timeout = page.locator('.benchmark-builder').getByText(
    'Stop timed out or exceeded the response limit. Refresh review to check whether the benchmark stopped before retrying.',
  )
  review.nextStop = 'budget'

  await button(page, 'Stop benchmark').press('Enter')

  await timeout.waitFor()
  assert.equal(await page.locator('.benchmark-builder').getByText(/same request key/u).count(), 0)

  await button(page, 'Stop benchmark').press('Enter')

  await timeout.waitFor({ state: 'hidden' })
  assert.equal(review.stopKeys.length, 2)
  assert.equal(review.stopKeys[1], review.stopKeys[0])
  releaseRun()
  await button(page, 'Stop benchmark').waitFor({ state: 'detached' })
  await waitForBuilder(page)
  await page.getByText('0 of 2 trials completed').waitFor()
  await page.getByText('No trial results to compare. Pass rates are unknown.').waitFor()
  await checkNoRetry(page)
  assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
}

async function checkStopResponseOrder(page: Page, review: ConcurrentReview) {
  const stop = page.getByRole('button', { name: /Stop comparison/u })
  for (const first of ['stop', 'run'] as const) {
    const releaseRun = await startHeldBenchmark(page, review.posts)
    await button(page, 'Refresh review').press('Enter')
    await stop.waitFor()
    const pendingStop = first === 'run' ? review.posts.hold('stop') : undefined

    await stop.press('Enter')

    if (pendingStop) {
      await pendingStop.started
      releaseRun()
      await button(page, 'Stop benchmark').waitFor({ state: 'detached' })
      await page.locator('.benchmark-builder').getByText(reviewConflict).waitFor()
      pendingStop.release()
      await stop.waitFor({ state: 'detached' })
      await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    } else {
      await stop.waitFor({ state: 'detached' })
      releaseRun()
      await button(page, 'Stop benchmark').waitFor({ state: 'detached' })
      await waitForBuilder(page)
    }
    await checkNoRetry(page)
  }

  await previewBenchmark(page)
  review.nextRun = 'conflict'

  await button(page, 'Check recordings').press('Enter')

  await page.locator('.benchmark-builder').getByText(reviewConflict).waitFor()
}

async function checkStopRefreshFailure(page: Page, review: ConcurrentReview) {
  const releaseRun = await startHeldBenchmark(page, review.posts)
  const stop = page.getByRole('button', { name: /Stop comparison/u })
  await button(page, 'Refresh review').press('Enter')
  await stop.waitFor()
  review.reads.queue(503)

  await stop.press('Enter')

  await page.getByText(refreshFailure).waitFor()
  assert.equal(await stop.count(), 0)
  assert.equal(await button(page, 'Stop benchmark').count(), 0)
  releaseRun()
  await waitForBuilder(page)
}

async function checkLateStopConflict(page: Page, review: ConcurrentReview) {
  const releaseRunA = await startHeldBenchmark(page, review.posts)
  review.nextStop = 'conflict'
  const stop = review.posts.hold('stop')

  await button(page, 'Stop benchmark').press('Enter')
  await stop.started

  releaseRunA()
  await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

  const releaseRunB = await startHeldBenchmark(page, review.posts)
  const staleConflict = page.waitForResponse(
    response => response.request().method() === 'POST' && response.status() === 409,
  )
  stop.release()
  await staleConflict

  assert(await page.locator('.benchmark-builder').getByText('Checking trials…').isVisible())
  assert.equal(await page.locator('.benchmark-builder').getByText(/Review conflict/u).count(), 0)
  releaseRunB()
  await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
}

async function checkTruncatedRefusal(page: Page) {
  await previewBenchmark(page)
  await page.evaluate(target => {
    const original = window.fetch.bind(window)
    let intercept = true
    window.fetch = (input, init) => {
      if (intercept && typeof input === 'string' && input.endsWith(target) && init?.method === 'POST') {
        intercept = false
        return Promise.resolve(new Response(new ReadableStream({
          pull(controller) { controller.error(new TypeError('truncated')) },
        }), { status: 422, headers: { 'Content-Type': 'application/json' } }))
      }
      return original(input, init)
    }
  }, '/runs/' + run + '/review')

  await button(page, 'Check recordings').press('Enter')

  await page.locator('.benchmark-builder').getByText(invalidReview).waitFor()
  assert.equal(await page.locator('.benchmark-builder').getByText(/Execution unconfirmed/u).count(), 0)
  assert.equal(await button(page, 'Retry benchmark with same key').count(), 0)
}

async function checkAssessmentKeys(page: Page, review: ConcurrentReview) {
  const { assessKeys } = review
  await page.getByText('Evaluate this run or prepare a case').press('Enter')
  await page.locator('.process-review input[name="task"]').first().fill('ci-1')
  review.nextAssessment = 'invalid'

  await button(page, 'Evaluate').press('Enter')
  await page.locator('.process-review > p[role="status"]').filter({ hasText: invalidReview }).waitFor()
  review.nextAssessment = 'lost'
  await button(page, 'Evaluate').press('Enter')

  await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
  assert.equal(assessKeys.length, 2)
  assert.notEqual(assessKeys[1], assessKeys[0])

  review.reads.queue(500)
  await button(page, 'Refresh review').press('Enter')
  await page.getByText(serviceUnavailable).waitFor()
  review.reads.queue(503)
  await button(page, 'Evaluate').press('Enter')

  await page.getByText(refreshFailure).waitFor()
  assert.equal(assessKeys.length, 3)
  assert.equal(assessKeys[2], assessKeys[1])
  assert.equal(await page.locator('.process-review input[name="task"]').first().inputValue(), 'ci-1')
  assert(await page.locator('.process-review input[name="task"]').first().getAttribute('readonly') !== null)

  await page.evaluate(target => {
    const original = window.fetch.bind(window)
    let intercept = true
    window.fetch = (input, init) => {
      if (intercept && typeof input === 'string' && input.endsWith(target) && init?.method === 'POST') {
        intercept = false
        const payload = JSON.parse(typeof init.body === 'string' ? init.body : '{}') as { key: string }
        ;(window as Window & { __malformedKey?: string }).__malformedKey = payload.key
        return Promise.resolve(new Response('{"run_id":', {
          status: 200, headers: { 'Content-Type': 'application/json' },
        }))
      }
      return original(input, init)
    }
  }, '/runs/' + run + '/review')

  await button(page, 'Evaluate').press('Enter')

  await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
  const malformedKey = await page.evaluate(() => (window as Window & { __malformedKey?: string }).__malformedKey)
  assert.ok(malformedKey)
  await button(page, 'Evaluate').press('Enter')
  await page.getByText('Review saved. Release remains manual.').waitFor()
  assert.equal(assessKeys[3], malformedKey)
}

async function checkBackgroundAssessment(page: Page, review: ConcurrentReview) {
  const releaseRun = await startHeldBenchmark(page, review.posts)
  const consent = page.getByLabel('Send sanitized evidence to the configured judge')
  await consent.check()
  review.nextAssessment = 'lost_saved'

  await button(page, 'Evaluate').press('Enter')

  await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
  assert(await consent.isChecked())

  releaseRun()
  await page.getByText('Saved review entry confirmed. Release remains manual.').waitFor()
  assert.equal(await page.getByText(/Action outcome unknown/u).count(), 0)
  assert(!(await consent.isChecked()))
}

async function checkOverlappingEdits(page: Page, review: ConcurrentReview) {
  const draft = page.getByLabel('Review and sanitize before saving to Git')
  for (const [action, refresh] of [['draft', 503], ['preview', 503], ['draft', 403]] as const) {
    const releaseRun = await startHeldBenchmark(page, review.posts)
    const edit = review.posts.hold(action)
    if (action === 'preview') await fillComparison(page)
    else if (refresh === 503) await fillCaseDraft(page)

    await button(page, action === 'draft' ? 'Prepare case draft' : 'Preview comparison').press('Enter')
    await edit.started
    review.reads.queue(200, refresh)
    releaseRun()
    await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
    edit.release()

    if (refresh === 403) {
      await page.getByText('Check Operator and transcript access.').waitFor()
      assert.equal(await draft.count(), 0)
      assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
    } else {
      await page.getByText(serviceUnavailable).waitFor()
      if (action === 'draft') {
        await draft.waitFor()
        assert.match(await draft.inputValue(), /"case_id": "case-draft"/u)
      } else {
        await button(page, 'Compare recordings').waitFor()
      }
    }
  }
}

async function checkConcurrentReview(page: Page) {
  const review = new ConcurrentReview()
  await openReview(page, route => review.reply(route))
  await loadBenchmarkCase(page)

  await checkBenchmarkRefusals(page, review)
  await checkStopBudgetRetry(page, review)
  await checkStopResponseOrder(page, review)
  await checkStopRefreshFailure(page, review)
  await checkLateStopConflict(page, review)
  await checkTruncatedRefusal(page)
  await checkAssessmentKeys(page, review)
  await checkBackgroundAssessment(page, review)
  await checkOverlappingEdits(page, review)
}

async function checkStalledDenialAfterSessionChange(page: Page) {
  await openReview(page, route => route.fulfill({ json: { ...reviewEnvelope([]), judge_enabled: true } }))
  await page.getByText('Evaluate this run or prepare a case').waitFor()

  await page.evaluate(target => {
    const original = window.fetch.bind(window)
    window.fetch = (input, init) => {
      if (typeof input === 'string' && input.endsWith(target)) {
        return new Promise<Response>(resolve => {
          const state = window as Window & { __releaseStalled403?: () => void }
          state.__releaseStalled403 = () => {
            resolve(new Response(new ReadableStream({ start() { return undefined } }), {
              status: 403, headers: { 'Content-Type': 'application/json' },
            }))
          }
        })
      }
      return original(input, init)
    }
  }, '/runs/' + run + '/review')

  await button(page, 'Refresh review').press('Enter')
  await page.waitForFunction(() => '__releaseStalled403' in window)
  await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: '9'.repeat(64), secure: true, sameSite: 'Strict' }])
  await page.evaluate(() => {
    const state = window as Window & { __releaseStalled403?: () => void }
    state.__releaseStalled403?.()
  })

  await page.getByText('Evaluate this run or prepare a case').waitFor({ state: 'detached' })
  assert.equal(await page.getByText('Check Operator and transcript access.').count(), 0)
}

const runningMatrix = recordedMatrix()
const progressedCancel = { ...runningMatrix, state: 'cancelled', completed: 1 }
const stopAt = '2026-12-29T10:01:00.000000Z'

async function holdReviewRefresh(page: Page, reads: ReviewReads, entries = reads.entries) {
  const snapshot = reads.holdSnapshot(entries)
  await button(page, 'Refresh review').press('Enter')
  await snapshot.started
  return snapshot.release
}

function recurringCause(id: string, status: 'hypothesis' | 'confirmed' | 'rejected') {
  return { cause_id: id, runs: [run], attempts: 1, tasks: 1, step: 'triage',
    status, reason: 'wrong_action', proposed_change: null, allowed_changes: [], follow_up: null }
}

async function checkChangedDecision(page: Page) {
  const reads = new ReviewReads()
  const posts = new ReviewPosts()
  const cause = recurringCause('a'.repeat(64), 'hypothesis')
  const decisionKeys: string[] = []
  const decisionActions: string[] = []
  let failNextConfirm = false
  await openReview(page, async route => {
    if (route.request().method() === 'GET') return reads.reply(route, { causes: [cause] })
    const { key, operation } = reviewPost(route)
    if (operation.action === 'matrix_preview') return route.fulfill(matrixPreview(key, operation.limits, 'b'))
    if (operation.action === 'matrix_run') {
      reads.entries = [reviewEntry(key, 'matrix_run', { matrix: runningMatrix })]
      await posts.pause('matrix_run')
      return route.fulfill(cancelled)
    }
    if (operation.action === 'stop') {
      const target = String(operation.benchmark_key)
      reads.entries = [reviewEntry(target, 'matrix_run', { matrix: progressedCancel })]
      return route.fulfill(receipt(reviewEntry(key, 'stop', { at: stopAt, benchmark_key: target, matrix: progressedCancel })))
    }
    decisionKeys.push(key)
    decisionActions.push(String(operation.action))
    cause.status = operation.action === 'confirm' ? 'confirmed' : 'rejected'
    if (operation.action === 'confirm' && failNextConfirm) {
      failNextConfirm = false
      return route.abort('failed')
    }
    const minute = String(2 + decisionKeys.length).padStart(2, '0')
    const at = '2026-12-29T10:' + minute + ':00.000000Z'
    return route.fulfill(receipt(reviewEntry(key, operation.action, { at, cause_id: cause.cause_id })))
  })
  await loadBenchmarkCase(page)
  const releaseRun = await startHeldBenchmark(page, posts)
  const releaseOldGet = await holdReviewRefresh(page, reads)
  reads.queue(503)

  await button(page, 'Stop benchmark').press('Enter')
  await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()

  assert.equal(await button(page, 'Stop benchmark').count(), 0)
  assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

  releaseOldGet()
  await page.getByText(serviceUnavailable).waitFor()
  assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
  assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())

  releaseRun()
  await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()

  const decisionSelect = page.locator('.process-review select[name="action"]')
  const decisionReason = page.locator('.process-review input[name="reason"]')
  await decisionSelect.selectOption('confirm')
  await decisionReason.fill('r1')
  failNextConfirm = true

  await button(page, 'Record decision').press('Enter')
  await page.getByText(/Action outcome unknown/u).waitFor()

  for (const [action, reason, label] of [
    ['reject', 'r2', 'Rejected hypothesis'],
    ['confirm', 'r1', 'Confirmed cause'],
  ] as const) {
    await decisionSelect.selectOption(action)
    await decisionReason.fill(reason)
    reads.queue(503)

    await button(page, 'Record decision').press('Enter')

    await page.getByText(refreshFailure).waitFor()
    await page.locator('.process-review').getByText(label, { exact: true }).waitFor()
  }
  assert.deepEqual(decisionActions, ['confirm', 'reject', 'confirm'])
  assert.notEqual(decisionKeys[2], decisionKeys[0])
}

async function checkFailedBackgroundReads(
  page: Page, reads: ReviewReads, releaseRun: () => void, waitForProgress: boolean,
) {
  const { stopRead, runRead } = reads.failBackgroundReads()

  await button(page, 'Stop benchmark').press('Enter')
  await stopRead
  if (waitForProgress) await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()

  await page.getByText(serviceUnavailable).waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert(await button(page, 'Refresh review').isEnabled())

  releaseRun()
  await runRead

  await waitForBuilder(page)
  assert(await button(page, 'Refresh review').isEnabled())
  assert.equal(reads.remaining, 0)
}

async function checkReplayedRejection(page: Page) {
  const reads = new ReviewReads()
  const posts = new ReviewPosts()
  const cause = recurringCause('b'.repeat(64), 'confirmed')
  reads.entries = [reviewEntry('init-confirm', 'confirm', { cause_id: cause.cause_id })]
  let stopTimestamp = stopAt
  let failNextReject = false
  let savedRejectKey: string | null = null
  const rejectKeys: string[] = []
  await openReview(page, async route => {
    if (route.request().method() === 'GET') return reads.reply(route, { causes: [cause] })
    const { key, operation } = reviewPost(route)
    if (operation.action === 'matrix_preview') return route.fulfill(matrixPreview(key, operation.limits, 'c'))
    if (operation.action === 'matrix_run') {
      reads.entries.unshift(reviewEntry(key, 'matrix_run', { matrix: runningMatrix }))
      await posts.pause('matrix_run')
      return route.fulfill(cancelled)
    }
    if (operation.action === 'stop') {
      const target = String(operation.benchmark_key)
      reads.entries = reads.entries.map(entry => entry.key === target ? { ...entry, matrix: progressedCancel } : entry)
      return route.fulfill(receipt(reviewEntry(key, 'stop', {
        at: stopTimestamp, benchmark_key: target, matrix: progressedCancel,
      })))
    }
    rejectKeys.push(key)
    if (operation.action === 'reject' && failNextReject) {
      failNextReject = false
      savedRejectKey = key
      cause.status = 'rejected'
      return route.abort('failed')
    }
    const at = savedRejectKey === key ? '2026-12-29T10:02:00.000000Z' : '2026-12-29T10:06:00.000000Z'
    return route.fulfill(receipt(reviewEntry(key, operation.action, { at, cause_id: cause.cause_id })))
  })
  await loadBenchmarkCase(page)
  await previewBenchmark(page)
  const releaseEmptyGet = await holdReviewRefresh(page, reads)
  const pending = posts.hold('matrix_run')

  await button(page, 'Check recordings').press('Enter')
  await pending.started
  reads.queue(503)
  await button(page, 'Stop benchmark').press('Enter')
  await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()

  releaseEmptyGet()

  await page.getByText(serviceUnavailable).waitFor()
  assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())
  assert.equal(await button(page, 'Stop benchmark').count(), 0)
  assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

  pending.release()
  await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
  assert(await button(page, 'Preview benchmark').isEnabled())
  await checkNoRetry(page)

  const decisionSelect = page.locator('.process-review select[name="action"]')
  const decisionReason = page.locator('.process-review input[name="reason"]')
  await decisionSelect.selectOption('reject')
  await decisionReason.fill('r-recovered')
  failNextReject = true

  await button(page, 'Record decision').press('Enter')
  await page.getByText(/Action outcome unknown/u).waitFor()

  const releaseRun = await startHeldBenchmark(page, posts)
  stopTimestamp = '2026-12-29T10:05:00.000000Z'
  await checkFailedBackgroundReads(page, reads, releaseRun, false)
  assert(await page.locator('.process-review').getByText('Confirmed cause', { exact: true }).isVisible())

  reads.queue(503)
  await button(page, 'Record decision').press('Enter')

  await page.getByText(refreshFailure).waitFor()
  await page.locator('.process-review').getByText('Rejected hypothesis', { exact: true }).waitFor()
  assert.equal(rejectKeys.length, 2)
  assert.equal(rejectKeys[1], rejectKeys[0])
}

async function checkPreviewAndEvidenceExpiry(page: Page) {
  const reads = new ReviewReads()
  const posts = new ReviewPosts()
  let expiresAt = '2026-12-29T10:11:00.000000Z'
  let digest = '1'
  await page.clock.install({ time: new Date('2026-12-29T10:10:00.000Z') })
  await openReview(page, async route => {
    if (route.request().method() === 'GET') return reads.reply(route)
    const { key, operation } = reviewPost(route)
    switch (operation.action) {
      case 'preview':
        return route.fulfill(receipt(reviewEntry(key, 'preview', {
          expires_at: expiresAt, comparison: comparisonPreview(digest),
        })))
      case 'matrix_preview':
        return route.fulfill(matrixPreview(key, operation.limits, 'c'))
      case 'matrix_run':
        await posts.pause('matrix_run')
        return route.fulfill(cancelled)
      case 'stop':
        return route.fulfill(receipt(reviewEntry(key, 'stop', {
          at: '2026-12-29T10:11:45.000000Z', benchmark_key: String(operation.benchmark_key),
          expires_at: '2026-12-29T10:13:00.000000Z', matrix: progressedCancel,
        })))
      default:
        return route.fulfill(unexpected)
    }
  })
  await fillComparison(page)

  await button(page, 'Preview comparison').press('Enter')
  await button(page, 'Compare recordings').waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

  assert(await button(page, 'Refresh review').isEnabled())
  assert(await button(page, 'Compare recordings').isVisible())

  await page.clock.runFor(60_000)
  await button(page, 'Compare recordings').waitFor({ state: 'detached' })
  await page.getByText('Comparison preview expired. Refresh review and preview again.').waitFor()

  for (const [id, expiry] of [
    ['2', '2026-12-29T10:11:30.000000Z'],
    ['3', '2026-12-29T10:15:00.000000Z'],
  ] as const) {
    expiresAt = expiry
    digest = id
    await button(page, 'Preview comparison').press('Enter')
    await button(page, 'Compare recordings').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  }

  await page.clock.runFor(45_000)
  assert(await button(page, 'Compare recordings').isVisible())

  await loadBenchmarkCase(page)
  const releaseRun = await startHeldBenchmark(page, posts)
  await checkFailedBackgroundReads(page, reads, releaseRun, true)
  assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())

  await page.clock.runFor(75_000)

  await page.getByText('Evidence expired. Refresh to check what remains available.').waitFor()
  assert.equal(await page.getByText(/cancelled · 1 of 2 trials/u).count(), 0)
  assert.equal(await button(page, 'Compare recordings').count(), 0)
}

async function checkPreviewLock(page: Page, posts: ReviewPosts) {
  await fillComparison(page)
  const usdInput = page.locator('.process-review input[name="soft_usd"]')
  await usdInput.fill('2.50')
  const preview = posts.hold('preview')

  await button(page, 'Preview comparison').press('Enter')
  await preview.started

  assert(await usdInput.isDisabled())
  preview.release()
  await button(page, 'Compare recordings').waitFor()
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert(await usdInput.isEnabled())
}

async function checkFinishedAfterStaleReads(page: Page, reads: ReviewReads, releaseRun: () => void) {
  const finished = page.getByText(/finished · 2 of 2 trials/u)
  for (const snapshot of ['running', 'empty']) {
    if (snapshot === 'empty') await previewBenchmark(page)
    const releaseGet = await holdReviewRefresh(page, reads, snapshot === 'running' ? reads.entries : [])
    reads.queue(503)

    if (snapshot === 'running') {
      releaseRun()
      await finished.waitFor()
    } else {
      await button(page, 'Check recordings').press('Enter')
    }
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    releaseGet()

    await page.getByText(serviceUnavailable).waitFor()
    assert(await finished.isVisible())
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
  }
}

function observeStop(page: Page) {
  return new Promise<'aborted' | 'finished'>(resolve => {
    const done = (req: Request, kind: 'aborted' | 'finished') => {
      if (req.method() !== 'POST') return
      const body = req.postDataJSON() as { operation?: { action?: string } } | null
      if (body?.operation?.action !== 'stop') return
      page.off('requestfailed', onFailed)
      page.off('requestfinished', onFinished)
      resolve(kind)
    }
    const onFailed = (req: Request) => { done(req, 'aborted') }
    const onFinished = (req: Request) => { done(req, 'finished') }
    page.on('requestfailed', onFailed)
    page.on('requestfinished', onFinished)
  })
}

async function checkStopReceiptsAndRevocation(page: Page) {
  const reads = new ReviewReads()
  const posts = new ReviewPosts()
  const finished = { ...runningMatrix, state: 'finished', completed: 2 }
  let revoked = false
  let stopFault: 'wrong_target' | 'wrong_key' | 'missing_report' | undefined
  await openReview(page, async route => {
    if (route.request().method() === 'GET') {
      if (revoked) return route.fulfill({ status: 403, json: { error: { code: 'API001', message: 'revoked', retryable: false } } })
      return reads.reply(route)
    }
    const { key, operation } = reviewPost(route)
    if (operation.action === 'preview') {
      await posts.pause('preview')
      return route.fulfill(receipt(reviewEntry(key, 'preview', { comparison: comparisonPreview('4') })))
    }
    if (operation.action === 'matrix_preview') return route.fulfill(matrixPreview(key, operation.limits, 'c'))
    if (operation.action === 'matrix_run') {
      reads.entries = [reviewEntry(key, 'matrix_run', { matrix: runningMatrix })]
      await posts.pause('matrix_run')
      const entry = reviewEntry(key, 'matrix_run', { matrix: finished })
      reads.entries = [entry]
      return route.fulfill(receipt(entry))
    }
    if (operation.action === 'stop') {
      const fault = stopFault
      stopFault = undefined
      const target = fault === 'wrong_target' ? 'other-benchmark' : String(operation.benchmark_key)
      const entryKey = fault === 'wrong_key' ? 'other-request-key' : key
      await posts.pause('stop')
      const entry = reviewEntry(entryKey, 'stop', {
        at: stopAt, benchmark_key: target, ...fault === 'missing_report' ? {} : { matrix: progressedCancel },
      })
      return route.fulfill(receipt(entry, key))
    }
    return route.fulfill(unexpected)
  })
  await checkPreviewLock(page, posts)
  await loadBenchmarkCase(page)
  const releaseRun = await startHeldBenchmark(page, posts)
  await button(page, 'Refresh review').press('Enter')
  await page.getByRole('button', { name: /Stop comparison/u }).waitFor()

  for (const fault of ['wrong_target', 'wrong_key', 'missing_report'] as const) {
    stopFault = fault

    await button(page, 'Stop benchmark').press('Enter')

    await page.locator('.benchmark-builder').getByText('Stop unconfirmed. Refresh review to check progress.').waitFor()
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 1)
  }

  await checkFinishedAfterStaleReads(page, reads, releaseRun)
  const releaseNextRun = await startHeldBenchmark(page, posts)
  const stop = posts.hold('stop')
  const stopSettled = observeStop(page)

  await button(page, 'Stop benchmark').press('Enter')
  await stop.started
  releaseNextRun()
  await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
  await previewBenchmark(page)
  revoked = true
  await button(page, 'Refresh review').press('Enter')

  await page.getByText('Check Operator and transcript access.').waitFor()
  assert.equal(await page.locator('section.benchmark').count(), 0)

  stop.release()
  assert.equal(await stopSettled, 'aborted')
  assert.equal(await page.locator('section.benchmark').count(), 0)
  assert(await page.getByText('Check Operator and transcript access.').isVisible())
}

export async function checkReviewPhases() {
  await journey('disabled', checkConcurrentReview, false, true)
  await journey('disabled', checkStalledDenialAfterSessionChange, false, true)
  await journey('disabled', checkChangedDecision, false, true)
  await journey('disabled', checkReplayedRejection, false, true)
  await journey('disabled', checkPreviewAndEvidenceExpiry, false, true)
  await journey('disabled', checkStopReceiptsAndRevocation, false, true)
}

async function checkReviewBudgets(page: Page) {
  const reads = new ReviewReads()
  const posts = new ReviewPosts()
  let nextPostMode: 'ok' | 'budget' | 'lost_saved' = 'ok'
  let previewMode: 'ok' | 'budget' | 'denied' | 'cookie_abort' = 'ok'
  let matrixRunMode: 'ok' | 'budget' = 'ok'
  const matrixKeys: string[] = []
  const keys: string[] = []
  const commands: Record<string, unknown>[] = []
  const finishedMatrix = { ...recordedMatrix(20), state: 'finished', completed: 2 }
  await openReview(page, async route => {
    if (route.request().method() === 'GET') return reads.reply(route, { judge_enabled: true })
    const { key, operation } = reviewPost(route)
    keys.push(key)
    commands.push(operation)
    const mode = nextPostMode
    nextPostMode = 'ok'
    if (mode === 'budget') return route.fulfill(budgetExceeded)
    if (operation.action === 'matrix_preview') {
      const previewState = previewMode
      previewMode = 'ok'
      if (previewState === 'budget') return route.fulfill(budgetExceeded)
      if (previewState === 'denied') {
        await route.fulfill({ status: 403, json: { error: { code: 'API005', message: 'denied', retryable: false } } })
        return
      }
      if (previewState === 'cookie_abort') {
        await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: 'f'.repeat(64), secure: true, sameSite: 'Strict' }])
        await route.abort('failed')
        return
      }
      return route.fulfill(matrixPreview(key, operation.limits, 'b', recorded))
    }
    if (operation.action === 'draft') {
      await posts.pause('draft')
      return route.fulfill(caseDraft(key, operation))
    }
    if (operation.action === 'matrix_run') {
      matrixKeys.push(key)
      await posts.pause('matrix_run')
      const runState = matrixRunMode
      matrixRunMode = 'ok'
      if (runState === 'budget') return route.fulfill(budgetExceeded)
      const entry = reviewEntry(key, 'matrix_run', { at: recorded, matrix: finishedMatrix })
      reads.entries.push(entry)
      return route.fulfill(receipt(entry))
    }
    const entry = assessment(key, operation, recorded)
    reads.entries.push(entry)
    if (mode === 'lost_saved') return route.abort('failed')
    return route.fulfill(receipt(entry))
  })
  await page.getByText('Evaluate this run or prepare a case').press('Enter')

  const assessTask = page.locator('.process-review input[name="task"]').first()
  const consent = page.getByLabel('Send sanitized evidence to the configured judge')
  await assessTask.fill('ci-1')
  await consent.check()
  assert(await consent.isChecked())

  await button(page, 'Evaluate').press('Enter')
  await page.getByText('Review saved. Release remains manual.').waitFor()
  assert(!(await consent.isChecked()))
  assert.equal(commands[0]?.judge, true)

  await button(page, 'Evaluate').press('Enter')
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert.equal(commands[1]?.judge, false)

  await consent.check()
  nextPostMode = 'budget'
  await button(page, 'Evaluate').press('Enter')
  await page.getByText('Review timed out or exceeded the response limit. Refresh review to check for a saved entry before retrying with the same request key.').waitFor()
  assert(await consent.isChecked())

  reads.queue(409)
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Review timed out or exceeded the response limit. Retry in a moment.').waitFor()
  assert(await consent.isChecked())

  nextPostMode = 'lost_saved'
  await button(page, 'Evaluate').press('Enter')
  await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
  assert.equal(keys[3], keys[2])
  assert(await consent.isChecked())

  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  assert(!(await consent.isChecked()))

  await loadBenchmarkCase(page)
  previewMode = 'budget'
  await button(page, 'Preview benchmark').press('Enter')
  await page.locator('.benchmark-builder').getByText('Review timed out or exceeded the response limit. Retry in a moment.').waitFor()

  await previewBenchmark(page)
  matrixRunMode = 'budget'
  await button(page, 'Check recordings').press('Enter')
  await page.locator('.benchmark-builder').getByText('Review timed out or exceeded the response limit. Refresh review to check for a saved entry before retrying with the same request key.').waitFor()
  await button(page, 'Retry benchmark with same key').waitFor()

  reads.queue(409)
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Review timed out or exceeded the response limit. Retry in a moment.').waitFor()
  assert(await button(page, 'Retry benchmark with same key').isVisible())

  const retry = posts.hold('matrix_run')
  await button(page, 'Retry benchmark with same key').press('Enter')
  await retry.started

  assert.equal(matrixKeys.length, 2)
  assert.equal(matrixKeys[1], matrixKeys[0])

  const draft = posts.hold('draft')
  await fillCaseDraft(page)
  await button(page, 'Prepare case draft').press('Enter')
  await draft.started

  retry.release()
  await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
  draft.release()

  await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
  await page.getByLabel('Review and sanitize before saving to Git').waitFor()
  assert.match(await page.getByLabel('Review and sanitize before saving to Git').inputValue(), /"case_id": "case-draft"/u)
  assert.equal(await button(page, 'Retry benchmark with same key').count(), 0)
  assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

  const releaseGet = await holdReviewRefresh(page, reads)
  previewMode = 'denied'
  await button(page, 'Preview benchmark').press('Enter')
  await page.getByText('Check Operator and transcript access.').waitFor()
  assert(await button(page, 'Refresh review').isEnabled())
  assert(await button(page, 'Close process review').isEnabled())
  assert.equal(await page.getByText('Checking run evidence…').count(), 0)
  assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
  releaseGet()

  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Build a Quality vs Cost benchmark').waitFor()
  await loadBenchmarkCase(page)
  previewMode = 'cookie_abort'
  await button(page, 'Preview benchmark').press('Enter')
  await page.getByText('Evaluate this run or prepare a case').waitFor({ state: 'detached' })
  assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
}

async function checkAbortedReviewAfterSessionChange(page: Page) {
  let abortGet = false
  await openReview(page, async route => {
    if (abortGet) {
      await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: 'e'.repeat(64), secure: true, sameSite: 'Strict' }])
      await route.abort('failed')
      return
    }
    await route.fulfill({ json: { ...reviewEnvelope([]), judge_enabled: true } })
  })
  await page.getByText('Evaluate this run or prepare a case').waitFor()

  abortGet = true
  await button(page, 'Refresh review').press('Enter')
  await page.getByText('Evaluate this run or prepare a case').waitFor({ state: 'detached' })
  assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
}

export async function checkReviewRecovery() {
  await journey('disabled', checkReviewBudgets, false, true)
  await journey('disabled', checkAbortedReviewAfterSessionChange, false, true)
}

import assert from 'node:assert/strict'
import { once } from 'node:events'
import type { Locator, Page } from 'playwright'
import { checkKeyboardFocus, type Diagnostics } from './page.ts'
import { csrf, journey, origin, root, session, withPatchListing } from './run-list.ts'
import { events, saved } from './run-result.ts'

const run = saved.run_id
const runUrl = origin + '/console/runs/default/' + run
const path = origin + root + 'runs/' + run
const eventReads = path + '/events?**'
const active = events(run, false)
const running = active.items.slice(1)
const completed = events(run, true)

async function pauseClock(page: Page) {
  await page.clock.install({ time: 1000 })
  await page.clock.pauseAt(5000)
}

async function openLiveRun(page: Page) {
  await pauseClock(page)
  await page.goto(runUrl)
  await page.clock.runFor(10)
}

async function followAttempt(page: Page) {
  await page.locator('.run-summary').getByRole('button', { name: /Inspect step/u }).press('Enter')
  await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
  await page.getByRole('button', { name: 'Follow this attempt', exact: true }).press('Enter')
}

const fontsReady = async () => { await document.fonts.ready }

async function checkSessionRequestIds(page: Page, diagnostics: Diagnostics) {
  const header = '01JCE8H63M86YBS2P0NN4R3JDH'
  const body = '01JCE8H63M86YBS2P0NN4R3JDK'
  const endpoint = origin + '/api/v1/auth/current-session?**'
  for (const [requestId, errorId, valid] of [
    [header, body, true],
    ['8' + header.slice(1), body.slice(0, -1) + 'I', false],
  ] as const) {
    await page.route(endpoint, route => route.fulfill({ status: 422, headers: { 'X-Request-ID': requestId },
      json: { error: { code: 'API003', request_id: errorId, message: 'private', location: null,
        details: {}, retryable: false } } }))

    await page.goto(session)
    await page.getByText('API003', { exact: true }).waitFor()
    await page.evaluate(fontsReady)

    const text = await page.locator('main').innerText()
    assert.equal(text.includes(requestId), valid)
    assert.equal(text.includes(errorId), valid)
    assert(!text.includes('private'))
    await page.unroute(endpoint)
  }
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'http', 'console'])
}

async function checkUnreadableHistory(page: Page, account: Locator, signIn: Locator) {
  const reload = page.getByRole('button', { name: 'Reload latest' })
  await pauseClock(page)
  for (const mode of ['html', 'interrupted', 'deadline', 'superseded']) {
    await page.goto(runUrl)
    await page.clock.runFor(10)
    await account.waitFor()
    await reload.waitFor()
    await page.evaluate(fontsReady)
    await page.evaluate(mode => {
      const fetch = window.fetch.bind(window)
      window.fetch = (input, init) => {
        const request = new Request(input, init)
        if (!request.url.includes('/events?')) return fetch(input, init)
        const contentType = mode === 'html' ? 'text/html' : 'application/json'
        const body = new ReadableStream<Uint8Array>({
          start(controller) {
            if (mode === 'html') controller.close()
            else if (mode === 'interrupted') controller.error(new TypeError('Interrupted'))
            else {
              document.body.dataset.read = 'held'
              request.signal.addEventListener('abort', () => {
                document.body.dataset.read = 'aborted'
                controller.error(new TypeError('Aborted'))
              }, { once: true })
            }
          },
        })
        return Promise.resolve(new Response(body, { status: 401, headers: { 'Content-Type': contentType } }))
      }
    }, mode)

    await reload.press('Enter')
    if (mode === 'deadline' || mode === 'superseded') {
      await page.locator('body[data-read="held"]').waitFor()
      if (mode === 'deadline') await page.clock.runFor(15000)
      else await page.getByRole('button', { name: 'Your session' }).press('Enter')
      await page.locator('body[data-read="aborted"]').waitFor()
    }
    if (mode === 'superseded') {
      await page.clock.runFor(10)
      await page.getByRole('button', { name: 'default', exact: true }).waitFor()
      await page.evaluate(fontsReady)

      assert.equal(await signIn.count(), 0)
      continue
    }
    await signIn.waitFor()
    await page.evaluate(fontsReady)

    assert.equal(await page.locator('.history-list, .run-summary').count(), 0)
  }
}

async function clearExpiredSession(page: Page, diagnostics: Diagnostics) {
  const signIn = page.getByRole('link', { name: 'Sign in with OIDC' })
  const account = page.getByRole('button', { name: 'Account and access, reviewer' })
  const headers = { 'X-Request-ID': 'req_header_' + csrf }
  const error = { code: 'API003', request_id: 'req_body_' + csrf, message: 'private: ' + csrf,
    details: {}, location: null, retryable: false }
  for (const [url, endpoint] of [
    [session, origin + '/api/v1/auth/current-session?**'],
    [runUrl, eventReads],
    [runUrl, path + '/result'],
  ] as const) {
    if (endpoint === path + '/result') {
      await page.route(eventReads, route => route.fulfill({ json: completed }))
    }
    await page.route(endpoint, route => route.fulfill({ status: 422, headers, json: { error } }))

    await page.goto(url)
    await page.getByText('API003', { exact: true }).waitFor()
    if (url === runUrl) await account.waitFor()
    await page.evaluate(fontsReady)

    assert(!(await page.locator('main').innerText()).includes(csrf))
    await page.unroute(endpoint)
    const patches = endpoint === path + '/result'
      ? page.waitForEvent('requestfinished', request => request.url() === path + '/patches') : undefined
    await page.route(endpoint, async route => {
      if (endpoint === eventReads) await account.waitFor()
      if (patches) await patches
      await route.fulfill({ status: 401, headers, body: '{', contentType: 'application/json' })
    })

    await page.reload()
    await signIn.waitFor()
    await page.evaluate(fontsReady)

    assert.equal(await page.locator('.history-list, .run-summary, .account-summary').count(), 0)
    assert(!(await page.locator('main').innerText()).includes(csrf))
    await page.unroute(endpoint)
  }
  await page.unroute(eventReads)
  await checkUnreadableHistory(page, account, signIn)

  assert.deepEqual(diagnostics.events.map(event => event.kind),
    Array<string[]>(3).fill(['http', 'console', 'http', 'console']).flat())
}

async function trackSelectedStep(page: Page, diagnostics: Diagnostics) {
  const [newest, step, started] = active.items
  assert(newest && step && started)
  const waiting = { ...step, attempt_id: null }
  const queued = { ...step, kind: 'node.queued', id: newest.id }
  const finished = { ...step, kind: 'node.succeeded', id: 'event_02' + '0'.repeat(24) }
  let items = [waiting, started]
  const dialog = page.getByRole('dialog', { name: 'Node instance' })
  const marker = dialog.locator('li:has(.source-marker) strong')
  await page.route(eventReads, route => route.fulfill({ json: { ...active, items } }))
  await openLiveRun(page)
  await page.getByRole('button', { name: 'Inspect step ' + String(step.node_instance_id), exact: true }).press('Enter')
  await dialog.waitFor()

  items = [queued, waiting, started]
  await page.clock.runFor(2500)
  await marker.getByText('node.queued').waitFor()

  assert.equal(await dialog.locator('.inspected-id').innerText(), step.node_instance_id)

  items = [finished, queued]
  await page.clock.runFor(2500)
  await page.getByText(/The selected step or attempt has changed/u).waitFor()

  assert.equal(await dialog.count(), 0)
  diagnostics.check()
}

async function expectHistoryInterruption(page: Page) {
  await page.getByRole('button', { name: 'Retry page' }).waitFor()

  assert.equal(await page.locator('.history-notice p').innerText(),
    'CLT001 Connection interrupted while loading events. Choose Retry page to check again.')
}

async function interruptEventPages(page: Page, diagnostics: Diagnostics) {
  const latest = path + '/events?limit=20'
  await page.route(latest, route => route.fulfill({ json: { ...active, next_cursor: 'older' } }))
  await page.route(latest + '&cursor=older', route => route.abort('connectionfailed'))
  await pauseClock(page)
  await withPatchListing(page, async () => {
    await page.goto(runUrl)
    await page.clock.runFor(10)
  })

  await page.getByRole('button', { name: 'Earlier events' }).press('Enter')
  await expectHistoryInterruption(page)

  const reload = page.getByRole('button', { name: 'Reload latest' })
  await page.route(latest, route => route.fulfill({ json: completed }))
  await page.route(path + '/result', route => route.fulfill({ json: saved }))
  await withPatchListing(page, () => reload.press('Enter'))
  await page.getByRole('table', { name: 'Feedback report' }).waitFor()
  await page.route(latest, route => route.abort('connectionfailed'))

  await reload.press('Enter')
  await expectHistoryInterruption(page)

  assert.deepEqual(diagnostics.events.map(event => event.kind), ['requestfailed', 'console', 'requestfailed', 'console'])
}

async function retryInitialHistory(page: Page, diagnostics: Diagnostics) {
  await page.route(eventReads, route => route.abort('connectionfailed'))

  await page.goto(runUrl)
  const retry = page.getByRole('button', { name: 'Retry page' })
  await retry.waitFor()
  await page.getByRole('button', { name: 'Account and access, reviewer' }).waitFor()

  assert(await page.getByText('Connection interrupted while loading events. Choose Retry page to check again and resume updates.').isVisible())
  assert.equal(await page.getByText('Delivery unknown.').count(), 0)
  await page.unroute(eventReads)

  await retry.press('Enter')
  await page.getByRole('list', { name: 'Run events' }).waitFor()

  assert.equal(await retry.count(), 0)
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['requestfailed', 'console'])
}

async function retryWithoutSession(page: Page, diagnostics: Diagnostics) {
  const unavailable = page.getByText('Check your access in Account and access.')
  const retry = page.getByRole('button', { name: 'Retry page' })
  let reads = 0
  await page.route(origin + '/api/v1/auth/current-session?**', route => route.abort('connectionfailed'))
  await page.route(eventReads, route => {
    reads++
    return reads === 2 ? route.abort('connectionfailed') : route.fallback()
  })
  await openLiveRun(page)
  await unavailable.waitFor()

  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await expectHistoryInterruption(page)

  await retry.press('Enter')
  await unavailable.waitFor()
  await page.clock.runFor(10000)

  assert.equal(reads, 3)
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['requestfailed', 'console', 'requestfailed', 'console'])
}

async function dismissReplacedAttempt(page: Page, diagnostics: Diagnostics) {
  const [newest, step, started] = active.items
  assert(newest && step && started)
  let items = [step, started]
  const inspect = page.getByRole('button', { name: 'Inspect step ' + String(step.node_instance_id), exact: true })
  const changed = page.getByText(/The selected step or attempt has changed/u)
  await page.route(eventReads, route => route.fulfill({ json: { ...active, items } }))
  await openLiveRun(page)
  await inspect.press('Enter')
  await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
  await page.getByRole('dialog', { name: 'Attempt', exact: true }).waitFor()

  items = [{ ...newest, kind: 'node.queued', node_instance_id: step.node_instance_id }, ...items]
  await page.clock.runFor(2500)
  await changed.waitFor()

  assert.equal(await page.getByRole('dialog').count(), 0)
  assert(await inspect.evaluate(button => button === document.activeElement))
  assert.equal(await changed.getAttribute('role'), 'status')

  await inspect.press('Enter')
  await page.getByRole('dialog', { name: 'Node instance' }).waitFor()

  assert.equal(await changed.count(), 0)
  assert.equal(await page.getByRole('dialog').locator('.inspected-id').textContent(), step.node_instance_id)
  diagnostics.check()
}

async function refreshPendingResult(page: Page, diagnostics: Diagnostics) {
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  const pending = page.getByText(/The run is still in progress/u)
  let finished = false
  let results = 0
  await page.route(eventReads, route => route.fulfill({
    json: finished ? completed : { ...active, items: running },
  }))
  await page.route(path + '/result', route => {
    results++
    return finished ? route.fulfill({ json: { ...saved, output: { revision: results } } })
      : route.fulfill({ status: 409, json: { error: {
        code: 'API002', message: 'Still running', location: null, request_id: 'req_running', retryable: true,
        details: { reason: 'run_in_progress', next_action: 'check_runs_or_events' },
      } } })
  })
  await openLiveRun(page)
  await button('Check for result').press('Enter')
  await pending.waitFor()
  await followAttempt(page)

  finished = true
  await button('Latest events').press('Enter')
  await page.locator('.run-summary pre').waitFor()
  await page.keyboard.press('Escape')
  await page.clock.runFor(10000)

  assert.equal(results, 2)
  assert.equal(await pending.count(), 0)

  await page.evaluate(() => { Object.defineProperty(navigator, 'clipboard', { value: {} }) })
  await button('Copy').press('Enter')
  const fallback = page.getByText('Select the JSON and copy it manually.')
  await fallback.waitFor()
  await button('Reload latest').press('Enter')
  await page.locator('.run-summary pre').filter({ hasText: '"revision": 3' }).waitFor()

  assert.equal(await fallback.count(), 0)
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
  assert.equal(diagnostics.events[0]?.detail, '409')
}

async function openCancellationPreview(page: Page) {
  await page.getByRole('button', { name: 'More', exact: true }).press('Enter')
  await page.getByRole('button', { name: 'Preview cancellation' }).press('Enter')
}

async function checkInterruptedPreview(page: Page, timeline: typeof active, cancelled: typeof running[number]) {
  await openCancellationPreview(page)
  await page.getByRole('button', { name: 'Confirm run cancellation' }).waitFor()

  timeline.items = [cancelled, ...running]
  await page.clock.runFor(2500)
  await page.locator('.history-list').getByText('run.cancelled').waitFor()

  assert.equal(await page.locator('.event-reason').count(), 0)
  assert(await page.getByText(/ended while the preview was open/u).isVisible())
  assert.equal(await page.getByRole('button', { name: 'Confirm run cancellation' }).count(), 0)

  await page.keyboard.press('Escape')
  await page.locator('#more-actions:focus').waitFor()
  await page.locator('#more-actions').press('Enter')

  assert.equal(await page.getByRole('button', { name: 'Preview cancellation' }).count(), 0)
}

async function expectCleanupOnly(page: Page) {
  await page.locator('#more-actions[aria-expanded="false"]').press('Enter')
  assert(await page.getByRole('button', { name: 'Check cleanup' }).isVisible())
  assert.equal(await page.getByRole('button', { name: 'Preview cancellation' }).count(), 0)
}

async function checkCancellationHistory(page: Page) {
  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await page.locator('.history-list').getByText('attempt.cancelled').first().waitFor()

  await expectCleanupOnly(page)
  assert.equal(await page.getByRole('button', { name: 'Check for result' }).count(), 0)
  assert(await page.locator('.run-version').getByText('Cancelled').isVisible())
  assert(await page.getByText('Observed earlier').isVisible())
  assert(await page.getByText('No saved result.').isVisible())

  await page.getByRole('button', { name: 'Earlier events' }).press('Enter')
  await page.locator('.history-list').getByText('run.started').waitFor()

  await expectCleanupOnly(page)
}

async function checkTerminalFocus(page: Page, timeline: typeof active, history: typeof running, latest: typeof running[number]) {
  const preview = page.getByRole('button', { name: 'Preview cancellation' })
  const heading = page.getByRole('heading', { name: 'Events', exact: true })
  const event = history[10]
  assert(event)
  const reading = page.locator('.history-list').getByText(event.id, { exact: true })
  await page.setViewportSize({ width: 320, height: 480 })
  for (const kind of ['run.failed', 'run.cancelled']) {
    timeline.items = [...history, ...running]
    await page.reload()
    await page.clock.runFor(10)
    await page.locator('#more-actions').press('Enter')
    await preview.waitFor()
    await preview.focus()
    await checkKeyboardFocus(preview)
    if (kind === 'run.cancelled') {
      await reading.evaluate(element => { element.scrollIntoView({ block: 'center' }) })
      assert(await preview.evaluate(element => element === document.activeElement && element.getBoundingClientRect().bottom < 0))
    }

    timeline.items = [{ ...latest, id: 'event_03' + '0'.repeat(24), kind }, ...timeline.items]
    await page.clock.runFor(2500)
    await page.locator('.history-list').getByText(kind).waitFor()

    if (kind === 'run.failed') await checkKeyboardFocus(heading)
    else assert(await reading.evaluate(element => {
      const rect = element.getBoundingClientRect()
      return rect.top >= 0 && rect.bottom <= innerHeight
    }))
  }
}

async function cancelAndCheckCleanup(page: Page, diagnostics: Diagnostics) {
  const [latest] = completed.items
  assert(latest)
  const cancelled = { ...latest, kind: 'run.cancelled', reason: 'cancelled' }
  const timeline = { ...active, items: running }
  const methods: string[] = []
  let remaining: number | null = null
  await page.route(eventReads, (route, request) => {
    const earlier = new URL(request.url()).searchParams.has('cursor')
    return route.fulfill({ json: { ...active, items: earlier ? [cancelled, ...running] : timeline.items,
      next_cursor: !earlier && timeline.items.length === 20 ? 'earlier' : null } })
  })
  await page.route(path + '/cancel-preview', (route, request) => {
    methods.push(request.method())
    return route.fulfill({ json: {
      run_id: run, run_status: remaining === null ? 'running' : 'cancelled', revision: 'a'.repeat(64), cancellable: remaining === null,
      affected_nodes: 0, affected_attempts: 0, outstanding_attempts: remaining ?? 0, offset: 0,
      node_ids: [], attempt_ids: [], next_cursor: null,
    } })
  })
  await openLiveRun(page)
  await checkInterruptedPreview(page, timeline, cancelled)

  const cleanup = page.getByRole('button', { name: 'Check cleanup' })
  const confirm = page.getByRole('button', { name: 'Confirm run cancellation' })
  const refresh = page.getByRole('button', { name: 'Refresh cleanup' })

  await cleanup.press('Enter')
  await page.getByText(/preview does not match/u).waitFor()

  assert.equal(await confirm.count(), 0)
  remaining = 2

  await refresh.press('Enter')
  await page.getByText(/Outstanding attempts: 2/u).waitFor()

  assert.equal(await confirm.count(), 0)
  remaining = 0

  await refresh.press('Enter')
  await page.getByText('No attempts remain outstanding.').waitFor()
  await page.keyboard.press('Escape')
  await page.getByRole('dialog').waitFor({ state: 'detached' })

  await page.locator('#more-actions:focus').waitFor()
  await checkKeyboardFocus(page.locator('#more-actions'))
  assert.deepEqual(methods, ['GET', 'GET', 'GET', 'GET'])

  const attempts = Array.from({ length: 20 }, (_, index) => {
    const suffix = String(99 - index)
    return { ...latest, id: 'event_02' + '0'.repeat(22) + suffix, kind: 'attempt.cancelled',
      attempt_id: 'att_' + '0'.repeat(24) + suffix, node_instance_id: 'node_' + '0'.repeat(24) + suffix }
  })
  timeline.items = attempts
  await checkCancellationHistory(page)

  assert.deepEqual(methods, ['GET', 'GET', 'GET', 'GET'])

  timeline.items = running
  remaining = null
  await page.route(path + '/cancel', (route, request) => {
    methods.push(request.method())
    remaining = 0
    timeline.items = [cancelled, ...timeline.items]
    return route.fulfill({ json: { run_id: run, status: 'cancelled', outstanding_attempts: 0 } })
  })
  await page.reload()
  await page.clock.runFor(10)
  await openCancellationPreview(page)
  await confirm.press('Enter')

  await page.getByRole('button', { name: 'Close and refresh' }).press('Enter')
  await page.locator('#check-cleanup').waitFor({ state: 'attached' })

  await page.locator('#more-actions:focus').waitFor()
  await checkKeyboardFocus(page.locator('#more-actions'))
  await page.locator('#more-actions').press('Enter')
  assert(await cleanup.isVisible())
  assert.deepEqual(methods, ['GET', 'GET', 'GET', 'GET', 'GET', 'POST'])

  await checkTerminalFocus(page, timeline, attempts.slice(0, 16), latest)
  diagnostics.check()
}

async function installVisibilityAndClipboard(page: Page) {
  await page.addInitScript(() => {
    let visibility = 'visible'
    Object.defineProperty(document, 'visibilityState', { get: () => visibility })
    window.addEventListener('toggle-visibility', () => {
      visibility = visibility === 'visible' ? 'hidden' : 'visible'
      document.dispatchEvent(new Event('visibilitychange'))
    })
    Object.defineProperty(navigator, 'clipboard', { value: {
      writeText: (value: string) => {
        document.body.dataset.copied = value
        return Promise.resolve()
      },
    } })
  })
}

async function copyResultAndReturnToUsage(page: Page) {
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  const summary = page.locator('.run-summary')

  await button('Copy').press('Enter')
  await page.getByText('Copied', { exact: true }).waitFor()
  assert.equal(await page.locator('body').getAttribute('data-copied'), await summary.locator('pre').textContent())
  await summary.locator('.run-usage summary').press('Enter')
  await page.clock.runFor(10)
  await summary.locator('.run-usage[open]').waitFor()
  await button('More').press('Enter')
  await button('Runs for this graph').press('Enter')
  await page.clock.runFor(10)
  await page.getByText(/No runs match/u).waitFor()

  await page.goBack()
  await page.getByRole('heading', { name: 'Run history' }).waitFor()
  await page.clock.runFor(10)
  await summary.locator('.run-usage[open]').waitFor()
}

async function followVisibleRun(page: Page, diagnostics: Diagnostics) {
  const button = (name: string) => page.getByRole('button', { name, exact: true })
  const summary = page.locator('.run-summary')
  const history = page.locator('.history-list')
  const [claim, step, started] = active.items
  assert(claim && step && started)
  const queued = { ...step, kind: 'node.queued' }
  const claimed = { ...claim, kind: 'attempt.claimed', attempt_id: step.attempt_id, node_instance_id: step.node_instance_id }
  let items = [queued, started]
  let reads = 0
  let gate: Promise<unknown> | null = null
  await page.route(eventReads, async route => {
    reads++
    if (gate) await gate
    await route.fulfill({ json: { ...active, items } })
  })
  await page.route(path + '/result', route => route.fulfill({ json: { ...saved, output: { done: true } } }))
  await page.route(origin + root + 'runs?**', route => route.fulfill({ json: {
    items: [], observed_at: active.observed_at, next_cursor: null,
  } }))
  await installVisibilityAndClipboard(page)
  const toggle = () => page.evaluate(() => window.dispatchEvent(new Event('toggle-visibility')))
  await openLiveRun(page)
  await button('Check for result').waitFor()

  const poll = new AbortController()
  gate = once(poll.signal, 'abort')
  try {
    const held = page.waitForRequest(eventReads)

    await page.clock.runFor(2500)
    const request = await held
    await page.getByText('Refreshing…').waitFor()

    assert.equal(reads, 2)
    assert(await summary.getByText('Queued · waiting on system').isVisible())
    assert(await history.getByText('node.queued').isVisible())
    assert.equal(await page.getByText(/Stale history/u).count(), 0)
    const aborted = page.waitForEvent('requestfailed', { predicate: candidate => candidate === request })
    await toggle()
    await aborted
  } finally {
    poll.abort()
  }
  await page.clock.runFor(10000)

  assert.equal(reads, 2)
  await toggle()
  await followAttempt(page)
  items = [claimed, queued, started]

  await page.clock.runFor(2500)
  await page.getByRole('dialog').getByText('attempt.claimed').waitFor()

  assert.equal(reads, 3)
  assert.equal(await summary.locator('[data-state="running"]').count(), 1)
  items = completed.items
  await page.clock.runFor(2500)
  await summary.locator('pre').waitFor()
  await page.keyboard.press('Escape')
  await page.clock.runFor(10000)

  assert.equal(reads, 4)
  assert.equal(await button('Preview cancellation').count(), 0)

  await copyResultAndReturnToUsage(page)

  assert.equal(reads, 5)
  items = [queued, started]

  const manualRead = new AbortController()
  gate = once(manualRead.signal, 'abort')
  try {
    const manual = page.waitForRequest(eventReads)
    await button('Reload latest').press('Enter')
    await manual
    await page.getByText('Refreshing…').waitFor()

    assert(await summary.locator('.run-usage[open]').isVisible())
    assert.equal(await page.getByText(/Stale history/u).count(), 0)
  } finally {
    manualRead.abort()
  }
  await summary.getByText('Queued · waiting on system').waitFor()
  await button('Your session, default').press('Enter')
  await page.clock.runFor(10000)

  assert.equal(reads, 6)
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['requestfailed'])
}

export async function liveRunChecks() {
  await journey('disabled', checkSessionRequestIds)
  await journey('disabled', clearExpiredSession)
  await journey('disabled', trackSelectedStep)
  await journey('disabled', interruptEventPages)
  await journey('disabled', retryInitialHistory)
  await journey('disabled', retryWithoutSession)
  await journey('disabled', dismissReplacedAttempt)
  await journey('disabled', refreshPendingResult)
  await journey('disabled', cancelAndCheckCleanup)
  await journey('disabled', followVisibleRun)
}

import assert from 'node:assert/strict'
import { once } from 'node:events'
import { journey, origin, root } from './run-list.ts'
import { events, saved } from './run-result.ts'

export async function liveRunChecks() {
  await journey('disabled', async (page, diagnostics) => {
    const run = saved.run_id
    const active = events(run, false)
    const [newest, step, started] = active.items
    assert(newest && step && started)
    let items = [step, started]
    const inspect = page.getByRole('button', { name: 'Inspect step ' + String(step.node_instance_id), exact: true })
    const changed = page.getByText(/The selected step or attempt has changed/u)
    await page.route(origin + root + 'runs/' + run + '/events?**', route => route.fulfill({ json: { ...active, items } }))
    await page.clock.install({ time: 1000 })
    await page.clock.pauseAt(5000)
    await page.goto(origin + '/console/runs/default/' + run)
    await page.clock.runFor(10)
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
  })

  await journey('disabled', async (page, diagnostics) => {
    const run = saved.run_id
    const path = origin + root + 'runs/' + run
    const active = events(run, false)
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const pending = page.getByText(/The run is still in progress/u)
    let finished = false
    let results = 0
    await page.route(path + '/events?**', route => route.fulfill({
      json: finished ? events(run, true) : { ...active, items: active.items.slice(1) },
    }))
    await page.route(path + '/result', route => {
      results++
      return finished ? route.fulfill({ json: { ...saved, output: { revision: results } } })
        : route.fulfill({ status: 409, json: { error: {
          code: 'API002', message: 'Still running', location: null, request_id: 'req_running', retryable: true,
          details: { reason: 'run_in_progress', next_action: 'check_runs_or_events' },
        } } })
    })
    await page.clock.install({ time: 1000 })
    await page.clock.pauseAt(5000)
    await page.goto(origin + '/console/runs/default/' + run)
    await page.clock.runFor(10)
    await button('Check for result').press('Enter')
    await pending.waitFor()
    await page.locator('.run-summary').getByRole('button', { name: /Inspect step/u }).press('Enter')
    await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
    await button('Follow this attempt').press('Enter')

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
  })
  await journey('disabled', async (page, diagnostics) => {
    const run = saved.run_id
    const path = origin + root + 'runs/' + run
    const active = events(run, false)
    const [latest] = events(run, true).items
    assert(latest)
    let items = active.items.slice(1)
    const methods: string[] = []
    let remaining: number | null = null
    await page.route(path + '/events?**', route => route.fulfill({ json: { ...active, items } }))
    await page.route(path + '/cancel-preview', (route, request) => {
      methods.push(request.method())
      return route.fulfill({ json: {
        run_id: run, run_status: remaining === null ? 'running' : 'cancelled', revision: 'a'.repeat(64), cancellable: remaining === null,
        affected_nodes: 0, affected_attempts: 0, outstanding_attempts: remaining ?? 0, offset: 0,
        node_ids: [], attempt_ids: [], next_cursor: null,
      } })
    })
    await page.clock.install({ time: 1000 })
    await page.clock.pauseAt(5000)
    await page.goto(origin + '/console/runs/default/' + run)
    await page.clock.runFor(10)
    await page.getByRole('button', { name: 'Preview cancellation' }).press('Enter')
    await page.getByRole('button', { name: 'Confirm run cancellation' }).waitFor()

    items = [{ ...latest, kind: 'run.cancelled' }, ...items]
    await page.clock.runFor(2500)
    await page.locator('.history-list').getByText('run.cancelled').waitFor()

    assert(await page.getByText(/ended while the preview was open/u).isVisible())
    assert.equal(await page.getByRole('button', { name: 'Confirm run cancellation' }).count(), 0)

    await page.keyboard.press('Escape')
    await page.locator('.run-header h1:focus').waitFor()

    assert.equal(await page.getByRole('button', { name: 'Preview cancellation' }).count(), 0)
    const cleanup = page.getByRole('button', { name: 'Check cleanup' })
    const refresh = page.getByRole('button', { name: 'Refresh cleanup' })

    await cleanup.press('Enter')
    await page.getByText(/preview does not match/u).waitFor()

    assert.equal(await page.getByRole('button', { name: 'Confirm run cancellation' }).count(), 0)
    remaining = 2

    await refresh.press('Enter')
    await page.getByText(/Outstanding attempts: 2/u).waitFor()

    assert.equal(await page.getByRole('button', { name: 'Confirm run cancellation' }).count(), 0)
    remaining = 0

    await refresh.press('Enter')
    await page.getByText('No attempts remain outstanding.').waitFor()
    await page.keyboard.press('Escape')
    await page.getByRole('dialog').waitFor({ state: 'detached' })

    assert(await cleanup.evaluate(button => button === document.activeElement))
    assert.deepEqual(methods, ['GET', 'GET', 'GET', 'GET'])
    diagnostics.check()
  })
  await journey('disabled', async (page, diagnostics) => {
    const run = saved.run_id
    const path = origin + root + 'runs/' + run
    const url = origin + '/console/runs/default/' + run
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const summary = page.locator('.run-summary')
    const history = page.locator('.history-list')
    const active = events(run, false)
    const [claim, step, started] = active.items
    assert(claim && step && started)
    const queued = { ...step, kind: 'node.queued' }
    const claimed = { ...claim, kind: 'attempt.claimed', attempt_id: step.attempt_id, node_instance_id: step.node_instance_id }
    let items = [queued, started]
    let reads = 0
    let gate: AbortController | null = null
    await page.route(path + '/events?**', async route => {
      reads++
      if (gate && !gate.signal.aborted) await once(gate.signal, 'abort')
      await route.fulfill({ json: { ...active, items } })
    })
    await page.route(path + '/result', route => route.fulfill({ json: { ...saved, output: { done: true } } }))
    await page.route(origin + root + 'runs?**', route => route.fulfill({ json: {
      items: [], observed_at: active.observed_at, next_cursor: null,
    } }))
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
    const toggle = () => page.evaluate(() => window.dispatchEvent(new Event('toggle-visibility')))
    await page.clock.install({ time: 1000 })
    await page.clock.pauseAt(5000)
    await page.goto(url)
    await page.clock.runFor(10)
    await button('Check for result').waitFor()
    gate = new AbortController()
    const held = page.waitForRequest(path + '/events?**')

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
    gate.abort()
    await page.clock.runFor(10000)

    assert.equal(reads, 2)
    await toggle()
    await summary.getByRole('button', { name: /Inspect step/u }).press('Enter')
    await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
    await button('Follow this attempt').press('Enter')
    items = [claimed, queued, started]

    await page.clock.runFor(2500)
    await page.getByRole('dialog').getByText('attempt.claimed').waitFor()

    assert.equal(reads, 3)
    assert.equal(await summary.locator('[data-state="running"]').count(), 1)
    items = events(run, true).items
    await page.clock.runFor(2500)
    await summary.locator('pre').waitFor()
    await page.keyboard.press('Escape')
    await page.clock.runFor(10000)

    assert.equal(reads, 4)
    assert.equal(await button('Preview cancellation').count(), 0)
    await button('Copy').press('Enter')
    await page.getByText('Copied', { exact: true }).waitFor()
    assert.equal(await page.locator('body').getAttribute('data-copied'), await summary.locator('pre').textContent())
    await summary.locator('.run-usage summary').press('Enter')
    await page.clock.runFor(10)
    await summary.locator('.run-usage[open]').waitFor()
    await button('Graph runs').press('Enter')
    await page.clock.runFor(10)
    await page.getByText(/No runs match/u).waitFor()

    await page.goBack()
    await page.getByRole('heading', { name: 'Run history' }).waitFor()
    await page.clock.runFor(10)
    await summary.locator('.run-usage[open]').waitFor()

    assert.equal(reads, 5)
    items = [queued, started]
    gate = new AbortController()
    const manual = page.waitForRequest(path + '/events?**')
    await button('Reload latest').press('Enter')
    await manual
    await page.getByText('Refreshing…').waitFor()

    assert(await summary.locator('.run-usage[open]').isVisible())
    assert.equal(await page.getByText(/Stale history/u).count(), 0)
    gate.abort()
    await summary.getByText('Queued · waiting on system').waitFor()
    await button('Your session').press('Enter')
    await page.clock.runFor(10000)

    assert.equal(reads, 6)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['requestfailed'])
  })
}

import assert from 'node:assert/strict'
import { join } from 'node:path'
import type { Locator, Page } from 'playwright'
import { checkKeyboardFocus, type Diagnostics } from './page.ts'
import { journey, origin, root } from './run-list.ts'
import { events, saved } from './run-result.ts'

const at = '2026-12-16T09:00:00.123456Z'
const session = origin + '/api/v1/auth/current-session?limit=100'
const graphs = [
  { graph: 'report', step: 'summarize', digit: '1', colorScheme: 'light', width: 1280 },
  { graph: 'orders', step: 'validate', digit: '2', colorScheme: 'dark', width: 320 },
] as const

async function reveal(page: Page, row: Locator, id: string) {
  const toggle = row.getByRole('button', { name: 'Show full event ID ' + id, exact: true })
  const copy = row.getByRole('button', { name: 'Copy event ID ' + id, exact: true })
  const value = row.locator('.event-id-value')

  assert.equal(await toggle.getAttribute('aria-expanded'), 'false')
  assert.equal(await copy.count(), 0)
  assert.equal(await toggle.locator('span').last().innerText(), id.slice(-7))
  assert(await toggle.getByText(id, { exact: true }).isVisible())

  await toggle.press('Enter')
  await page.keyboard.press('Tab')

  await checkKeyboardFocus(copy)
  assert.equal(await value.innerText(), id)
  assert.equal(await row.getByRole('button', { name: 'Collapse event ID ' + id, exact: true }).getAttribute('aria-expanded'), 'true')
  return copy
}

export async function checkEventDenial(page: Page, diagnostics: Diagnostics, url: string, action: () => Promise<unknown>) {
  const [response, request] = await Promise.all([
    page.waitForResponse(url),
    Promise.race([
      page.waitForEvent('requestfinished', item => item.url() === url),
      page.waitForEvent('requestfailed', item => item.url() === url),
    ]),
    page.waitForEvent('requestfinished', item => item.url() === session),
    action(),
  ])

  assert.equal(response.status(), 403)
  assert(request === response.request())
  const failure = request.failure()
  if (failure) assert.equal(failure.errorText, 'net::ERR_ABORTED')
  assert.deepEqual(diagnostics.events.filter(event => event.kind === 'requestfailed'),
    failure ? [{ kind: 'requestfailed', detail: 'net::ERR_ABORTED' }] : [])
  const reports = diagnostics.events.filter(event => event.kind !== 'requestfailed')
  assert.deepEqual(reports.map(event => event.kind), ['http', 'console'])
  assert.equal(reports[0]?.detail, '403')
  assert.match(reports[1]?.detail ?? '', /\b403\b/u)
}

export async function checkEventIds(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const writes: string[] = []
    await page.exposeFunction('recordWrite', (value: string) => { writes.push(value) })
    await page.addInitScript(() => {
      const recorder = window as Window & { recordWrite?: (value: string) => Promise<void> }
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
        writeText: (value: string) => recorder.recordWrite?.(value),
      } })
    })
    for (const { graph, step, digit, colorScheme, width } of graphs) {
      const key = digit.repeat(26)
      const run = 'run_' + key
      const version = 'gv_' + key
      const path = origin + root + 'runs/' + run
      const url = origin + '/console/runs/default/' + run
      const prefix = 'event_' + key.slice(0, 19)
      const latest = prefix + '3000000'
      const earlier = prefix + '2000000'
      const item = { run_id: run, at, node_path: step, node_instance_id: 'node_' + key, attempt_id: 'att_' + key,
        actor: { kind: 'user', owner: 'operator', token_id: 'session-reference' } }
      const items = [
        { ...item, id: prefix + '4000001', kind: 'run.failed', node_path: null, node_instance_id: null, attempt_id: null },
        { ...item, id: latest, kind: 'node.failed' },
        { ...item, id: earlier, kind: 'node.queued' },
      ]
      const body = { graph, graph_version_id: version, graph_version_number: 1, observed_at: at, next_cursor: null, items }
      const nodes = [{ id: step, kind: 'command', body: null }]
      await page.route(origin + root + 'launchable-graphs/' + graph + '/topology?graph_version=' + version, route =>
        route.fulfill({ json: { graph, graph_version_id: version, number: 1, root: { nodes, edges: [] }, subgraphs: {} } }))
      await page.route(path + '/events?**', route => route.fulfill({ json: body }))
      await page.emulateMedia({ colorScheme })
      await page.setViewportSize({ width, height: 844 })
      await page.goto(url)
      await page.locator('#map-' + step).waitFor()
      const row = page.getByRole('list', { name: 'Run events' }).getByRole('listitem').nth(1)
      const inspect = row.getByRole('button', { name: 'Inspect step for ' + latest, exact: true })
      const before = writes.length

      assert.equal(await row.locator('.event-id').count(), 0)
      await row.getByRole('button', { name: 'Event IDs and actor for ' + latest, exact: true }).press('Space')
      const copy = await reveal(page, row, latest)

      assert.equal(writes.length, before)
      assert.equal(await inspect.getAttribute('id'), latest)
      assert(await row.getByText(item.attempt_id, { exact: true }).isVisible())
      await copy.press('Space')
      await row.getByText('Copied', { exact: true }).waitFor()

      assert.deepEqual(writes.slice(before), [latest])
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      await row.screenshot({ path: join(output, 'event-row-' + colorScheme + '.png') })

      await inspect.press('Enter')
      const dialog = page.getByRole('dialog', { name: 'Node instance' })
      const related = dialog.getByRole('list', { name: 'Related events' }).getByRole('listitem')
      const other = related.last()
      const copyOther = await reveal(page, other, earlier)

      assert(await related.first().getByText('Inspecting').isVisible())
      assert.equal(writes.length, before + 1)
      await copyOther.press('Enter')
      await other.locator('[aria-live="polite"]').filter({ hasText: 'Copied' }).waitFor()

      assert.deepEqual(writes.slice(before), [latest, earlier])
      assert.equal(page.url(), url)

      await page.evaluate(() => {
        Object.defineProperty(navigator, 'clipboard', { value: {
          writeText: () => Promise.reject(new DOMException('Refused', 'NotAllowedError')),
        } })
      })

      await copyOther.press('Enter')
      await other.getByText('Copy the full event ID manually.').waitFor()

      assert.equal(await page.evaluate(() => window.getSelection()?.toString()), earlier)
      assert.equal(await other.getByText('Copied', { exact: true }).count(), 0)
      assert(await dialog.evaluate(panel => panel.scrollWidth <= panel.clientWidth))
      await dialog.screenshot({ path: join(output, 'event-ids-' + colorScheme + '.png') })

      await other.getByRole('button', { name: 'Collapse event ID ' + earlier, exact: true }).press('Space')

      assert.equal(await copyOther.count(), 0)
      assert.equal(await other.locator('.event-id-value').count(), 0)
      await page.keyboard.press('Escape')
      await dialog.waitFor({ state: 'detached' })
      await checkKeyboardFocus(inspect)
      await page.evaluate(async () => { await document.fonts.ready })
      diagnostics.check()
    }
  }, true, true)

  await journey('disabled', async (page, diagnostics) => {
    const url = origin + root + 'runs/' + saved.run_id + '/events?limit=20'
    const history = events(saved.run_id, true)
    const items = history.items.map(item => item.kind === 'run.succeeded' ? { ...item, kind: 'run.failed' } : item)
    const row = page.getByRole('list', { name: 'Run events' }).getByRole('listitem').nth(1)
    await page.route(url, route => route.fulfill({ json: { ...history, items } }))
    await Promise.all([
      page.waitForEvent('requestfinished', request => request.url() === session),
      page.goto(origin + '/console/runs/default/' + saved.run_id),
    ])
    const toggle = row.getByRole('button', { name: /^Show full event ID /u })
    await toggle.press('Enter')
    await page.keyboard.press('Tab')
    const copy = row.getByRole('button', { name: /^Copy event ID /u })
    await checkKeyboardFocus(copy)
    await page.evaluate(() => { Object.defineProperty(navigator, 'clipboard', { value: null }) })

    await copy.press('Enter')
    await row.getByText('Copy the full event ID manually.').waitFor()

    assert.equal(await page.evaluate(() => window.getSelection()?.toString()), await row.locator('.event-id-value').innerText())
    diagnostics.check()
    await page.route(url, route => route.fulfill({ status: 403, body: 'unreadable' }))

    await checkEventDenial(page, diagnostics, url, async () => {
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      await page.locator('.history-notice').getByText(/access to this run/u).waitFor()
    })

    assert.equal(await page.locator('.event-id, .history-list').count(), 0)
    assert.equal(await page.evaluate(() => window.getSelection()?.toString()), '')
  }, true)
}

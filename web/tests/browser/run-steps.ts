import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import type { Locator, Page, Route } from 'playwright'
import { webRoot } from './build.ts'
import { checkCleanup, Ownership } from './ownership.ts'
import { contextFor, Diagnostics } from './page.ts'
import { costReport } from './run-cost.ts'
import { saved } from './run-result.ts'

const origin = 'https://127.0.0.1:44443'
const run = 'run_01JCE8H63M86YBS2P0NN4R3JDH'
const other = 'run_01JCE8H63M86YBS2P0NN4R3JDJ'
const address = '/console/runs/default/' + run
const events = '/console/api/v1/namespaces/default/runs/'
const observed = '2026-12-16T09:00:00.123456Z'
const node = 'node_01JCE8H63M86YBS2P0NN4R3JDK'
const peer = 'node_01JCE8H63M86YBS2P0NN4R3JDM'
const retry = 'att_01JCE8H63M86YBS2P0NN4R3JDN'
const first = 'att_01JCE8H63M86YBS2P0NN4R3JDP'
const unrelated = 'att_01JCE8H63M86YBS2P0NN4R3JDQ'

function row(index: number, kind: string, instance: string, attempt: string | null) {
  return {
    id: 'event_01JCE8H63M86YBS2P0NN4R3JD' + String(index), run_id: run, at: observed, kind,
    node_instance_id: instance, attempt_id: attempt, actor: { kind: 'system', component: 'scheduler' },
  }
}

const queued = row(7, 'node.queued', node, retry)
const started = row(6, 'attempt.started', node, retry)
const failed = row(4, 'node.failed', node, first)
const latest = [
  row(8, 'node.queued', peer, unrelated), queued, started,
  row(5, 'node.ready', peer, null), failed,
]
const earlier = row(3, 'node.queued', node, first)
const review = {
  item: {
    version: 1, question: 'Accept report?', id: node.slice(5), graph: 'report', step: 'review', agent: saved.node_path,
    deadline: '2099-12-16T09:00:00.123456Z', run_id: run, graph_version_id: saved.graph_version_id,
    attempt_id: saved.attempt_id, result_id: '01JCE8H63M86YBS2P0NN4R3JDR', session_id: '01JCE8H63M86YBS2P0NN4R3JDS',
    result_digest: 'a'.repeat(64), session_digest: 'b'.repeat(64), schema_digest: 'c'.repeat(64),
    graph_digest: 'd'.repeat(64), source_digest: 'e'.repeat(64), cost_digest: 'f'.repeat(64),
  },
  revision: '0'.repeat(64), result: saved,
  cost: { version: 1, usd_estimate: null, pricing_status: 'not_billable', completeness: 'partial' },
}

async function inspectSteps(page: Page, width: number, directory: string) {
  const steps = page.locator('.run-steps')
  const opener = steps.getByRole('button', { name: 'Inspect step ' + node })
  const dialog = page.getByRole('dialog')
  const related = dialog.getByRole('list', { name: 'Related events' })
  await page.setViewportSize({ width, height: 480 })
  await page.emulateMedia({ colorScheme: width === 320 ? 'dark' : 'light' })
  await page.evaluate(() => { window.scrollTo(0, 120) })

  await steps.getByRole('button', { name: 'Inspect step ' + peer }).focus()
  await page.keyboard.press('Tab')
  const offset = await page.evaluate(() => window.scrollY)

  assert(await opener.evaluate(button => button === document.activeElement && button.matches(':focus-visible')))
  assert.deepEqual(await steps.locator('li code').allTextContents(), [peer, node])
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  await page.screenshot({ path: join(directory, `steps-${String(width)}.png`) })

  await page.keyboard.press('Enter')
  await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

  assert(await dialog.locator('h2').evaluate(element => element === document.activeElement
    && element.getBoundingClientRect().bottom <= innerHeight))
  assert.equal(await dialog.locator('.inspected-id').textContent(), node)
  assert.deepEqual(await related.locator('code').allTextContents(), [queued.id, started.id, failed.id])
  assert.equal(await related.locator('li:has(.source-marker) code').textContent(), queued.id)
  assert.deepEqual(await dialog.locator('.relation code').allTextContents(), [retry, first])
  assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))

  await page.keyboard.press('Tab')
  await page.keyboard.press('Tab')
  await page.keyboard.press('Tab')
  await page.keyboard.press('Space')
  await dialog.getByRole('heading', { name: 'Attempt', exact: true }).waitFor()

  assert.equal(await dialog.locator('.inspected-id').textContent(), first)
  assert.deepEqual(await related.locator('code').allTextContents(), [failed.id])

  await dialog.getByRole('button', { name: /Node instance/u }).press('Enter')
  await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')

  assert.deepEqual(await related.locator('code').allTextContents(), [queued.id, started.id])

  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'detached' })

  assert(await opener.evaluate(button => button === document.activeElement))
  assert(offset > 0)
  assert.equal(await page.evaluate(() => window.scrollY), offset)
  assert.equal(page.url(), origin + address)
}

async function inspectCost(page: Page, directory: string, account: Locator) {
  const url = origin + events + run + '/cost'
  const tree = costReport(run, first, retry)
  const step = tree.nodes[0]
  const [failure, success] = step.attempts
  assert(failure && success)
  const estimate = { completeness: 'partial', usd_estimate: '1.75', known_usd_estimate: '1.75' }
  const partial = { ...failure.cost, ...estimate, observation_gap_attempts: 1,
    models: failure.cost.models.map(model => ({ ...model, ...estimate, model: 'retry-model' })) }
  const total = { ...partial, usd_estimate: '2', known_usd_estimate: '2', models: [...failure.cost.models, ...partial.models] }
  const priced = { ...tree, cost: total, nodes: [{ ...step, cost: total, attempts: [failure, { ...success, cost: partial }] }] }
  const opener = page.getByRole('button', { name: 'Inspect step ' + node })
  const dialog = page.getByRole('dialog')
  const choose = (id: string) => dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: id }).press('Enter')
  const back = dialog.getByRole('button', { name: /Node instance/u })
  const cost = dialog.getByRole('region', { name: 'Attempt cost' })
  const show = cost.getByRole('button', { name: 'Show attempt cost' })
  const refresh = cost.getByRole('button', { name: 'Refresh cost' })
  let respond = (route: Route) => route.fulfill({ json: priced })
  await page.route(url, async (route, request) => {
    assert.equal(request.method(), 'GET')
    assert.equal(await request.headerValue('authorization'), null)
    await respond(route)
  })
  await page.setViewportSize({ width: 320, height: 900 })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto(origin + address)
  await page.getByText(/need transcript access/u).waitFor()
  await opener.press('Enter')

  await choose(first)
  await show.press('Enter')
  await cost.getByText('triage #1 · failed').waitFor()

  assert.match(await cost.innerText(), /Estimated USD 0\.25 · complete usage coverage/u)
  assert.doesNotMatch(await cost.innerText(), /1\.75|retry-model|Run total/u)
  assert.deepEqual(await cost.locator('dd').allTextContents(), ['120', '0', 'Unknown', '60', '30'])
  assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))
  await dialog.screenshot({ path: join(directory, 'attempt-cost-failed.png') })

  const hold = new AbortController()
  respond = async route => {
    if (!hold.signal.aborted) await once(hold.signal, 'abort')
    await route.fulfill({ json: tree })
  }
  const pending = page.waitForRequest(url)
  await refresh.press('Enter')
  const request = await pending
  const cancelled = page.waitForEvent('requestfailed', { predicate: read => read === request })

  try {
    await back.press('Enter')
    await cancelled
    await choose(retry)

    assert.equal(request.failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await dialog.locator('.cost-attempt').count(), 0)
    respond = route => route.fulfill({ json: priced })
    await show.press('Enter')
    await cost.getByText('triage #2 · succeeded').waitFor()
  } finally {
    hold.abort()
  }

  assert.match(await cost.innerText(), /Estimated USD 1\.75 · partial usage coverage/u)
  assert.doesNotMatch(await cost.innerText(), /failed|0\.25|example-model|Subscription/u)
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.emulateMedia({ colorScheme: 'light' })
  assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))
  await dialog.screenshot({ path: join(directory, 'attempt-cost-retry.png') })

  respond = route => route.fulfill({ json: tree })
  await refresh.press('Enter')
  await cost.getByText(/Subscription · no USD estimate/u).first().waitFor()

  assert.doesNotMatch(await cost.innerText(), /1\.75|0\.25/u)

  const missing = { ...success.cost, models: [], pricing_status: 'unpriced', completeness: 'unavailable',
    observed_at: null, missing_report_attempts: 1 }
  respond = route => route.fulfill({ json: { ...tree, nodes: [{ ...step, attempts: [{ ...success, cost: missing }] }] } })
  await refresh.press('Enter')
  await cost.getByText('USD unknown · unavailable usage coverage').waitFor()

  assert.match(await cost.innerText(), /Attempts missing reports · 1/u)

  for (const alternative of [{ ...success, attempt_id: unrelated }, { ...success, node_instance_id: peer }]) {
    respond = route => route.fulfill({ json: { ...tree, nodes: [{ ...step, attempts: [failure, alternative] }] } })

    await cost.getByRole('button', { name: 'Hide cost' }).press('Enter')
    await show.press('Enter')
    await cost.getByText(/missing from the run cost report/u).waitFor()

    assert.equal(await cost.locator('.cost-attempt').count(), 0)
  }

  respond = route => route.fulfill({ json: priced })
  await refresh.press('Enter')
  await cost.getByText('retry-model').waitFor()

  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await show.waitFor()
  await page.getByText(/need transcript access/u).waitFor()

  assert.equal(await cost.locator('.cost-attempt').count(), 0)
  await show.press('Enter')
  await cost.getByText('retry-model').waitFor()

  await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
  await dialog.getByRole('button', { name: /Return to selected event/u }).press('Enter')
  await show.waitFor()

  assert.equal(await cost.locator('.cost-attempt').count(), 0)
  await show.press('Enter')
  await cost.getByText('retry-model').waitFor()

  respond = route => route.fulfill({ json: { ...priced, run_id: other } })
  await refresh.press('Enter')
  await cost.getByText(/CLT003/u).waitFor()

  assert.equal(await cost.locator('.cost-attempt').count(), 0)
  respond = route => route.fulfill({ json: priced })
  await refresh.press('Enter')
  await cost.getByText('retry-model').waitFor()

  await dialog.getByRole('button', { name: 'Open run by ID' }).press('Enter')
  await page.getByLabel('Run ID in default').fill(other)
  await page.keyboard.press('Enter')
  await page.getByText('No events yet.').waitFor()
  await account.waitFor()

  assert.equal(await page.locator('.cost-attempt, dialog').count(), 0)

  await page.evaluate(() => { history.back() })
  await show.waitFor()

  assert.equal(await dialog.locator('.inspected-id').textContent(), retry)
  assert.equal(await cost.locator('.cost-attempt').count(), 0)

  await show.press('Enter')
  await cost.getByText('retry-model').waitFor()
  await cost.getByRole('button', { name: 'Hide cost' }).press('Enter')

  assert(await show.evaluate(button => button === document.activeElement))
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: 'Show cost by attempt' }).waitFor()
  await account.waitFor()

  assert(await opener.evaluate(button => button === document.activeElement))
  await opener.press('Enter')
  await choose(first)
  await show.press('Enter')
  await cost.getByText('triage #1 · failed').waitFor()
  respond = route => route.fulfill({ status: 403, json: { error: {
    code: 'API005', message: 'Forbidden', location: null, details: {}, request_id: 'req_denied', retryable: false,
  } } })

  await refresh.press('Enter')
  await page.getByText('API005').waitFor()
  await account.waitFor()

  assert.equal(await page.locator('dialog, .run-cost, .run-summary, .history-list').count(), 0)
  assert(await page.getByRole('heading', { name: 'Events', exact: true }).evaluate(element => element === document.activeElement))
}

export async function runStepChecks(directory: string) {
  const owner = new Ownership()
  owner.origin = origin
  const diagnostics = new Diagnostics()
  const assets = join(webRoot, '../src/kora/api/static')
  const reads: string[] = []
  const session = new AbortController()
  let reviewer = true
  let reviewReads = 0
  let items = latest
  let denied = false
  const returnRead = new AbortController()
  let holdReturn = false
  try {
    const browser = await owner.startBrowser()
    const context = await contextFor(browser, origin, diagnostics)
    const page = await context.newPage()
    const account = page.getByRole('button', { name: 'Account and access, operator' })
    const opener = page.getByRole('button', { name: 'Inspect step ' + node })
    const dialog = page.getByRole('dialog')
    await page.route(origin + '/**', async (route, request) => {
      const { pathname, search } = new URL(request.url())
      if (pathname === address) {
        await route.fulfill({ path: join(assets, 'index.html'), headers: {
          'Set-Cookie': '__Host-kora_csrf=' + 'a'.repeat(64) + '; Secure; Path=/; SameSite=Strict',
        } })
      } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(pathname)) {
        await route.fulfill({ path: join(assets, pathname) })
      } else if (pathname === '/api/v1/auth/current-session' && search === '?limit=100') {
        if (!session.signal.aborted) await once(session.signal, 'abort')
        await route.fulfill({ headers: reviewer ? { 'X-Kora-Inbox': 'default' } : {}, json: {
          owner: 'operator', approve: false, platform: false,
          items: [{ name: holdReturn && denied ? 'support' : 'default', transcripts: reviewer }],
          next_cursor: null, observed_at: observed,
        } })
      } else if (pathname === '/console/api/v1/namespaces/default/inbox/' + review.item.id) {
        reviewReads++
        await route.fulfill({ json: review })
      } else if (pathname === events + run + '/events') {
        reads.push(search)
        if (holdReturn && !returnRead.signal.aborted) await once(returnRead.signal, 'abort')
        if (denied) {
          await route.fulfill({ status: 403, json: { error: {
            code: 'API005', message: 'Forbidden', location: null, details: {}, request_id: 'req_denied', retryable: false,
          } } })
          return
        }
        const older = search === '?limit=20&cursor=older'
        await route.fulfill({ json: {
          observed_at: observed, next_cursor: older ? null : 'older', items: older ? [earlier] : items,
        } })
      } else if (pathname === events + other + '/events' && search === '?limit=20') {
        await route.fulfill({ json: { observed_at: observed, next_cursor: null, items: [] } })
      } else {
        diagnostics.add('unexpected', 'request')
        await route.abort()
      }
    })

    items = [row(9, 'approval.requested', node, null), row(8, 'node.waiting', node, null)]
    await page.goto(origin + address)
    await opener.press('Enter')
    await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

    assert.equal(await dialog.locator('.relation').count(), 0)

    await page.keyboard.press('Escape')
    session.abort()
    await page.getByRole('button', { name: 'Review in Inbox' }).waitFor()

    assert(await opener.evaluate(button => button === document.activeElement))

    const feedback = page.getByLabel('Feedback (optional)')
    await page.getByRole('button', { name: 'Review in Inbox' }).press('Enter')
    await feedback.fill('Check sources')

    await opener.press('Enter')
    await dialog.getByRole('button', { name: 'Close details' }).press('Enter')

    assert.equal(await feedback.inputValue(), 'Check sources')
    assert.equal(reviewReads, 1)
    assert.deepEqual(reads, ['?limit=20'])

    reviewer = false
    items = latest
    reads.length = 0
    await page.goto(origin + address)
    await page.getByText(/need transcript access/u).waitFor()
    await page.evaluate(async () => { await document.fonts.ready })
    for (const width of [1280, 320]) await inspectSteps(page, width, directory)

    assert.deepEqual(reads, ['?limit=20'])
    diagnostics.check()

    await opener.press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: first }).press('Enter')
    await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
    await dialog.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await dialog.getByText('Earlier page').waitFor()

    assert.equal(await dialog.locator('.inspected-id').textContent(), first)
    assert.deepEqual(await dialog.locator('li code').allTextContents(), [earlier.id])
    assert.deepEqual(await page.locator('.run-steps li code').allTextContents(), [node])

    await dialog.getByRole('button', { name: /Return to selected event/u }).press('Enter')
    await dialog.getByRole('heading', { name: 'Attempt', exact: true }).waitFor()

    assert.equal(await dialog.locator('.inspected-id').textContent(), first)
    assert.deepEqual(reads, ['?limit=20', '?limit=20&cursor=older', '?limit=20'])

    await dialog.getByRole('button', { name: 'Close details' }).press('Enter')
    await opener.waitFor()

    assert(await opener.evaluate(button => button === document.activeElement))

    await page.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await page.locator('.history-list').getByText(earlier.id).waitFor()
    await opener.press('Enter')

    assert.deepEqual(await dialog.locator('.relation code').allTextContents(), [first])
    assert.equal(await dialog.locator('li:has(.source-marker) code').textContent(), earlier.id)

    await page.keyboard.press('Escape')
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.locator('.history-list').getByText(queued.id).waitFor()

    assert.equal(await dialog.count(), 0)

    await opener.press('Enter')
    items = [row(9, 'node.succeeded', node, retry), ...latest]
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.locator('.run-steps').getByText('Succeeded').waitFor()

    assert.equal(await dialog.count(), 0)
    assert.deepEqual(await page.locator('.run-steps li code').allTextContents(), [node, peer])

    await opener.press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')
    await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
    items = [row(2, 'node.ready', peer, null)]
    await dialog.getByRole('button', { name: /Return to selected event/u }).press('Enter')
    await page.getByText(/The selected step or attempt has changed/u).waitFor()

    assert.equal(await dialog.count(), 0)
    assert.equal(await opener.count(), 0)

    items = latest
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await opener.press('Enter')
    await dialog.getByRole('button', { name: 'Open run by ID' }).press('Enter')
    await page.getByLabel('Run ID in default').fill(other)
    await page.keyboard.press('Enter')
    await page.getByText('No events yet.').waitFor()
    await account.waitFor()

    assert.equal(await page.locator('dialog, .run-steps').count(), 0)

    await page.evaluate(() => { history.back() })
    await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

    assert.equal(await dialog.locator('.inspected-id').textContent(), node)
    diagnostics.check()

    await page.keyboard.press('Escape')
    await opener.waitFor()
    await account.waitFor()

    assert(await opener.evaluate(button => button === document.activeElement))

    await opener.press('Enter')
    denied = true
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.getByText('API005').waitFor()
    await account.waitFor()

    assert.equal(await page.locator('dialog, .run-steps, .history-list').count(), 0)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])

    denied = false
    await page.getByRole('button', { name: 'Your session' }).click()
    await page.getByRole('button', { name: 'Open run by ID' }).click()
    await page.getByLabel('Run ID in default').fill(run)
    await page.keyboard.press('Enter')
    await account.waitFor()
    await opener.press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: first }).press('Enter')
    await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
    await dialog.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await dialog.getByText('Earlier page').waitFor()
    holdReturn = true
    const url = origin + events + run + '/events?limit=20'
    const pending = page.waitForRequest(url)
    await dialog.getByRole('button', { name: /Return to selected event/u }).press('Enter')
    const original = await pending
    const stopped = page.waitForEvent('requestfailed', { predicate: request => request === original })
    const replacement = page.waitForRequest(url)

    denied = true
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await stopped
    const recheck = await replacement
    const cancelled = page.waitForEvent('requestfailed', { predicate: request => request === recheck })
    await page.keyboard.press('Escape')
    await cancelled
    returnRead.abort()
    await page.getByText('This namespace is no longer in your session.').waitFor()

    assert.equal(original.failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(recheck.failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await page.locator('dialog, .run-steps, .history-list, .run-destination').count(), 0)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'requestfailed', 'requestfailed'])
    await page.getByRole('button', { name: 'Your session' }).click()
    await page.getByRole('rowheader', { name: 'support' }).waitFor()
    assert.equal(await page.getByRole('rowheader', { name: 'default' }).count(), 0)

    denied = false
    holdReturn = false
    items = [row(9, 'node.succeeded', node, retry), failed]
    await inspectCost(page, directory, account)

    assert.deepEqual(diagnostics.events.map(event => event.kind), [
      'http', 'console', 'requestfailed', 'requestfailed', 'requestfailed', 'http', 'console',
    ])
    await context.close()
  } finally {
    returnRead.abort()
    session.abort()
    checkCleanup(await owner.close())
  }
}

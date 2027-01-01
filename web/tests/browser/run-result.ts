import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import type { Locator, Page, Request, Route } from 'playwright'
import { runArtifactChecks } from './run-artifacts.ts'
import { runCostChecks } from './run-cost.ts'
import { webRoot } from './build.ts'
import { checkCleanup, Ownership } from './ownership.ts'
import { checkKeyboardFocus, contextFor, Diagnostics } from './page.ts'

const origin = 'https://127.0.0.1:44443'
const first = 'run_01JCE8H63M86YBS2P0NN4R3JDH'
const second = 'run_01JCE8H63M86YBS2P0NN4R3JDJ'
const rejected = 'run_01JCE8H63M86YBS2P0NN4R3JDP'
const path = '/console/api/v1/namespaces/default/runs/'
const observed = '2026-12-16T09:00:00.123456Z'
const final = '01JCE8H63M86YBS2P0NN4R3JDK'
const earlier = '01JCE8H63M86YBS2P0NN4R3JDM'
const observation = {
  observation_id: 'usage-1', observation_sequence: 1, observed_at: observed, completeness: 'partial',
}
export const saved = {
  run_id: first, graph_version_id: 'gv_01JCE8H63M86YBS2P0NN4R3JDN',
  node_path: 'report', attempt_id: 'att_' + final, status: 'succeeded',
  output: { topics: [
    { topic: 'delivery', customers: 2, message_ids: ['M1', 'M3', 'M4'] },
    { topic: 'billing', customers: 1, message_ids: ['M2'] },
  ] },
  usage: [{
    ...observation, model: 'gpt-5', billing_class: 'subscription', basis: 'price_table',
    input_tokens: 0, cached_input_tokens: 256, cache_creation_tokens: 0, output_tokens: 143, reasoning_tokens: 34,
    known_token_fields: ['cached_input_tokens', 'output_tokens', 'reasoning_tokens'],
    cache_creation_by_ttl: null, reported_usd: null, delta_of_session_totals: false, source: {},
  }],
  usage_coverage: { ...observation, version: 1, attribution_gap: false, observation_gap: false },
}
const single = {
  ...saved, run_id: second, node_path: 'triage', attempt_id: 'att_' + earlier,
  output: { M1: 'delivery', M2: 'billing', M3: 'delivery', M4: 'delivery' },
}

export const eventGraph = { graph: 'report', graph_version_id: saved.graph_version_id, graph_version_number: 1 }

export function events(run: string, finished: boolean) {
  const rows = run === first
    ? finished ? [['run.succeeded'], ['node.succeeded', final], ['node.queued', final], ['node.succeeded', earlier]]
      : [['run.succeeded', earlier], ['node.waiting', final], ['run.started']]
    : [['run.succeeded'], ['node.succeeded', earlier]]
  const items = rows.map(([kind, attempt], index) => ({
    id: 'event_01JCE8H63M86YBS2P0NN4R3JD' + String(9 - index), kind, run_id: run, at: observed,
    actor: { kind: 'system', component: 'scheduler' }, attempt_id: attempt ? 'att_' + attempt : null,
    node_instance_id: attempt ? 'node_' + (attempt === final ? final : earlier) : null,
  }))
  return { ...eventGraph, observed_at: observed, next_cursor: null, items }
}

function reviewEvents(run: string) {
  const scheduler = { kind: 'system', component: 'scheduler' }
  const reviewer = { kind: 'user', owner: 'reviewer', token_id: 'review-session' }
  const answered = '2026-12-16T09:02:00.123456Z'
  const requested = '2026-12-16T09:00:01.123456Z'
  const row = (index: number, kind: string, at: string) => ({
    run_id: run, id: 'event_01JCE8H63M86YBS2P0NN4R3JD' + String(index), kind, at,
    actor: scheduler, node_instance_id: 'node_01JCE8H63M86YBS2P0NN4R3JDQ', node_path: 'review', attempt_id: null,
  })
  const outcome = run === rejected ? 'failed' : 'succeeded'
  const latest = [
    { ...row(6, 'run.' + outcome, answered), node_instance_id: null, node_path: null },
    { ...row(5, 'node.' + outcome, answered), reason: run === rejected ? 'approval_rejected' : null },
    { ...row(4, 'approval.responded', answered), actor: reviewer },
  ]
  const older = [
    row(3, 'approval.requested', requested),
    row(2, 'node.waiting', requested),
    { ...row(1, 'node.succeeded', observed), node_instance_id: 'node_' + earlier, node_path: single.node_path,
      attempt_id: single.attempt_id },
  ]
  return { ...eventGraph, observed_at: answered, next_cursor: null, items: [...latest, ...older] }
}

async function openRun(page: Page, run: string) {
  await page.getByRole('button', { name: 'More', exact: true }).press('Enter')
  await page.getByRole('button', { name: 'Open run by ID' }).press('Enter')
  await page.getByLabel('Run ID in default').fill(run)
  await page.keyboard.press('Enter')
}

async function appearance(page: Page, directory: string) {
  const table = page.getByRole('table', { name: 'Feedback report' })
  await table.waitFor()
  await page.evaluate(async () => { await document.fonts.ready })

  const row = table.getByRole('row', { name: /delivery/u })
  const steps = page.locator('.run-steps li')
  const cells = await row.getByRole('cell').allTextContents()

  assert.deepEqual(cells, ['2', 'M1M3M4'])
  assert.deepEqual(await row.locator('code').allTextContents(), ['M1', 'M3', 'M4'])
  assert.equal(await steps.count(), 2)
  assert.equal(await steps.first().locator('code').first().textContent(), 'report')
  assert.equal(await steps.last().locator('code').count(), 1)
  assert.equal(await steps.getByText('Succeeded', { exact: false }).count(), 2)
  for (const width of [1280, 768, 375, 320]) {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ colorScheme: width === 375 ? 'dark' : 'light' })
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await page.screenshot({ path: join(directory, `result-${String(width)}.png`) })
  }

  await page.getByText('Run usage').press('Enter')
  const usage = page.locator('.run-usage')
  const counts = await usage.locator('dd').allTextContents()

  assert.deepEqual(counts, ['Unknown', '256', 'Unknown', '143', '34'])
  assert.match(await usage.innerText(), /partial coverage/u)
  assert.match(await usage.innerText(), /Subscription usage — tokens recorded without USD estimate/u)
  await page.setViewportSize({ width: 320, height: 420 })
  await usage.locator('summary').focus()
  await page.keyboard.press('Tab')
  const step = steps.first().getByRole('button')
  assert(await step.evaluate(button => document.activeElement === button))

  await page.setViewportSize({ width: 1280, height: 420 })
  await page.keyboard.press('Enter')
  await page.getByRole('dialog', { name: 'Node instance' }).waitFor()
  await page.keyboard.press('Escape')

  assert(await step.evaluate(button => {
    const rect = button.getBoundingClientRect()
    return document.activeElement === button && rect.top >= 0 && rect.bottom <= innerHeight
      && rect.left >= 0 && rect.right <= innerWidth
  }))
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
}

async function overflow(page: Page, summary: Locator) {
  const settle = () => page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => { requestAnimationFrame(() => { resolve() }) })
  }))
  const output = summary.locator('pre')
  const expand = summary.getByRole('button', { name: 'Expand full JSON' })
  const collapse = summary.getByRole('button', { name: 'Collapse JSON' })
  const cue = summary.getByText('More JSON continues below. Scroll this region or expand it.')
  await page.setViewportSize({ width: 320, height: 400 })
  await expand.waitFor()

  assert.equal(await output.getAttribute('aria-describedby'), await cue.getAttribute('id'))
  assert.equal(await expand.getAttribute('aria-controls'), await output.getAttribute('id'))
  assert.equal(await expand.getAttribute('aria-expanded'), 'false')
  assert(await output.evaluate(el => el.scrollHeight > el.clientHeight && getComputedStyle(el).maxHeight !== 'none'))
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  await output.focus()
  await page.keyboard.press('PageDown')
  const scrolled = await page.waitForFunction(() => (document.activeElement?.scrollTop ?? 0) > 0)
  await scrolled.dispose()

  assert(await output.evaluate(el => el === document.activeElement && el.scrollTop > 0))
  await page.keyboard.press('Tab')
  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await collapse.waitFor()
  await settle()

  await checkKeyboardFocus(collapse)
  assert.equal(await collapse.getAttribute('aria-expanded'), 'true')
  assert(await output.evaluate(el => getComputedStyle(el).maxHeight === 'none' && el.scrollHeight <= el.clientHeight + 1))
  assert.equal(await output.getAttribute('aria-describedby'), null)
  assert.equal(await cue.count(), 0)
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  await page.keyboard.press('Enter')
  await expand.waitFor()
  await settle()

  await checkKeyboardFocus(expand)
  assert.equal(await expand.getAttribute('aria-expanded'), 'false')
  assert(await output.evaluate(el => el.scrollHeight > el.clientHeight))
  await page.setViewportSize({ width: 320, height: 900 })
}

function refusal(status: number, code: string, details: Record<string, string> = {}) {
  return { status, json: { error: {
    code, message: status === 401 ? 'Authentication is required.' : status === 503 ? 'Required service is unavailable.' : 'private error details',
    location: null, details, request_id: 'req_synthetic', retryable: details.reason === 'run_in_progress' || status === 503,
  } } }
}

export function nestedOutput(kind: 'object' | 'array', depth: number) {
  let child: unknown = kind
  for (let level = 1; level < depth; level++) child = kind === 'array' ? [child] : { child }
  return { child }
}

export async function runResultChecks(directory: string) {
  const owner = new Ownership()
  owner.origin = origin
  const diagnostics = new Diagnostics()
  const assets = join(webRoot, '../src/kora/api/static')
  let transcripts = true
  let finished = true
  let reads = 0
  const checkReads = (expected: number) => { assert.equal(reads, expected) }
  let respond = (route: Route) => route.fulfill({ json: saved })
  try {
    const browser = await owner.startBrowser()
    await runArtifactChecks(browser, directory)
    const context = await contextFor(browser, origin, diagnostics)
    const page = await context.newPage()
    const failed: Request[] = []
    const settled = new WeakSet<Request>()
    const changes = new EventTarget()
    const settle = (request: Request) => {
      settled.add(request)
      changes.dispatchEvent(new Event('settled'))
    }
    page.on('requestfailed', request => { failed.push(request); settle(request) })
    page.on('requestfinished', settle)
    const summary = page.getByRole('region', { name: 'Run summary' })
    const reload = page.getByRole('button', { name: 'Reload latest' })
    const output = summary.locator('pre')
    const explanation = summary.locator('.graph-output')
    const fields = explanation.locator('.graph-fields code')
    const responseNotice = summary.locator('.review-response')
    await context.addCookies([{ url: origin, name: '__Host-kora_session', value: 'synthetic', secure: true,
      httpOnly: true, sameSite: 'Strict' }])
    await page.route(origin + '/**', async (route, request) => {
      const { pathname, search } = new URL(request.url())
      if (pathname === '/console/runs/default/' + first) {
        await route.fulfill({ path: join(assets, 'index.html'), headers: {
          'Set-Cookie': '__Host-kora_csrf=' + 'a'.repeat(64) + '; Secure; Path=/; SameSite=Strict',
          'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src data:",
        } })
      } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(pathname)) {
        await route.fulfill({ path: join(assets, pathname) })
      } else if (pathname === '/api/v1/auth/current-session' && ['?limit=100', '?limit=100&cursor=next'].includes(search)) {
        const continued = search.endsWith('cursor=next')
        await route.fulfill({ json: {
          owner: 'operator', approve: false, platform: false,
          items: continued ? [{ name: 'support', transcripts: true }] : [{ name: 'default', transcripts }],
          next_cursor: continued || transcripts ? null : 'next', observed_at: observed,
        } })
      } else if (search === '?limit=20' && [first, second].some(run => pathname === path + run + '/events')) {
        await route.fulfill({ json: events(pathname === path + first + '/events' ? first : second, finished) })
      } else if (search === '' && [first, second].some(run => pathname === path + run + '/result')) {
        assert.equal(request.method(), 'GET')
        assert.equal(await request.headerValue('authorization'), null)
        assert((await request.headerValue('cookie'))?.includes('__Host-kora_session=synthetic'))
        reads++
        if (pathname === path + second + '/result') await route.fulfill({ json: single })
        else await respond(route)
      } else {
        diagnostics.add('unexpected', 'request')
        await route.abort()
      }
    })

    await page.goto(origin + '/console/runs/default/' + first)
    await appearance(page, directory)

    checkReads(1)
    assert.equal(await explanation.count(), 0)
    diagnostics.check()

    const verdict = { ...saved, node_path: 'check_evidence', output: { supported: false, next_step: 'Inspect the fixture.\nRetry the job.' } }
    respond = route => route.fulfill({ json: verdict })

    await reload.press('Enter')
    await explanation.waitFor()

    checkReads(2)
    assert(await page.locator('.run-version [data-state="succeeded"]').isVisible())
    assert.equal(await summary.locator('.output-heading code').innerText(), verdict.node_path)
    assert.deepEqual(await fields.allTextContents(), ['supported = false'])
    assert.match(await explanation.innerText(), /Execution can succeed when the graph returns false/u)
    assert.match(await explanation.innerText(), /See next_step in the JSON below/u)
    assert.doesNotMatch(await explanation.innerText(), /Inspect the fixture|Retry the job/u)
    assert.equal(await responseNotice.count(), 0)
    assert.deepEqual(JSON.parse(await output.innerText()), verdict.output)

    await page.setViewportSize({ width: 320, height: 900 })
    await page.emulateMedia({ colorScheme: 'dark' })

    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await summary.locator('.run-output').screenshot({ path: join(directory, 'result-verdict-dark.png') })
    await page.setViewportSize({ width: 1280, height: 420 })
    await page.emulateMedia({ colorScheme: 'light' })

    await page.route(origin + path + rejected + '/events?limit=20', route => route.fulfill({ json: reviewEvents(rejected) }))

    await openRun(page, rejected)
    await summary.getByText(/No saved result\./u).waitFor()

    assert(await page.locator('.run-version [data-state="failed"]').isVisible())
    assert.match(await responseNotice.innerText(), /approval\.responded.*review step reports rejection/u)
    assert(await summary.getByText('approval_rejected', { exact: true }).isVisible())
    assert.equal(await summary.locator('pre, .graph-output, .run-usage, .output-heading').count(), 0)
    checkReads(2)

    respond = route => route.fulfill({ json: { ...saved, output: { approved: true } } })

    await page.evaluate(() => { history.back() })
    await explanation.getByText('approved = true').waitFor()

    checkReads(3)
    assert.deepEqual(await fields.allTextContents(), ['approved = true'])
    assert.match(await explanation.innerText(), /do not establish independent verification, human approval or permission to publish/u)
    assert.equal(await responseNotice.count(), 0)
    assert.doesNotMatch(await summary.innerText(), /approval\.responded|approval_rejected/u)

    transcripts = false
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await summary.getByText(/need transcript access/u).waitFor()

    assert.equal(await output.count(), 0)
    assert.equal(await explanation.count(), 0)
    checkReads(3)

    await runCostChecks(page, directory, origin + path + first + '/cost', first)

    const account = page.getByRole('dialog', { name: 'Account and access' })
    await page.getByRole('button', { name: 'Account and access' }).click()
    await account.getByRole('button', { name: 'Next page' }).press('Enter')
    await account.getByText('support').waitFor()
    await page.keyboard.press('Escape')

    assert(await summary.getByText(/need transcript access/u).isVisible())
    checkReads(3)

    const hold = new AbortController()
    respond = async route => {
      await once(hold.signal, 'abort')
      await route.fulfill({ json: verdict })
    }
    const review = reviewEvents(second)
    const latest = origin + path + second + '/events?limit=20'
    await page.route(latest, route => route.fulfill({ json: {
      ...review, next_cursor: 'older', items: review.items.slice(0, 3),
    } }))
    transcripts = true
    const pending = page.waitForRequest(origin + path + first + '/result')
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    const held = await pending
    await summary.getByText('Loading saved result…').waitFor()
    const stopped = page.waitForEvent('requestfailed', { predicate: request => request === held })
    await openRun(page, second)
    await output.waitFor()
    hold.abort()
    const failure = await stopped

    assert.equal(failure.failure()?.errorText, 'net::ERR_ABORTED')
    assert.deepEqual(JSON.parse(await output.innerText()), single.output)
    assert.equal(await explanation.count(), 0)
    assert.match(await responseNotice.innerText(), /approval\.responded.*event omits the decision/u)
    assert.doesNotMatch(await responseNotice.innerText(), /approved|reject/iu)
    assert.equal(await summary.locator('table').count(), 0)
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length && !location.search && !location.hash))

    const beforePaging = reads
    await page.route(latest + '&cursor=older', route => route.fulfill({ json: {
      ...review, items: review.items.slice(3),
    } }))

    await page.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await page.locator('.page-freshness').getByText(/Earlier page/u).waitFor()

    checkReads(beforePaging)
    assert.equal(await responseNotice.count(), 0)
    assert.equal(await explanation.count(), 0)
    assert.equal(await output.count(), 0)

    await reload.press('Enter')
    await output.waitFor()
    const beforeRevocation = reads
    transcripts = false

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await summary.getByText(/need transcript access/u).waitFor()

    checkReads(beforeRevocation)
    assert.match(await responseNotice.innerText(), /approval\.responded.*event omits the decision/u)
    assert.equal(await summary.locator('pre, .graph-output, .run-usage, .output-heading').count(), 0)
    assert.doesNotMatch(await summary.innerText(), /delivery|billing/u)

    transcripts = true
    const inert = { topics: [{ topic: '<img src=x>', customers: '2', message_ids: ['M1'] }] }
    respond = route => route.fulfill({ json: { ...saved, output: inert } })

    await page.evaluate(() => { history.back() })
    await output.getByText(/img src=x/u).waitFor()

    checkReads(beforeRevocation + 1)
    assert.deepEqual(JSON.parse(await output.innerText()), inert)
    assert.equal(await responseNotice.count(), 0)
    assert.equal(await explanation.count(), 0)
    assert.equal(await summary.locator('img, table').count(), 0)

    const invalidFlags = { approved: 'false', supported: 0, nested: { approved: true }, 'approved\u202e': false }
    respond = route => route.fulfill({ json: { ...saved, output: invalidFlags } })
    const flagsResponse = page.waitForResponse(origin + path + first + '/result')

    await reload.click()
    const receivedFlags = await flagsResponse
    await output.getByText(/"approved\\u202e"/u).waitFor()

    assert.equal(receivedFlags.status(), 200)
    checkReads(beforeRevocation + 2)
    assert.deepEqual(JSON.parse(await output.innerText()), invalidFlags)
    assert.equal(await responseNotice.count(), 0)
    assert.equal(await explanation.count(), 0)

    for (const kind of ['object', 'array'] as const) {
      const nested = nestedOutput(kind, 16)
      respond = route => route.fulfill({ json: { ...saved, output: nested } })

      await reload.click()
      await output.getByText(`"${kind}"`).waitFor()

      assert.deepEqual(JSON.parse(await output.innerText()), nested)
    }
    await overflow(page, summary)

    const before = reads
    finished = false
    const flags = { approved: false, supported: true, value: 'large', reason: '<img src=x>\u202e' }
    respond = route => route.fulfill({ contentType: 'application/json',
      body: JSON.stringify({ ...saved, output: flags }).replace('"large"', '9007199254740993') })

    await reload.click()
    await summary.getByText(/Waiting/u).waitFor()

    assert.equal(await output.count(), 0)
    checkReads(before)
    assert(await page.locator('.run-version [data-state="started"]').isVisible())
    assert.equal(await page.locator('.run-version [data-state="succeeded"]').count(), 0)
    assert.equal(await summary.getByText('report', { exact: true }).count(), 0)

    finished = true
    await page.emulateMedia({ colorScheme: 'light' })
    await summary.getByRole('button', { name: 'Check for result' }).press('Enter')
    await output.waitFor()

    assert.match(await output.innerText(), /9007199254740993/u)
    assert.deepEqual(await fields.allTextContents(), ['approved = false', 'supported = true'])
    assert.match(await explanation.innerText(), /See reason in the JSON below/u)
    assert.match(await explanation.innerText(), /do not establish independent verification, human approval or permission to publish/u)
    assert.doesNotMatch(await explanation.innerText(), /img src|\u202e/u)
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    assert(await summary.evaluate(element => document.activeElement === element))
    await summary.locator('.run-output').screenshot({ path: join(directory, 'result-verdict-light.png') })

    assert.equal(await summary.getByText(/Waiting/u).count(), 0)
    assert.equal(await page.locator('.history-list').getByText('run.succeeded').count(), 1)
    const oversized = { ...saved, output: { large: 'x'.repeat(1024 * 1024) } }
    const expectedAborts = [held]
    for (const invalid of [single, oversized,
      { ...saved, graph_version_id: 'gv_' + '2'.repeat(26) },
      { ...saved, output: nestedOutput('object', 17) },
      { ...saved, output: nestedOutput('array', 17) },
      { ...saved, usage: [{ ...saved.usage[0], known_token_fields: ['output_tokens', 'output_tokens'] }] },
      { ...saved, usage: [{ ...saved.usage[0], known_token_fields: ['cache_creation_tokens'],
        cache_creation_by_ttl: { '5m': 0, '1h': 1 } }] },
      { ...saved, usage: [{ ...saved.usage[0], source: { raw: 'private' } }] }]) {
      respond = route => route.fulfill({ json: invalid })
      const response = page.waitForResponse(origin + path + first + '/result')

      await reload.click()
      const received = await response
      const request = received.request()
      const signal = AbortSignal.timeout(10000)
      while (!settled.has(request)) await once(changes, 'settled', { signal })
      await summary.getByText(/CLT003/u).waitFor()

      assert.equal(received.status(), 200)
      assert.equal(await output.count(), 0)
      assert.equal(await explanation.count(), 0)
      assert.equal(await summary.locator('table').count(), 0)
      if (invalid === oversized && request.failure()) {
        assert.equal(request.failure()?.errorText, 'net::ERR_ABORTED')
        expectedAborts.push(request)
      } else assert.equal(request.failure(), null)
    }

    const conflicts = [
      ['run_in_progress', 'The run is still in progress. No result has been saved yet. Check again after the next update.'],
      ['run_failed', 'The run failed without saving a result. Choose Show run inputs or Show run artifacts if available.'],
      ['run_cancelled', 'The run was cancelled without saving a result. Choose Show run inputs or Show run artifacts if available.'],
      ['read_projection_too_large', 'The saved result exceeded the read limit.'],
    ] as const
    for (const [reason, message] of conflicts) {
      const details: Record<string, string> = reason === 'read_projection_too_large'
        ? { reason, run_id: first } : { reason, next_action: 'check_runs_or_events' }
      respond = route => route.fulfill(refusal(409, 'API002', details))

      if (reason === 'run_cancelled' || reason === 'read_projection_too_large') {
        await reload.click()
      } else {
        const sync = page.waitForRequest(origin + path + first + '/events?limit=20')
        await summary.getByRole('button', { name: 'Retry result' }).click()
        await sync
      }
      const failure = summary.locator('p').filter({ hasText: message })
      await failure.waitFor()

      if (reason === 'run_failed' || reason === 'run_cancelled') {
        assert.equal(await summary.getByRole('button', { name: 'Retry result' }).count(), 0)
      } else if (reason === 'run_in_progress') {
        assert.equal(await failure.getAttribute('role'), 'status')
      }

      assert.equal(await failure.innerText(), `API002 ${message} Request req_synthetic`)
      assert.equal(await output.count(), 0)
      assert.equal(await explanation.count(), 0)
    }

    for (const [status, code, text] of [
      [503, 'API011', 'Result unavailable. Retry this read. If it persists, have the operator check stored artifacts and any changed command profiles.'],
      [404, 'API001', 'No saved result is available for this run.'],
      [403, 'API005', ''],
      [401, 'API009', ''],
    ] as const) {
      respond = route => route.fulfill(refusal(status, code))

      await summary.getByRole('button', { name: 'Retry result' }).click()
      if (status === 401) await page.getByText(/Sign in to view/u).waitFor()
      else await summary.getByText(new RegExp(code, 'u')).waitFor()

      if (text) assert.equal(await summary.locator('p').filter({ hasText: code }).innerText(), `${code} ${text} Request req_synthetic`)
      if (status === 503) assert(await summary.getByRole('button', { name: 'Retry result' }).isVisible())
      assert.equal(await output.count(), 0)
      assert.equal(await explanation.count(), 0)
      assert.equal(await page.getByText('private error details').count(), 0)
      assert.equal(await page.locator('.history-list').count(), status === 401 ? 0 : 1)
    }
    assert.equal(failed.length, expectedAborts.length)
    expectedAborts.forEach((request, index) => { assert.equal(failed[index], request) })
    assert.deepEqual(diagnostics.events.map(event => event.kind), [
      'http', 'console', ...expectedAborts.map(() => 'requestfailed'),
      ...conflicts.flatMap(() => ['http', 'console']),
      'http', 'console', 'http', 'console', 'http', 'console', 'http', 'console',
    ])
    await context.close()
  } finally {
    checkCleanup(await owner.close())
  }
}

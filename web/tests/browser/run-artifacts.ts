import assert from 'node:assert/strict'
import { once } from 'node:events'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { Browser, Locator, Page, Route } from 'playwright'
import { webRoot } from './build.ts'
import { checkKeyboardFocus, checkNativeSelect, contextFor, Diagnostics } from './page.ts'
import { personalDraft, personalIssue, teamDraft } from './publication-actions.ts'
import { checkQuoteComparison } from './quote-comparison.ts'

const origin = 'https://127.0.0.1:44443'
const assets = join(webRoot, '../src/kora/api/static')
const base = '/console/api/v1/namespaces/default/'
const key = (index: number) => String(index).padStart(26, '0')
const run = 'run_' + key(1)
const path = base + 'runs/' + run + '/'
const url = origin + '/console/runs/default/' + run
const marker = 'a'.repeat(64)
const at = '2026-12-16T09:00:00.123456Z'
const revision = 'b'.repeat(64)
const source = {
  id: 'art_' + key(1), node_instance_id: 'node_' + key(2), attempt_id: 'att_' + key(3),
  run_id: run, node_path: 'report@2.rank', output_name: 'weekly_report', type_name: 'StructuredOutput',
  status: 'published', size: 2048, payload_state: 'present', contract_digest: '1'.repeat(64),
  digest: '2'.repeat(64), payload_digest: '3'.repeat(64), worker_id: 'worker-01', image_digest: null,
  created_at: at, updated_at: at,
}
const peer = { ...source, id: 'art_' + key(9), run_id: 'run_' + key(2), node_path: null, output_name: 'messages', attempt_id: null }
const peerUrl = origin + '/console/runs/default/' + peer.run_id
const detail = {
  ...source, validation_result: { outcome: 'valid' }, digest_selection: { fields: [''] },
  preview: null, preview_redacted: false, preview_truncated: false, preview_source: 'inline',
}
const upstream = {
  artifact_version_id: source.id, consumed_artifact_version_id: peer.id, input_name: 'feedback',
  relation: 'consumed', artifact: peer, created_at: at,
}
const impact = {
  run_id: run, run_status: 'running', revision, cancellable: true, affected_nodes: 50,
  affected_attempts: 1, outstanding_attempts: 2, offset: 0, next_cursor: revision + '.50',
  node_ids: Array.from({ length: 50 }, (_, i) => 'node_' + key(i)), attempt_ids: [],
}
const item = {
  approval_id: key(1), node_instance_id: source.node_instance_id, step: 'publish_changes',
  bound_commit_sha: '4'.repeat(40), observed_head_sha: '4'.repeat(40), action_kind: 'draft_change_request',
  status: 'reconciled', confirmed_draft: true, external_id: '42', number: 17,
  url: 'https://github.com/example/project/pull/17', reason: 'reconciled_after_unknown',
  error_class: null, observed_at: at,
}
const pin = { graph: 'report', graph_version_id: 'gv_01JCE8H63M86YBS2P0NN4R3JDN', graph_version_number: 1 }
const envelope = { observed_at: at, next_cursor: null }
const runEvent = { id: 'event_' + key(1), kind: 'node.started', node_path: 'weekly_report', run_id: run, at,
  actor: { kind: 'system', component: 'scheduler' }, attempt_id: source.attempt_id, node_instance_id: source.node_instance_id }
const summary = { ...source, output_name: 'summary', node_path: 'triage', node_instance_id: 'node_' + key(4), attempt_id: 'att_' + key(5) }
const fontsReady = async () => { await document.fonts.ready }
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
async function press(page: Page, name: string) {
  if (name === 'Preview cancellation' || (page.viewportSize()?.width ?? 1280) <= 640
    && ['Show run artifacts', 'Show external actions'].includes(name) && !await page.locator('dialog[open]').count()) {
    await button(page, 'More').press('Enter')
  }
  await button(page, name).press('Enter')
}
const escape = (page: Page) => page.keyboard.press('Escape')

async function appearance(page: Page, directory: string, name: string) {
  const dialog = page.locator('.inspection')
  await page.evaluate(async () => { await document.fonts.ready })
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    for (const width of [1280, 768, 375, 320]) {
      await page.setViewportSize({ width, height: 900 })

      if (name === 'artifact-list') {
        await checkNativeSelect(dialog.getByRole('combobox', { name: 'Per page' }), width <= 650 ? 44 : 40)
      }
      assert(await dialog.evaluate(element => [element, ...element.querySelectorAll('.inspection-body, pre, code')]
        .every(node => node.scrollWidth <= node.clientWidth)))
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      await page.screenshot({ path: join(directory, name + '-' + colorScheme + '-' + String(width) + '.png') })
    }
  }
  await page.setViewportSize({ width: 1280, height: 900 })
}

async function checkActiveArtifacts(page: Page) {
  const event = (index: number, kind: string, step: string | null) => ({
    id: 'event_' + key(index), kind, node_path: step, run_id: run, at,
    actor: { kind: 'system', component: 'scheduler' }, attempt_id: null,
    node_instance_id: step ? 'node_' + key(step === 'diagnose' ? 2 : step === 'publish' ? 4 : 3) : null,
  })
  const items = [event(1, 'node.running', 'diagnose')]
  const artifact = { ...source, node_path: 'diagnose' }
  const row = page.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const refresh = button(page, 'Refresh')
  const requests: string[] = []
  const poll = async () => {
    const reading = page.waitForResponse(origin + path + 'events?**')
    await page.clock.runFor(2500)
    await reading
    await page.locator('.refreshing[data-visible="true"]').waitFor({ state: 'hidden' })
    await page.clock.runFor(250)
  }
  await page.route(origin + path + 'events?**', route => route.fulfill({ json: { ...pin, ...envelope, items } }))
  await page.route(origin + path + 'artifacts?**', route => {
    requests.push(new URL(route.request().url()).search)
    return route.fulfill({ json: { ...envelope, items: items.length > 1 ? [artifact] : [] } })
  })
  await page.route(origin + base + 'artifacts/' + artifact.id, route => route.fulfill({ json: { ...detail, ...artifact } }))
  await page.route(origin + base + 'artifacts/' + artifact.id + '/lineage?**', route => route.fulfill({
    json: { ...envelope, artifact_id: artifact.id, direction: 'upstream', items: [] },
  }))
  await page.clock.install({ time: 1000 })
  await page.clock.pauseAt(5000)
  await page.goto(url)
  await page.clock.runFor(10)
  await press(page, 'Show run artifacts')
  await page.getByText('No published artifacts on this page.').waitFor()
  await refresh.focus()

  items.unshift(event(3, 'node.running', 'verify_quote'), event(2, 'node.succeeded', 'diagnose'))
  await poll()
  await row.waitFor()
  await poll()

  assert.deepEqual(requests, ['?limit=100', '?limit=100'])
  await checkKeyboardFocus(refresh)

  await refresh.press('Enter')
  await row.press('Enter')
  await button(page, 'Upstream').waitFor()
  items.unshift(event(4, 'node.succeeded', 'verify_quote'))
  await poll()

  assert.equal(requests.length, 3)
  assert(await button(page, 'Upstream').isVisible())

  await press(page, 'Upstream')
  await page.getByText(/No related artifacts/u).waitFor()
  items.unshift(event(5, 'node.failed', 'publish'))
  await poll()

  assert.equal(requests.length, 3)
  assert(await page.getByText(/No related artifacts/u).isVisible())

  await escape(page)
  await page.locator('dialog.inspection').waitFor({ state: 'detached' })
  await press(page, 'Show run artifacts')
  await row.waitFor()
  const visibility = (state: 'hidden' | 'visible') => page.evaluate(state => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: state })
    document.dispatchEvent(new Event('visibilitychange'))
  }, state)
  items.unshift(event(6, 'run.failed', null))

  await page.clock.runFor(2250)
  await page.locator('.history-list').getByText('run.failed', { exact: true }).waitFor()
  await visibility('hidden')
  await page.clock.runFor(500)

  assert.equal(requests.length, 4)

  const final = page.waitForResponse(origin + path + 'artifacts?**')

  await visibility('visible')
  await page.clock.runFor(250)
  await final
  await visibility('hidden')
  await visibility('visible')
  await page.clock.runFor(5000)

  assert.equal(requests.length, 5)
  assert(await row.isVisible())
}

class ArtifactCatalog {
  items = [source]
  next: string | null = null
  tooLarge = false
  read = (route: Route) => route.fulfill({ json: detail })
  edge: typeof upstream | null = upstream
  edgeCursor: string | null = null

  showDetail(change: Record<string, unknown>) {
    this.read = route => route.fulfill({ json: { ...detail, ...change } })
  }

  list(route: Route, search: string) {
    if (this.tooLarge && search !== '?limit=10') {
      return route.fulfill({ status: 409, headers: { 'X-Request-ID': key(7) }, json: {
        error: { code: 'API002', message: 'private', location: null, details: {}, retryable: false, request_id: 'req_' + marker },
      } })
    }
    return route.fulfill({ json: { ...envelope,
      items: search.includes('cursor=more') ? [source] : this.items, next_cursor: this.next } })
  }

  lineage(route: Route, search: string) {
    const direction = new URLSearchParams(search).get('direction')
    const downstream = { ...upstream, artifact_version_id: peer.id, consumed_artifact_version_id: source.id }
    const items = this.edge ? [direction === 'upstream' ? this.edge : downstream] : []
    return route.fulfill({ json: { ...envelope, artifact_id: source.id, direction, next_cursor: this.edgeCursor, items } })
  }
}

class Cancellation {
  state: 'ready' | 'inconsistent' | 'stale' | 'cancelled' | 'restricted' = 'ready'
  apply = (route: Route) => route.fulfill({ status: 409, contentType: 'application/json', body: 'private' })

  preview(route: Route, search: string) {
    if (this.state === 'restricted') {
      return route.fulfill({ status: 403, headers: { 'X-Request-ID': 'req_synthetic' }, contentType: 'application/json', body: 'private' })
    }
    if (this.state === 'cancelled') return route.fulfill({ json: { ...impact, run_status: 'cancelled', cancellable: false,
      affected_nodes: 0, affected_attempts: 0, outstanding_attempts: 0, node_ids: [], next_cursor: null } })
    if (!search) return route.fulfill({ json: this.state === 'inconsistent' ? { ...impact, affected_attempts: 3 } : impact })
    assert.equal(search, '?cursor=' + revision + '.50')
    if (this.state === 'stale') return route.fulfill({ status: 409, json: { error: {
      code: 'API006', message: 'Conflict', location: null, details: {}, request_id: 'req_stale', retryable: false,
    } } })
    return route.fulfill({ json: { ...impact, offset: 50, node_ids: [], attempt_ids: [source.attempt_id], next_cursor: null } })
  }
}

type ActionPage = { items: Record<string, unknown>[]; next_cursor: string | null }

async function openWithoutArtifacts(page: Page, diagnostics: Diagnostics) {
  const documentText = await readFile(join(assets, 'index.html'), 'utf8')
  const catalog = new ArtifactCatalog()
  const cancellation = new Cancellation()
  const actions: ActionPage = { items: [item], next_cursor: null }
  const requests: string[] = []
  const event = { ...runEvent }
  const grant = { name: 'default', transcripts: true }
  const session = { owner: 'operator', approve: false, platform: false, items: [grant], next_cursor: null, observed_at: at }
  let capability = false

  await page.context().addCookies([{ url: origin, name: '__Host-kora_session', value: 'synthetic', secure: true,
    httpOnly: true, sameSite: 'Strict' }])
  await page.route(origin + '/**', async (route, request) => {
    const { pathname, search } = new URL(request.url())
    if (request.url() === url || request.url() === peerUrl) {
      const hint = capability ? '<meta name="kora-artifacts" content="enabled" />' : ''
      return route.fulfill({ body: documentText.replace('</head>', hint + '</head>'), contentType: 'text/html',
        headers: { 'Set-Cookie': '__Host-kora_csrf=' + marker + '; Secure; Path=/; SameSite=Strict' } })
    }
    if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(pathname)) return route.fulfill({ path: join(assets, pathname) })
    if (pathname === '/api/v1/auth/current-session') return route.fulfill({ json: session })
    if (pathname === base + 'runs/' + peer.run_id + '/events') return route.fulfill({ json: {
      graph: 'messages', graph_version_id: 'gv_01JCE8H63M86YBS2P0NN4R3JDM', graph_version_number: 2,
      ...envelope, items: [{ ...event, run_id: peer.run_id, attempt_id: null }],
    } })
    if (pathname === path + 'events') return route.fulfill({ json: {
      ...pin, ...envelope, items: [event.kind === 'node.failed' ? { ...event, reason: 'missing_message_id' } : event],
    } })

    requests.push(pathname + search)
    assert.equal(await request.headerValue('authorization'), null)
    assert((await request.headerValue('cookie'))?.includes('__Host-kora_session=synthetic'))
    assert.equal(request.method(), pathname === path + 'cancel' ? 'POST' : 'GET')
    if (pathname === path + 'inputs') return route.fulfill({ json: {
      ...pin, run_id: run, truncated: false, params: { messages: [{ id: 'M1' }, { id: 'M2' }] },
    } })
    if (pathname === path + 'artifacts') return catalog.list(route, search)
    if (pathname === base + 'artifacts/' + source.id) return catalog.read(route)
    if (pathname === base + 'artifacts/art_' + key(5)) return route.fulfill({ json: detail })
    if (pathname === base + 'artifacts/' + peer.id) return route.fulfill({ json: { ...detail, ...peer } })
    if (pathname === base + 'artifacts/' + peer.id + '/lineage') {
      const direction = new URLSearchParams(search).get('direction')
      return route.fulfill({ json: { ...envelope, artifact_id: peer.id, direction, items: [] } })
    }
    if (pathname === base + 'artifacts/' + source.id + '/lineage') return catalog.lineage(route, search)
    if (pathname === path + 'actions') {
      if (search === '?limit=100&cursor=older') {
        return route.fulfill({ json: { ...envelope, run_id: run, items: [{ ...item, approval_id: key(6) }] } })
      }
      return route.fulfill({ json: { ...envelope, run_id: run, ...actions } })
    }
    if (pathname === path + 'cancel-preview') return cancellation.preview(route, search)
    if (pathname === path + 'cancel') {
      assert.equal(await request.headerValue('x-csrf-token'), marker)
      assert.equal(await request.headerValue('content-type'), 'application/json')
      assert.deepEqual(request.postDataJSON(), { revision })
      return cancellation.apply(route)
    }
    diagnostics.add('unexpected', pathname)
    return route.abort()
  })

  await page.goto(url)
  await press(page, 'More')
  await button(page, 'Preview cancellation').waitFor()
  await page.evaluate(fontsReady)

  assert.equal(await button(page, 'Show run artifacts').count(), 0)

  capability = true
  return { catalog, cancellation, actions, requests, event, session }
}

async function checkLazySummary(page: Page, catalog: ArtifactCatalog, requests: readonly string[]) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const compare = button(page, 'Compare with run inputs')
  const row = dialog.getByRole('button', { name: /summary · StructuredOutput/u })
  catalog.items = [summary]
  catalog.showDetail({ ...summary, preview: { message_ids: ['M1'] } })

  await page.reload()
  await button(page, 'Show run artifacts').waitFor()

  assert.equal(requests.length, 0)

  await page.locator('.inspect-event').press('Enter')
  await page.locator('#event-inspector .step-actions p').waitFor()
  assert.equal(await page.locator('#event-inspector .step-actions p').innerText(),
    'A required ID is missing. For Merge, compare the IDs in the input named by coverage with the combined IDs from the other inputs.')
  assert.equal(await page.getByText(/Open an earlier summary/u).count(), 0)
  assert.equal(requests.length, 0)
  await press(page, 'Run artifacts')
  await row.waitFor()

  assert.equal(await page.locator('#event-inspector').count(), 0)
  assert.equal(requests.at(-1), path + 'artifacts?limit=100')

  await row.press('Enter')
  await compare.waitFor()

  assert.equal(await preview.innerText(), '{"message_ids":["M1"]}')
  assert(!requests.includes(path + 'inputs'))
}

async function checkInputComparison(page: Page, directory: string, requests: readonly string[]) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const compare = button(page, 'Compare with run inputs')
  const inputs = page.getByRole('region', { name: 'Run inputs JSON' })
  await page.setViewportSize({ width: 1500, height: 900 })

  await compare.press('Enter')
  await inputs.waitFor()

  const compared = page.locator('.input-comparison')
  const panes = () => compared.locator('pre').evaluateAll(elements => elements.map(element => {
    const { left, right, top, bottom } = element.getBoundingClientRect()
    return { left, right, top, bottom }
  }))
  const [left, right] = await panes()
  assert(left && right && left.right < right.left && left.top === right.top && right.bottom <= 900)
  assert.equal(await compared.getByRole('region', { name: 'JSON preview' }).innerText(), '{"message_ids":["M1"]}')
  assert.deepEqual(await compared.locator('mark').allTextContents(), ['M2'])
  assert.match(await inputs.innerText(), /M2/u)
  await checkKeyboardFocus(page.getByRole('heading', { name: 'Run inputs' }))
  assert(await page.getByRole('heading', { name: 'Run inputs' }).evaluate(heading => {
    const identity = heading.nextElementSibling?.getBoundingClientRect()
    return identity && heading.getBoundingClientRect().bottom + 5 < identity.top
  }))
  assert.equal(requests.at(-1), path + 'inputs')
  assert.equal(page.url(), url)
  await page.screenshot({ path: join(directory, 'compare-run-inputs.png') })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.emulateMedia({ colorScheme: 'dark' })

  const [above, below] = await panes()
  assert(above && below && above.bottom < below.top && above.right <= 360 && below.right <= 360)
  assert(await compared.evaluate(element => element.scrollWidth <= element.clientWidth))
  await page.screenshot({ path: join(directory, 'compare-run-inputs-mobile.png') })

  await press(page, 'Back to artifact')
  await compared.waitFor({ state: 'detached' })

  assert.equal(await inputs.count(), 0)
  await checkKeyboardFocus(compare)
  assert.equal(await preview.innerText(), '{"message_ids":["M1"]}')
  assert.equal(page.url(), url)

  await page.setViewportSize({ width: 1280, height: 900 })
  await page.emulateMedia({ colorScheme: 'light' })
  await compare.press('Enter')
  await inputs.waitFor()

  await escape(page)
  await compared.waitFor({ state: 'detached' })

  assert.equal(await inputs.count(), 0)
  await checkKeyboardFocus(compare)
  assert.equal(requests.filter(request => request === path + 'inputs').length, 2)
}

async function checkRedactedSummary(
  page: Page, catalog: ArtifactCatalog, requests: readonly string[], grants: { transcripts: boolean }[],
) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const compare = button(page, 'Compare with run inputs')
  const inputs = page.getByRole('region', { name: 'Run inputs JSON' })
  const compared = page.locator('.input-comparison')
  const grant = grants[0]
  assert(grant)

  await compare.press('Enter')
  await inputs.waitFor()
  catalog.showDetail({ ...summary, preview_redacted: true, preview_source: null })

  for (const transcripts of [false, true]) {
    grant.transcripts = transcripts

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await dialog.first().waitFor({ state: 'detached' })
    await press(page, 'Show run artifacts')
    const row = dialog.getByRole('button', { name: /summary · StructuredOutput/u })
    await row.waitFor()

    assert.equal(await dialog.getByRole('button', { name: 'Show run inputs' }).isVisible(), transcripts)

    await row.press('Enter')
    await dialog.getByText(/Preview redacted/u).waitFor()

    assert.equal(await compare.count(), 0)
    assert.equal(await compared.count(), 0)
    assert.equal(await button(page, 'Show run inputs').count(), 0)
    assert.equal(await inputs.count(), 0)
    assert.equal(await preview.count(), 0)
    assert.equal(requests.filter(request => request === path + 'inputs').length, 3)

    await press(page, '← Back')
    await row.waitFor()

    assert.equal(await dialog.getByRole('button', { name: 'Show run inputs' }).count(), 0)
  }
}

async function checkAttemptRedaction(page: Page, catalog: ArtifactCatalog, requests: readonly string[]) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const compare = button(page, 'Compare with run inputs')
  catalog.items = [source]
  catalog.showDetail({ preview_redacted: true, preview_source: null })

  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await dialog.waitFor({ state: 'detached' })
  await button(page, 'Show run inputs').waitFor()
  await page.locator('.inspect-event').press('Enter')
  await page.locator('.relation').press('Enter')
  await button(page, 'Run inputs').waitFor()

  await press(page, 'Show attempt artifacts')
  await output.press('Enter')
  await dialog.getByText(/Preview redacted/u).waitFor()
  await escape(page)
  await dialog.waitFor({ state: 'detached' })

  await checkKeyboardFocus(button(page, 'Show attempt artifacts'))
  assert.equal(await button(page, 'Run inputs').count(), 0)
  assert.equal(await page.getByText(/Open an earlier summary/u).count(), 0)

  await escape(page)
  await button(page, 'Show run artifacts').waitFor()

  assert.equal(await button(page, 'Show run inputs').count(), 0)

  catalog.showDetail({})
  await press(page, 'Show run artifacts')
  await output.press('Enter')
  await preview.waitFor()

  assert.equal(await compare.count(), 0)
  assert.equal(await dialog.getByRole('button', { name: 'Show run inputs' }).count(), 0)
  assert.equal(requests.filter(request => request === path + 'inputs').length, 3)

  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await dialog.waitFor({ state: 'detached' })
  await button(page, 'Show run inputs').waitFor()
  await page.locator('.inspect-event').press('Enter')
  await button(page, 'Run inputs').waitFor()
  await press(page, 'Run artifacts')
  await output.press('Enter')
  await preview.waitFor()
  await page.evaluate(fontsReady)

  assert(await compare.isVisible())
}

async function checkComparisonGuidance(page: Page, catalog: ArtifactCatalog, directory: string) {
  const dialog = page.locator('.inspection')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const compare = button(page, 'Compare with run inputs')
  const compared = page.locator('.input-comparison')
  const groups = [{ topic: 'billing', message_ids: ['M1'] }, { topic: 'delivery', message_ids: ['M5'] }]
  for (const [variant, preview] of [
    ['complete', { groups }],
    ['truncated inputs', { groups }],
    ['truncated preview', null],
    ['invalid ID', { message_ids: ['M1', 2] }],
    ['over limit', { message_ids: Array<string>(1001).fill('M5') }],
  ] as const) {
    catalog.showDetail({ preview_truncated: variant === 'truncated preview', preview })
    if (variant === 'truncated inputs') {
      await page.route(origin + path + 'inputs', route => route.fulfill({ json: {
        ...pin, run_id: run, truncated: true, params: null,
      } }), { times: 1 })
    }
    await page.reload()
    await press(page, 'Show run artifacts')
    await output.press('Enter')

    await compare.press('Enter')
    await compared.waitFor()
    await page.evaluate(fontsReady)

    const guide = compared.locator('.comparison-guide')
    if (variant === 'complete') {
      assert.deepEqual(await guide.locator('mark').allTextContents(), ['M5', 'M2'])
      assert.match(await guide.innerText(), /Only in artifact \(1\) M5/u)
      assert.match(await guide.innerText(), /Only in run inputs \(1\) M2/u)
      await page.setViewportSize({ width: 320, height: 568 })
      for (const colorScheme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme })
        assert(await compared.evaluate(element => element.scrollWidth <= element.clientWidth))
        await page.screenshot({ path: join(directory, 'compare-ids-' + colorScheme + '.png') })
      }
      await page.setViewportSize({ width: 1280, height: 900 })
    } else {
      assert.equal(await guide.locator('mark').count(), 0)
      assert.match(await guide.innerText(), /Compare the previews manually/u)
    }
  }
}

async function checkPublishedReport(page: Page, directory: string) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })

  await page.reload()
  await press(page, 'Show run artifacts')
  await output.waitFor()

  assert.equal(await output.getByText(source.node_path, { exact: true }).count(), 1)
  assert.equal(await output.getByTitle(source.node_instance_id).innerText(), 'Instance node_…' + source.node_instance_id.slice(-6))

  await appearance(page, directory, 'artifact-list')
  await output.press('Enter')
  await preview.waitFor()

  assert.equal(await preview.innerText(), 'null')
  assert.deepEqual(await dialog.locator('dl').first().locator('code').allTextContents(),
    [run, source.node_path, source.node_instance_id, source.attempt_id, source.worker_id])
  assert(await dialog.locator('h2').evaluate(element => element === document.activeElement))
  assert.deepEqual(await dialog.locator('dl').nth(1).locator('code').allTextContents(),
    [source.contract_digest, source.digest, source.payload_digest])
  await appearance(page, directory, 'artifact')
}

async function checkLineageNavigation(page: Page, directory: string) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const producer = dialog.getByRole('link', { name: 'Open run ' + peer.run_id })
  const switches = dialog.getByRole('group', { name: 'Switch inspection' })

  for (const direction of ['Upstream', 'Downstream']) {
    await press(page, direction)
    const row = dialog.getByRole('button', { name: /messages/u })
    await row.press('Enter')
    await dialog.locator('dd').getByText(peer.run_id).waitFor()

    assert.equal(await preview.innerText(), 'null')
    assert.equal(await dialog.getByText('Step', { exact: true }).count(), 0)
    assert.equal(await producer.getAttribute('href'), '/console/runs/default/' + peer.run_id)
    assert.equal(await switches.count(), 0)

    await press(page, 'Upstream')
    await dialog.getByText('No related artifacts on this page.').waitFor()

    assert.equal(await producer.getAttribute('href'), '/console/runs/default/' + peer.run_id)
    assert.equal(await switches.count(), 0)
    assert.equal(await dialog.getByText(/Check Run inputs/u).count(), 0)
    if (direction === 'Upstream') await appearance(page, directory, 'lineage-producer')

    await press(page, '← Back')
    await preview.waitFor()

    assert(await button(page, 'Upstream').evaluate(element => element === document.activeElement))
    await press(page, '← Back')
    await row.waitFor()

    assert.equal(await producer.count(), 0)
    assert(await switches.getByRole('button', { name: 'Show run inputs' }).isVisible())
    assert(await row.evaluate(element => element === document.activeElement))
    await press(page, '← Back')
    await preview.waitFor()
    assert(await button(page, direction).evaluate(element => element === document.activeElement))
  }
}

async function checkLineagePaging(page: Page, catalog: ArtifactCatalog) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  catalog.edgeCursor = 'later'
  await press(page, 'Upstream')
  await button(page, 'Next page').waitFor()
  catalog.edge = null
  catalog.edgeCursor = null

  await press(page, 'Next page')
  await dialog.getByText('No related artifacts on this page.').waitFor()

  assert.equal(await dialog.getByText(/Check Run inputs/u).count(), 0)
  assert(await button(page, 'First page').isVisible())
  await press(page, '← Back')
  await preview.waitFor()

  await press(page, 'Upstream')
  await dialog.getByText(/Check Run inputs/u).waitFor()

  assert.doesNotMatch(await dialog.getByRole('status').innerText(), /earlier summaries/u)

  await press(page, '← Back')
  await preview.waitFor()
}

async function checkProducerRun(page: Page, catalog: ArtifactCatalog) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const error = dialog.getByRole('alert')
  const producer = dialog.getByRole('link', { name: 'Open run ' + peer.run_id })
  catalog.edge = upstream

  await press(page, 'Upstream')
  await dialog.getByRole('button', { name: /messages/u }).press('Enter')
  await producer.waitFor()
  await page.evaluate(fontsReady)
  await producer.press('Enter')
  await page.getByRole('heading', { name: /Run history · messages/u }).waitFor()
  await button(page, 'Inspect version v2').waitFor()
  await page.getByRole('button', { name: 'Account and access, operator' }).waitFor()
  await page.evaluate(fontsReady)

  assert.equal(page.url(), peerUrl)
  assert.equal(await page.locator('.run-identity .run-id').getAttribute('title'), peer.run_id)
  assert.equal(await dialog.count(), 0)

  await page.goBack()
  await press(page, 'Show run artifacts')
  await output.press('Enter')
  await preview.waitFor()

  assert.equal(page.url(), url)
  assert.equal(await producer.count(), 0)

  catalog.edge = { ...upstream, consumed_artifact_version_id: source.id }
  await press(page, 'Upstream')
  await error.waitFor()

  assert.match(await error.innerText(), /CLT003/u)
  assert.equal(await dialog.getByText(peer.run_id).count(), 0)
  await escape(page)
  assert(await button(page, 'Show run artifacts').evaluate(element => element === document.activeElement))
}

async function checkUnavailablePreviews(page: Page, catalog: ArtifactCatalog) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  for (const [change, notice] of [
    [{ preview_redacted: true, preview_source: null }, 'Preview redacted'],
    [{ preview_source: null }, 'No preview was recorded'],
    [{ preview_source: null, type_name: 'AgentSession' }, 'Inline previews are not recorded for AgentSession artifacts'],
    [{ preview_truncated: true }, 'Preview truncated'],
    [{ run_id: peer.run_id }, 'CLT003'],
    [{ id: peer.id }, 'CLT003'],
    [{ node_path: 'private\npath' }, 'CLT003'],
    [{ node_path: undefined, preview_source: null }, 'No preview was recorded'],
    [{ unexpected: 'private' }, 'CLT003'],
    [{ preview_redacted: true, preview: 'private' }, 'CLT003'],
    [{ preview: 'x'.repeat(16384) }, 'CLT003'],
    [{ preview: JSON.parse('['.repeat(32) + '0' + ']'.repeat(32)) as unknown }, 'CLT003'],
  ] as const) {
    catalog.showDetail(change)

    await press(page, 'Show run artifacts')
    await output.press('Enter')
    await dialog.getByText(new RegExp(notice, 'u')).first().waitFor()

    assert.equal(await preview.count(), 0)
    assert.doesNotMatch(await dialog.innerText(), /private/u)
    await escape(page)
  }
}

async function checkWinnerReports(page: Page, catalog: ArtifactCatalog, directory: string) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const winner = { ...source, node_path: 'select_winner', output_name: 'winner' }
  const joined = { query: 'NEW_JOIN', bytes_read: 54, rows: 54, missing: 13, extra: 0, qualifies: false,
    baseline_bytes_read: 100, snapshot: 'c'.repeat(64), revision: 'a'.repeat(64) }
  const filtered = { ...joined, query: 'EARLIER_FILTER', revision, bytes_read: 72, rows: 67, missing: 0, qualifies: true }
  const selection = { candidates: [joined, filtered], winner: filtered }
  const comparison = dialog.getByRole('table', { name: 'Reported comparison' })
  const inspect = async (report: unknown) => {
    catalog.showDetail({ ...winner, preview: report })
    await press(page, 'Show run artifacts')
    await dialog.getByRole('button', { name: /winner · StructuredOutput/u }).press('Enter')
    await preview.waitFor()
  }
  catalog.items = [winner]

  await inspect(selection)

  assert.equal(await comparison.count(), 1)
  assert.deepEqual(await comparison.getByRole('columnheader').allTextContents(), ['Query', 'NEW_JOIN', 'EARLIER_FILTER'])
  assert.deepEqual(await comparison.getByRole('row', { name: /Qualifies/u }).getByRole('cell').allTextContents(), ['No', 'Yes'])
  assert.deepEqual(await comparison.getByRole('row', { name: /Missing rows/u }).getByRole('cell').allTextContents(), ['13', '0'])
  assert.deepEqual(await comparison.getByRole('row', { name: /Bytes read/u }).getByRole('cell').allTextContents(), ['54', '72'])
  assert.deepEqual(await comparison.getByRole('row', { name: /Selected/u }).getByRole('cell').allTextContents(), ['No', 'Yes'])
  assert.equal(await preview.textContent(), JSON.stringify(selection))
  await appearance(page, directory, 'selection')
  await escape(page)

  await inspect({ candidates: [joined, { ...filtered, qualifies: false, missing: 1 }], winner: null })

  assert.deepEqual(await comparison.getByRole('row', { name: /Selected/u }).getByRole('cell').allTextContents(), ['No', 'No'])
  await escape(page)

  for (const report of [
    { ...selection, candidates: [{ ...joined, missing: Number.MAX_SAFE_INTEGER + 1 }, filtered] },
    { ...selection, candidates: [{ ...joined, query: '<img>' }, filtered] },
    { ...selection, candidates: [{ ...joined, query: filtered.query }, filtered] },
    { ...selection, candidates: [{ ...joined, snapshot: revision }, filtered] },
    { ...selection, winner: { ...filtered, bytes_read: 71 } },
    { ...selection, candidates: [joined, filtered, filtered] },
  ]) {
    await inspect(report)

    assert.equal(await comparison.count(), 0)
    assert.equal(await preview.textContent(), JSON.stringify(report))
    assert.equal(await dialog.locator('img').count(), 0)
    await escape(page)
  }
}

async function checkInertPreview(page: Page, catalog: ArtifactCatalog) {
  const dialog = page.locator('.inspection')
  const preview = dialog.locator('pre[aria-label="JSON preview"]')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const raw = '['.repeat(31) + '9007199254740993,"<img>\u202e"' + ']'.repeat(31)
  catalog.read = route => route.fulfill({ contentType: 'application/json', body: JSON.stringify(detail).replace('"preview":null', '"preview":' + raw) })
  catalog.items = [source]

  await press(page, 'Show run artifacts')
  await output.press('Enter')
  await preview.waitFor()

  assert.match(await preview.innerText(), /9007199254740993,"<img>\\u202e"/u)
  assert.equal(await dialog.locator('img, a').count(), 0)
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await dialog.waitFor({ state: 'detached' })
  assert.equal(await preview.count(), 0)
}

async function checkInterruptedRead(page: Page, catalog: ArtifactCatalog) {
  const dialog = page.locator('.inspection')
  const error = dialog.getByRole('alert')
  const delays = new AbortController()
  const pending = page.waitForRequest(origin + base + 'artifacts/' + source.id)
  catalog.read = async route => {
    await once(delays.signal, 'abort')
    await route.fulfill({ json: { ...detail, preview: 'discarded' } })
  }
  catalog.items = Array.from({ length: 8 }, (_, i) => ({
    ...source, id: 'art_' + key(i), output_name: 'record-' + String(i),
  }))

  await press(page, 'Show run artifacts')
  const fifth = dialog.getByRole('button', { name: /record-5/u })
  await fifth.focus()
  const scroll = await dialog.locator('.inspection-body').evaluate(node => node.scrollTop)
  await fifth.press('Enter')
  await error.waitFor()
  await press(page, '← Back')
  await fifth.waitFor()

  assert(scroll > 0)
  assert(await fifth.evaluate(element => document.activeElement === element))
  assert.equal(await dialog.locator('.inspection-body').evaluate(node => node.scrollTop), scroll)
  const before = await dialog.boundingBox()
  await dialog.getByRole('button', { name: /record-1/u }).press('Enter')
  const held = await pending
  const stopped = page.waitForEvent('requestfailed', { predicate: request => request === held })
  await dialog.getByText('Loading…').waitFor()

  assert.deepEqual(await dialog.boundingBox(), before)
  await press(page, '← Back')
  await fifth.waitFor()
  delays.abort()
  assert.equal((await stopped).failure()?.errorText, 'net::ERR_ABORTED')
  assert.doesNotMatch(await dialog.innerText(), /discarded/u)
  await escape(page)
}

async function checkAttemptPaging(page: Page, catalog: ArtifactCatalog) {
  const dialog = page.locator('.inspection')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const error = dialog.getByRole('alert')
  catalog.items = [{ ...source, id: 'art_' + key(0), attempt_id: 'att_' + key(4) }]
  catalog.showDetail({ preview_redacted: true, preview_source: null })
  catalog.next = 'more'

  await button(page, 'Show run inputs').waitFor()
  await page.locator('.inspect-event').press('Enter')
  await page.locator('.relation').press('Enter')
  await press(page, 'Follow this attempt')
  await press(page, 'Show attempt artifacts')
  await dialog.getByText(/No artifacts for this attempt/u).waitFor()

  assert.equal(await output.count(), 0)
  await press(page, 'Next page')
  await error.waitFor()
  assert.match(await error.innerText(), /CLT003/u)
  await press(page, 'Retry from first page')
  await button(page, 'Next page').waitFor()
  catalog.next = null
  await press(page, 'Next page')
  await output.focus()

  await page.setViewportSize({ width: 375, height: 900 })
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => { resolve() })))

  assert(await output.evaluate(element => element === document.activeElement))
  assert.equal(await page.locator('#event-inspector:modal').count(), 0)

  await output.press('Enter')
  await dialog.getByText(/Preview redacted/u).waitFor()
  await escape(page)
  await page.locator('#event-inspector:modal').waitFor()

  assert(await button(page, 'Show attempt artifacts').evaluate(element => element === document.activeElement))

  await escape(page)
  await page.setViewportSize({ width: 1280, height: 900 })
  await button(page, 'Show run artifacts').waitFor()

  assert.equal(await button(page, 'Show run inputs').count(), 0)
}

async function checkDraftLinks(page: Page, actions: ActionPage, directory: string) {
  const dialog = page.locator('.inspection')
  const error = dialog.getByRole('alert')

  await press(page, 'Show external actions')
  const link = dialog.getByRole('link', { name: /draft PR #17/u })
  await link.waitFor()

  assert.equal(await link.getAttribute('href'), item.url)
  assert.equal(await link.getAttribute('rel'), 'noopener noreferrer')
  await appearance(page, directory, 'action')
  await escape(page)
  await page.evaluate(fontsReady)
  await page.reload()
  await press(page, 'Show external actions')
  await link.waitFor()
  assert.match(await dialog.innerText(), /Reconciled/u)

  const observed = { confirmed_draft: true, reason: 'draft_observed', number: 17, external_id: '42' }
  const unknown = { confirmed_draft: null, reason: null, number: null, external_id: null }
  actions.next_cursor = 'older'
  actions.items = [
    { status: 'created', ...observed },
    { status: 'observed', ...observed },
    { status: 'refused', ...unknown, confirmed_draft: false, reason: 'candidate_moved' },
    { status: 'unknown', ...unknown },
    { status: 'pending_dispatch', ...unknown },
  ].map((change, index) => ({ ...item, ...change, url: null, approval_id: key(index) }))

  await press(page, 'Refresh actions')
  await dialog.getByText(/Pending dispatch/u).waitFor()

  assert.equal(await dialog.getByRole('link').count(), 0)
  assert.equal(await dialog.getByText('No verified PR link available.').count(), 5)
  await press(page, 'Next page')
  await link.waitFor()

  assert.equal(await dialog.getByText(key(6)).count(), 1)
  actions.next_cursor = null
  actions.items = [item]
  await press(page, 'First page')
  await button(page, 'Refresh actions').waitFor()

  for (const change of [{ url: item.url + '?invalid' }, { number: 18 }, { observed_head_sha: '5'.repeat(40) }]) {
    actions.items = [{ ...item, ...change }]

    await press(page, 'Refresh actions')
    await error.waitFor()

    assert.equal(await dialog.getByRole('link').count(), 0)
    actions.items = [item]
    await press(page, 'Retry from first page')
    await link.waitFor()
  }
}

const noPublication = {
  bound_commit_sha: null, observed_head_sha: null, confirmed_draft: null, external_id: null, number: null, url: null,
}

function publicationExamples() {
  const reusedDraft = {
    ...personalDraft, node_instance_id: 'node_' + '4'.repeat(26), step: 'reuse_draft',
    status: 'reconciled', observed_head_sha: 'f'.repeat(40), deduplicated: true,
    publication_status: 'reused', reason: null, notification_status: 'none',
  }
  const reconciledDraft = {
    ...personalDraft, node_instance_id: 'node_' + '5'.repeat(26), step: 'reconcile_draft',
    status: 'reconciled', deduplicated: false, publication_status: 'reconciled',
    reason: 'reconciled_after_unknown', notification_status: 'none',
  }
  const skippedIssue = {
    ...personalIssue, node_instance_id: 'node_' + '6'.repeat(26), step: 'skip_issue',
    status: 'reconciled', dedup_key: 'project:issue/18', deduplicated: true,
    publication_status: 'skipped', notification_status: 'none', notification_detail: null,
  }
  const deliveredIssue = {
    ...personalIssue, node_instance_id: 'node_' + '7'.repeat(26), step: 'mention_issue',
    notification_status: 'delivered', notification_detail: '📬',
  }
  const refusedIssue = {
    ...personalIssue, node_instance_id: 'node_7' + '8'.repeat(25), step: 'refused_issue',
    status: 'refused', publication_status: 'failed', reason: 'label_not_found',
    ...noPublication,
  }
  return [teamDraft, personalDraft, personalIssue, reusedDraft, reconciledDraft, skippedIssue, deliveredIssue, refusedIssue]
}

async function checkPublications(page: Page, actions: ActionPage) {
  const dialog = page.locator('.inspection')
  actions.items = publicationExamples()
  const draft = dialog.getByRole('link', { name: 'Open draft PR #17', exact: true }).first()
  const issue = dialog.getByRole('link', { name: 'Open GitHub issue #18', exact: true }).first()

  await press(page, 'Refresh actions')
  await issue.waitFor()

  assert.equal(await draft.getAttribute('href'), personalDraft.url)
  assert.equal(await issue.getAttribute('href'), personalIssue.url)
  assert.equal(await issue.getAttribute('rel'), 'noopener noreferrer')
  assert.equal(await issue.getAttribute('referrerpolicy'), 'no-referrer')
  for (const [label, expected] of [
    ['Personal direct', 7], ['Bound commit', 3], ['Approved commit', 1], ['Observed head', 1], ['Informational message', 0],
  ] as const) {
    assert.equal(await dialog.getByText(label).count(), expected, label)
  }
  const teamRow = dialog.locator('.draft-list li', {
    has: page.getByRole('heading', { name: 'publish · github:project', exact: true }),
  })
  assert.equal(await teamRow.count(), 1)
  assert.equal(await teamRow.getByText(teamDraft.approval_id).count(), 1)
  assert.equal(await teamRow.getByText('Publication', { exact: true }).count(), 0)
  assert.equal(await teamRow.getByText('Mentions', { exact: true }).count(), 0)
  const createdDraftRow = dialog.locator('.draft-list li', { hasText: 'report@2.publish' })
  assert(await createdDraftRow.getByText('Created draft PR').isVisible())
  assert.equal(await createdDraftRow.getByText('Mentions', { exact: true }).count(), 0)
  const reusedDraftRow = dialog.locator('.draft-list li', { hasText: 'reuse_draft' })
  assert(await reusedDraftRow.getByText('Reconciled', { exact: true }).isVisible())
  assert(await reusedDraftRow.getByText('Reused existing draft PR').isVisible())
  assert(await dialog.getByText('Reconciled draft PR').isVisible())
  assert(await dialog.getByText('Skipped existing GitHub issue').isVisible())
  const failedIssueRow = dialog.locator('.draft-list li', { hasText: 'open_issue' })
  assert.equal(await failedIssueRow.locator('.run-state[data-shape="success"]').textContent(), 'Created GitHub issue')
  assert.equal(await failedIssueRow.locator('.run-state[data-shape="failure"]').textContent(), 'Comment unconfirmed')
  assert(await failedIssueRow.getByText(personalIssue.notification_detail).isVisible())
  const deliveredIssueRow = dialog.locator('.draft-list li', { hasText: 'mention_issue' })
  assert(await deliveredIssueRow.getByText('Comment confirmed', { exact: true }).isVisible())
  assert(await deliveredIssueRow.getByText('GitHub confirmed the mention comment. Recipient delivery is unknown.').isVisible())
  assert(await deliveredIssueRow.getByText('📬', { exact: true }).isVisible())
  const refusedIssueRow = dialog.locator('.draft-list li', {
    has: page.getByRole('heading', { name: 'refused_issue · github_issue:project', exact: true }),
  })
  assert.equal(await refusedIssueRow.count(), 1)
  assert.equal(await refusedIssueRow.getByText('Publication failed', { exact: true }).count(), 1)
  assert.equal(await refusedIssueRow.getByText('Comment unconfirmed', { exact: true }).count(), 1)
  assert.equal(await refusedIssueRow.getByText('GitHub did not confirm the mention comment.').count(), 1)
  assert.equal(await refusedIssueRow.getByText(/Publication remains confirmed/u).count(), 0)
  assert.equal(await dialog.getByText(/notification delivered/iu).count(), 0)
  assert.equal(await dialog.getByText(/No GitHub notification/iu).count(), 0)
  assert.equal(await dialog.getByText(/Check the destination before starting another run/u).count(), 0)

  await checkIssueLayout(page, dialog, failedIssueRow)
}

async function checkIssueLayout(page: Page, dialog: Locator, failedIssueRow: Locator) {
  const previousViewport = page.viewportSize()
  for (const width of [null, 375, 320]) {
    if (width !== null) await page.setViewportSize({ width, height: 812 })
    const stateBox = await failedIssueRow.locator('.draft-state').boundingBox()
    const linkBox = await failedIssueRow.getByRole('link').boundingBox()
    assert(stateBox && linkBox && linkBox.y - (stateBox.y + stateBox.height) > 0)
    const headingTops = await failedIssueRow.locator('h3').evaluate(element => {
      const code = element.querySelector('code')
      const text = element.lastChild
      if (!code || !text) return null
      const range = document.createRange()
      range.selectNodeContents(text)
      return { codeTop: code.getBoundingClientRect().top, textTop: range.getBoundingClientRect().top }
    })
    assert(headingTops && Math.abs(headingTops.codeTop - headingTops.textTop) < 4)
    for (const region of [dialog, dialog.locator('.inspection-body')]) {
      assert(await region.evaluate(element => element.scrollWidth <= element.clientWidth))
    }
  }
  if (previousViewport) await page.setViewportSize(previousViewport)
}

const uncertainGuidance = 'Check the destination before starting another run. Refreshing this panel only reads Kora’s saved records.'

async function checkUncertainPublication(page: Page, actions: ActionPage) {
  const dialog = page.locator('.inspection')
  actions.items = [{
    ...personalIssue, ...noPublication, node_instance_id: 'node_7' + '9'.repeat(25), step: 'uncertain_issue',
    status: 'unknown', publication_status: 'uncertain', reason: 'publication_uncertain',
    notification_status: 'none', notification_detail: null,
  }]

  await press(page, 'Refresh actions')
  const uncertainRow = dialog.locator('.draft-list li', {
    has: page.getByRole('heading', { name: 'uncertain_issue · github_issue:project', exact: true }),
  })
  await uncertainRow.waitFor()

  assert.equal(await uncertainRow.getByText('Unknown outcome', { exact: true }).count(), 1)
  assert.equal(await uncertainRow.locator('.run-state[data-shape="unknown"]').textContent(), 'Publication uncertain')
  assert.equal(await uncertainRow.getByText('publication_uncertain', { exact: true }).count(), 1)
  assert.equal(await uncertainRow.getByText(uncertainGuidance, { exact: true }).count(), 1)
  assert.equal(await uncertainRow.getByRole('link').count(), 0)
  assert.equal(await uncertainRow.getByText('Mentions', { exact: true }).count(), 0)
}

async function checkDryRunReceipts(page: Page, actions: ActionPage) {
  const dialog = page.locator('.inspection')
  const error = dialog.getByRole('alert')
  const receipt = {
    action_kind: 'dry_run', dry_run: true, run_id: run, node_instance_id: source.node_instance_id,
    step: 'store_catalog', destination: 'confluence:warehouse', status: 'reconciled', intent_digest: 'f'.repeat(64),
    approval_id: null, bound_commit_sha: null, confirmed_draft: null, external_id: null, number: null, url: null,
  }
  actions.items = [receipt]

  await press(page, 'Refresh actions')
  await dialog.getByText('Dry run · Reconciled').waitFor()

  assert.equal(await dialog.getByRole('heading', { level: 3 }).textContent(), 'store_catalog · confluence:warehouse')
  assert.equal(await dialog.getByText(receipt.intent_digest).count(), 1)
  assert.equal(await dialog.getByText('No external request was sent.').count(), 1)
  assert.equal(await dialog.getByText(uncertainGuidance, { exact: true }).count(), 0)
  assert.equal(await dialog.getByRole('link').count(), 0)
  for (const change of [{ dry_run: false }, { run_id: peer.run_id }, { url: item.url },
    { intent_digest: 'bad' }, { status: 'pending_dispatch' }, { observed_at: at }]) {
    actions.items = [{ ...receipt, ...change }]

    await press(page, 'Refresh actions')
    await error.waitFor()

    assert.match(await error.innerText(), /CLT003/u)
    assert.equal(await dialog.getByRole('link').count(), 0)
    assert.equal(await dialog.getByText(receipt.intent_digest).count(), 0)
    actions.items = [receipt]
    await press(page, 'Retry from first page')
    await dialog.getByText('Dry run · Reconciled').waitFor()
  }
  actions.items = []

  await press(page, 'Refresh actions')
  await dialog.getByText('No external actions recorded on this page.').waitFor()

  assert.equal(await dialog.getByText(receipt.intent_digest).count(), 0)
  await escape(page)
  if (await button(page, 'More').getAttribute('aria-expanded') === 'true') await escape(page)
}

async function checkCancellationPreview(
  page: Page, cancellation: Cancellation, requests: readonly string[], directory: string,
) {
  const dialog = page.locator('.inspection')
  const error = dialog.getByRole('alert')
  cancellation.state = 'inconsistent'

  await press(page, 'Preview cancellation')
  await error.waitFor()

  assert.match(await error.innerText(), /CLT003/u)
  assert.equal(await button(page, 'Confirm run cancellation').count(), 0)
  cancellation.state = 'ready'
  await press(page, 'Preview again')
  await dialog.getByText(revision).waitFor()
  assert(await dialog.getByText('weekly_report', { exact: true }).isVisible())
  await appearance(page, directory, 'cancellation')
  cancellation.state = 'stale'

  await press(page, 'Next page')
  await error.waitFor()

  assert.match(await error.innerText(), /run changed.*req_stale/u)
  assert.equal(await error.evaluate(element => getComputedStyle(element).color), 'rgb(255, 145, 152)')
  assert.match(await error.innerText(), /run changed or can no longer be cancelled\. Choose Preview again and review the refreshed counts and IDs/u)
  assert.equal(await button(page, 'Confirm run cancellation').count(), 0)
  cancellation.state = 'ready'
  await press(page, 'Preview again')
  await press(page, 'Next page')
  await dialog.getByText(source.attempt_id).waitFor()

  assert.deepEqual(await dialog.locator('dd').allTextContents(), ['50', '1', '2'])
  assert.equal(requests.filter(request => request === path + 'cancel').length, 0)
  await press(page, 'Confirm run cancellation')
  await error.waitFor()
  assert.match(await error.innerText(), /run changed or can no longer be cancelled\. Choose Preview again/u)
  assert.equal(await button(page, 'Confirm run cancellation').count(), 0)
}

async function checkCancellationReceipts(page: Page, cancellation: Cancellation, requests: readonly string[]) {
  const dialog = page.locator('.inspection')
  const error = dialog.getByRole('alert')
  const confirmAgain = async () => {
    await press(page, 'Preview again')
    await press(page, 'Confirm run cancellation')
  }

  cancellation.apply = route => route.fulfill({ status: 403, contentType: 'application/json', body: 'private' })

  await confirmAgain()
  await error.waitFor()

  assert.match(await error.innerText(), /Access denied/u)
  assert.equal(await page.locator('.history-list').count(), 1)

  cancellation.apply = route => route.fulfill({ json: { run_id: run, status: 'cancelled', outstanding_attempts: 2 } })

  await confirmAgain()
  await error.waitFor()

  assert.match(await error.innerText(), /could not be confirmed/u)
  assert.equal(await button(page, 'Confirm run cancellation').count(), 0)

  cancellation.apply = route => route.fulfill({ json: { run_id: run, status: 'cancellation_requested', outstanding_attempts: 2 } })

  await confirmAgain()
  await dialog.getByText('Cancellation requested').waitFor()

  assert.match(await dialog.innerText(), /unconfirmed/u)
  assert.equal(requests.filter(request => request === path + 'cancel').length, 4)
  const history = page.waitForRequest(origin + path + 'events?limit=20')
  await press(page, 'Close and refresh')
  await history
  await press(page, 'Preview cancellation')
  await dialog.getByText(revision).waitFor()

  cancellation.state = 'cancelled'
  await press(page, 'Refresh preview')
  await dialog.getByText('No attempts remain outstanding.').waitFor()
  assert.doesNotMatch(await dialog.innerText(), /Cleanup confirmed/u)
  assert.equal(await button(page, 'Confirm run cancellation').count(), 0)

  cancellation.state = 'restricted'
  await press(page, 'Refresh preview')
  await error.waitFor()
  assert.match(await error.innerText(), /Access denied.*req_synthetic/u)
  assert.equal(await page.locator('.history-list').count(), 1)
  await escape(page)
}

async function checkListLimitAndSignOut(page: Page, catalog: ArtifactCatalog, requests: readonly string[]) {
  const dialog = page.locator('.inspection')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const error = dialog.getByRole('alert')
  catalog.items = [source]
  catalog.tooLarge = true

  await press(page, 'Show run artifacts')
  await error.waitFor()

  assert.match(await error.innerText(), new RegExp(key(7), 'u'))
  assert.doesNotMatch(await error.innerText(), /private|req_/u)
  await press(page, 'Try 10 per page')
  await output.waitFor()

  assert.equal(requests.at(-1), path + 'artifacts?limit=10')
  catalog.read = route => route.fulfill({ status: 401, contentType: 'application/json', body: 'private' })
  await output.press('Enter')
  await page.getByText(/Sign in to view/u).waitFor()
  await page.evaluate(fontsReady)

  assert.equal(await page.locator('.history-list, dialog').count(), 0)
}

async function checkInterruptedCancellation(page: Page, cancellation: Cancellation, requests: readonly string[]) {
  await page.reload()
  cancellation.state = 'ready'
  const dialog = page.locator('.inspection')
  const notice = page.getByText(/Cancellation delivery is unknown/u)
  const confirm = button(page, 'Confirm run cancellation')
  const alternative = button(page, 'Show external actions')
  for (const interruption of ['escape', 'focus']) {
    const release = new AbortController()
    const replied = new AbortController()
    cancellation.apply = async route => {
      await once(release.signal, 'abort')
      await route.fulfill({ json: { run_id: run, status: 'cancelled', outstanding_attempts: 0 } })
      replied.abort()
    }
    const posts = requests.filter(request => request === path + 'cancel').length
    await press(page, 'Preview cancellation')
    await confirm.waitFor()
    const pending = page.waitForRequest(origin + path + 'cancel')

    await confirm.evaluate(element => {
      if (!(element instanceof HTMLButtonElement)) throw new Error('Expected a confirmation button')
      element.click()
      element.click()
    })
    const request = await pending
    const aborted = page.waitForEvent('requestfailed', { predicate: candidate => candidate === request })
    await dialog.getByText('Requesting cancellation…').waitFor()
    if (interruption === 'escape') {
      await escape(page)
      await escape(page)
    } else {
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    }
    await dialog.waitFor({ state: 'detached' })
    await notice.waitFor()
    await alternative.focus()
    const settled = once(replied.signal, 'abort')
    release.abort()
    await settled

    assert.equal((await aborted).failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(requests.filter(request => request === path + 'cancel').length, posts + 1)
    assert.equal(await dialog.count(), 0)
    assert(await alternative.evaluate(element => document.activeElement === element))
    assert(await notice.isVisible())
  }

  cancellation.apply = route => route.fulfill({ status: 401, contentType: 'application/json', body: 'private' })
  await press(page, 'Preview cancellation')
  await confirm.waitFor()
  assert.equal(await notice.count(), 0)

  await confirm.press('Enter')
  await page.getByText(/Sign in to view/u).waitFor()
  await page.evaluate(fontsReady)

  assert.equal(await page.locator('.history-list, dialog').count(), 0)
}

async function checkMobileComparison(page: Page, catalog: ArtifactCatalog) {
  const dialog = page.locator('.inspection')
  const output = dialog.getByRole('button', { name: /weekly_report · StructuredOutput/u })
  const compare = button(page, 'Compare with run inputs')
  const inputs = page.getByRole('region', { name: 'Run inputs JSON' })
  const compared = page.locator('.input-comparison')
  catalog.tooLarge = false
  catalog.showDetail({ preview: { message_ids: ['M1'] } })
  const success = { ...runEvent, kind: 'node.succeeded' }
  const finished = { ...runEvent, kind: 'run.succeeded', id: 'event_' + key(2), node_path: null, node_instance_id: null, attempt_id: null }
  await page.route(origin + path + 'events?**', route => route.fulfill({ json: { ...pin, ...envelope, items: [finished, success] } }))
  await page.route(origin + path + 'result', route => route.fulfill({ json: {
    run_id: run, attempt_id: source.attempt_id, node_path: runEvent.node_path, graph_version_id: pin.graph_version_id,
    status: 'succeeded', output: { message_ids: ['M1'] }, usage: [],
    usage_coverage: { version: 1, completeness: 'unavailable', observation_id: null, observation_sequence: null,
      observed_at: null, attribution_gap: false, observation_gap: false },
  } }))
  await page.setViewportSize({ width: 390, height: 844 })

  await page.reload()
  await press(page, 'Show run artifacts')
  await output.press('Enter')
  await compare.press('Enter')
  await inputs.waitFor()

  assert.equal(await compared.locator('mark').innerText(), 'M2')
  await escape(page)
  await compared.waitFor({ state: 'detached' })
  await escape(page)
  await dialog.waitFor({ state: 'detached' })
  await page.locator('.inspect-event').press('Enter')
  await page.locator('.relation').press('Enter')

  await compare.press('Enter')
  await output.press('Enter')
  await inputs.waitFor()

  assert.equal(await compared.locator('mark').innerText(), 'M2')
  assert(await compared.evaluate(element => element.scrollWidth <= element.clientWidth))
  await escape(page)
  await compared.waitFor({ state: 'detached' })
  await checkKeyboardFocus(compare)
  await press(page, 'Show attempt artifacts')
  await output.press('Enter')
  await dialog.getByRole('button', { name: 'Compare with run inputs' }).press('Enter')
  await inputs.waitFor()

  assert.equal(await compared.locator('mark').innerText(), 'M2')
}

async function checkFailedRunQuotes(page: Page, catalog: ArtifactCatalog, directory: string) {
  const second = { ...source, id: 'art_' + key(5), output_name: 'decision' }
  catalog.items = [source, second]
  const event = { ...runEvent, kind: 'node.failed' }
  const failed = { ...event, id: 'event_' + key(2), kind: 'run.failed', node_path: null, node_instance_id: null, attempt_id: null }
  await page.route(origin + path + 'events?**', route => route.fulfill({ json: { ...pin, ...envelope, items: [failed, event] } }))

  await page.reload()
  await checkQuoteComparison(page, directory, origin + base, pin, detail, second)
}

export async function runArtifactChecks(browser: Browser, directory: string) {
  const diagnostics = new Diagnostics()
  const context = await contextFor(browser, origin, diagnostics)
  try {
    const page = await context.newPage()
    const { catalog, cancellation, actions, requests, event, session } = await openWithoutArtifacts(page, diagnostics)
    event.kind = 'node.failed'

    await checkLazySummary(page, catalog, requests)
    await checkInputComparison(page, directory, requests)
    await checkRedactedSummary(page, catalog, requests, session.items)
    await checkAttemptRedaction(page, catalog, requests)
    await checkComparisonGuidance(page, catalog, directory)

    catalog.showDetail({})
    event.kind = 'node.started'
    await checkPublishedReport(page, directory)
    await checkLineageNavigation(page, directory)
    await checkLineagePaging(page, catalog)
    await checkProducerRun(page, catalog)
    await checkUnavailablePreviews(page, catalog)
    await checkWinnerReports(page, catalog, directory)
    await checkInertPreview(page, catalog)
    await checkInterruptedRead(page, catalog)

    assert.deepEqual(diagnostics.events.map(event => event.kind), ['requestfailed'])

    await checkAttemptPaging(page, catalog)
    await checkDraftLinks(page, actions, directory)
    await checkPublications(page, actions)
    await checkUncertainPublication(page, actions)
    await checkDryRunReceipts(page, actions)

    assert.deepEqual(diagnostics.events.map(event => event.kind), ['requestfailed'])

    await checkCancellationPreview(page, cancellation, requests, directory)
    await checkCancellationReceipts(page, cancellation, requests)
    await checkListLimitAndSignOut(page, catalog, requests)

    const statuses = ['409', '409', '403', '403', '409', '401']
    assert.deepEqual(diagnostics.events.map(event => event.kind),
      ['requestfailed', ...statuses.flatMap(() => ['http', 'console'])])
    assert.deepEqual(diagnostics.events.filter(event => event.kind === 'http').map(event => event.detail), statuses)

    await checkInterruptedCancellation(page, cancellation, requests)

    assert.deepEqual(diagnostics.events.slice(1 + statuses.length * 2).map(event => event.kind),
      ['requestfailed', 'requestfailed', 'http', 'console'])

    const beforeSuccess = diagnostics.events.length
    await checkMobileComparison(page, catalog)

    assert.deepEqual(diagnostics.events.slice(beforeSuccess), [])
    await page.setViewportSize({ width: 1280, height: 900 })

    const beforeQuotes = diagnostics.events.length
    event.kind = 'node.failed'
    await checkFailedRunQuotes(page, catalog, directory)

    assert.deepEqual(diagnostics.events.slice(beforeQuotes).map(event => event.kind), ['http', 'console'])
    assert.equal(diagnostics.events[beforeQuotes]?.detail, '403')

    const priorEvents = diagnostics.events.length

    await checkActiveArtifacts(page)

    assert.deepEqual(diagnostics.events.slice(priorEvents), [])
  } finally {
    await context.close()
  }
}

import assert from 'node:assert/strict'
import { once } from 'node:events'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { Locator, Page, Route } from 'playwright'
import { webRoot } from './build.ts'
import { Ownership, checkCleanup } from './ownership.ts'
import { checkKeyboardFocus, checkNativeSelect, contextFor, Diagnostics } from './page.ts'
import { chooseRun } from './session-run.ts'
import { events, saved } from './run-result.ts'

export const origin = 'https://127.0.0.1:44443'
export const session = origin + '/console/session'
export const root = '/console/api/v1/namespaces/default/'
export const csrf = 'b'.repeat(64)
const observed = '2026-12-16T09:00:00.123456Z'
const run = {
  run_id: saved.run_id, graph: 'orders', graph_version_id: saved.graph_version_id,
  target_key: 'warehouse:orders/eu', status: 'running', initiator: { kind: 'user', owner: 'elena' },
  graph_account_id: saved.attempt_id.slice(4), graph_account_revision: 3, created_at: observed, started_at: observed, finished_at: null,
}
const previous = { ...run, graph_version_id: 'gv_' + '0'.repeat(26), initiator: null, graph_account_id: null,
  graph_account_revision: null, run_id: 'run_' + '0'.repeat(26), status: 'failed' }
const account = { owner: 'reviewer', approve: false, platform: false, observed_at: observed,
  next_cursor: null, items: [{ name: 'default', transcripts: true }] }

export async function journey(marker: string, check: (page: Page, diagnostics: Diagnostics) => Promise<void>, personal = false, topology = false, artifacts = false) {
  const assets = join(webRoot, '../src/kora/api/static')
  const html = (await readFile(join(assets, 'index.html'), 'utf8')).replace('</head>',
    (artifacts ? '<meta name="kora-artifacts" content="enabled" />' : '') +
    (topology ? '<meta name="kora-topology" content="enabled" />' : '') +
    '<meta name="kora-auth-mode" content="' + (personal ? 'local' : 'oidc') + '" /><meta name="kora-bound-inbox" content="' + marker + '" /></head>')
  const owner = new Ownership()
  owner.origin = origin
  const diagnostics = new Diagnostics()
  try {
    const context = await contextFor(await owner.startBrowser(), origin, diagnostics)
    const page = await context.newPage()
    await context.addCookies([{ url: origin, name: '__Host-kora_csrf', value: csrf, secure: true, sameSite: 'Strict' }])
    await context.addInitScript(() => {
      const fetch = window.fetch.bind(window)
      window.fetch = (input, init) => {
        const req = new Request(input, init)
        if (req.url.startsWith(location.origin + '/console/api/v1/') && (req.cache !== 'no-store'
          || req.credentials !== 'same-origin' || req.mode !== 'same-origin' || req.redirect !== 'error')) {
          throw new Error('Invalid console request policy')
        }
        return fetch(input, init)
      }
    })
    await context.route(origin + '/**', async (route, request) => {
      const path = new URL(request.url()).pathname
      assert.equal(await request.headerValue('authorization'), null)
      if (path === '/console/session' || path.startsWith('/console/runs/')) {
        await route.fulfill({ body: html, contentType: 'text/html' })
      } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(path)) {
        await route.fulfill({ path: join(assets, path) })
      } else if (path === '/api/v1/auth/current-session') {
        await route.fulfill({ json: account })
      } else if (!personal && request.url() === origin + root + 'runs/' + saved.run_id + '/patches') {
        assert.equal(request.method(), 'GET')
        await route.fulfill({ json: { namespace: 'default', run_id: saved.run_id, items: [], chunk: null } })
      } else if (path === root + 'runs/' + saved.run_id + '/events') {
        await route.fulfill({ json: events(saved.run_id, false) })
      } else {
        diagnostics.add('unexpected', path)
        await route.abort()
      }
    })
    await check(page, diagnostics)
    await context.close()
  } finally {
    checkCleanup(await owner.close())
  }
}

export async function withPatchListing(page: Page, action: () => Promise<unknown>): Promise<void> {
  const patches = origin + root + 'runs/' + saved.run_id + '/patches'
  await Promise.all([
    page.waitForEvent('requestfinished', request => request.url() === patches),
    action(),
  ])
}

export async function appearance(page: Page, output: string, name: string) {
  await page.evaluate(async () => { await document.fonts.ready })
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    for (const width of [1280, 768, 375, 320]) {
      await page.setViewportSize({ width, height: 900 })

      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      await page.screenshot({ path: join(output, `${name}-${colorScheme}-${String(width)}.png`), fullPage: true })
    }
  }
}

export async function checkRecheck(page: Page, loaded: Locator, toolbar: Locator, replaced: Locator) {
  for (const control of [toolbar, replaced, null]) {
    if (control) await control.focus()
    else await page.evaluate(() => {
      if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
    })
    const offset = await page.evaluate(() => {
      window.scrollTo(0, document.documentElement.scrollHeight - innerHeight - 30)
      return window.scrollY
    })

    const during = await loaded.evaluate(element => {
      const active = document.activeElement
      window.dispatchEvent(new Event('focus'))
      return { hidden: !element.isConnected, keptFocus: active === document.activeElement }
    })
    await loaded.waitFor()

    assert(offset > 0)
    assert(during.hidden)
    if (control !== replaced) assert(during.keptFocus)
    if (control) assert(await control.evaluate(element => element === document.activeElement))
    else assert(await page.evaluate(() => document.activeElement === document.body))
    assert.equal(await page.evaluate(() => window.scrollY), offset)
  }
}

async function keepLaunchDraft(page: Page) {
  const editor = page.getByRole('textbox', { name: 'Parameters as a JSON object' })
  await editor.fill('{"ticket":42}')
  const prompt = page.waitForEvent('dialog')

  await page.evaluate(() => { history.back() })
  const dialog = await prompt
  await dialog.dismiss()

  assert.equal(dialog.message(), 'Discard unsaved parameter values?')
  assert.equal(page.url(), session)
  assert.equal(await editor.inputValue(), '{"ticket":42}')
}

async function returnFromLaunch() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const open = page.locator('[data-run]')
    const sessionUrl = origin + '/api/v1/auth/current-session?limit=100'
    async function navigate(action: () => Promise<unknown>) {
      await Promise.all([
        page.waitForEvent('requestfinished', request => request.url() === sessionUrl),
        action(),
      ])
    }
    const queries: URLSearchParams[] = []
    const failed = { ...run, graph: 'report', status: 'failed', finished_at: observed }
    await page.route(origin + root + 'runs?**', (route, request) => {
      queries.push(new URL(request.url()).searchParams)
      return route.fulfill({ json: { items: [failed], next_cursor: null, observed_at: observed } })
    })
    await page.route(origin + root + 'launchable-graphs/report', route => route.fulfill({
      headers: { 'X-Kora-Start': 'request' },
      json: { graph: failed.graph, graph_version_id: failed.graph_version_id, number: 1, params_schema: {} },
    }))
    await navigate(() => page.goto(session))
    await navigate(() => button('Runs').press('Enter'))
    await open.waitFor()

    assert(await page.locator('.runs-caption time').isVisible())
    await page.getByLabel('Graph', { exact: true }).first().fill(failed.graph)
    await page.getByLabel('Status', { exact: true }).selectOption('failed')
    await button('Apply filters').press('Enter')
    await open.waitFor()

    for (const action of ['reload', 'draft', 'empty', 'back']) {
      await navigate(() => open.press('Enter'))
      await button('New run on default').waitFor()
      if (action === 'reload') {
        await navigate(() => page.reload())
      } else {
        await navigate(() => button('New run on default').press('Enter'))
        await button('Start run').waitFor()
        if (action === 'draft') {
          await keepLaunchDraft(page)
          page.once('dialog', dialog => dialog.accept())
        }
        await navigate(() => page.goBack())
      }
      await button('New run on default').waitFor()

      assert.equal(page.url(), origin + '/console/runs/default/' + failed.run_id)
      assert(await button('Back to runs').isVisible())
      if (action === 'back') await navigate(() => page.goBack())
      else await navigate(() => button('Back to runs').press('Enter'))
      await open.waitFor()

      assert.equal(page.url(), session)
      assert.equal(await open.getAttribute('aria-current'), 'true')
      assert(await open.evaluate(element => element === document.activeElement))
      assert.deepEqual(Object.fromEntries(queries.at(-1) ?? []), { limit: '50', graph: failed.graph, status: 'failed' })
    }
    assert.equal(queries.length, 6)
    diagnostics.check()
  })
}

export async function runListChecks(output: string) {
  for (const [timezoneId, since, until, local] of [
    ['UTC', '2026-12-16T19:55:12', '2026-12-16T19:55:13', []],
    ['Europe/Moscow', '2026-12-16T20:59:59', '2026-12-16T21:00',
      ['16 Dec 2026, 23:59:59 GMT+3', '17 Dec 2026, 00:00:00 GMT+3']],
    ['America/New_York', '2026-11-01T05:30', '2026-11-01T06:30',
      ['01 Nov 2026, 01:30:00 GMT-4', '01 Nov 2026, 01:30:00 GMT-5']],
  ] as const) {
    await journey('disabled', async (page, diagnostics) => {
      const devtools = await page.context().newCDPSession(page)
      await devtools.send('Emulation.setTimezoneOverride', { timezoneId })
      const button = (name: string) => page.getByRole('button', { name, exact: true })
      const summary = page.locator('.active-filters')
      const created_at = new Date(since + 'Z').toISOString().replace('Z', '000Z')
      await page.setViewportSize({ width: 320, height: 844 })
      await page.route(origin + root + 'runs?**', route => route.fulfill({
        json: { items: [{ ...run, created_at }], next_cursor: null, observed_at: observed },
      }))
      await page.goto(session)
      await button('Runs').click()
      await button('Filters').click()
      await page.getByLabel('From (UTC)').fill(since)
      await page.getByLabel('Before (UTC)').fill(until)

      await button('Apply filters').click()
      await page.locator('[data-run]').waitFor()
      await page.evaluate(async () => { await document.fonts.ready })

      assert.equal(await button('Filters (2)').getAttribute('aria-expanded'), 'false')
      const bounds = summary.locator('.filter-bounds > span')
      assert.deepEqual(await bounds.allInnerTexts(), [
        'From ' + since.replace('T', ' ') + ' UTC' + (local[0] ? '\nLocal ' + local[0] : ''),
        'Before ' + until.replace('T', ' ') + ' UTC' + (local[1] ? '\nLocal ' + local[1] : ''),
      ])
      assert(await bounds.evaluateAll((elements, lines) => elements.every(element =>
        element.clientHeight <= lines * parseFloat(getComputedStyle(element).lineHeight)), local.length ? 2 : 1))
      assert.deepEqual(await summary.locator('time').allTextContents(), local)
      const created = await page.locator('.run-created time').innerText()
      if (timezoneId === 'UTC') assert.match(created, /^16 Dec 2026, 19:55:12 GMT(?:\+0)?$/u)
      else assert.equal(created, local[0])
      assert(await summary.evaluate(element => element.scrollWidth <= element.clientWidth && document.documentElement.scrollWidth <= innerWidth))
      diagnostics.check()
    })
  }

  await returnFromLaunch()
  await journey('disabled', async (page, diagnostics) => {
    const similar = { ...run, run_id: 'run_' + '0'.repeat(19) + 'Z' + run.run_id.slice(-6) }
    const items = [run, similar]
    await page.route(origin + root + 'runs?**', route => route.fulfill({ json: { items, next_cursor: null, observed_at: observed } }))
    await page.goto(session)
    await page.getByRole('button', { name: 'Runs', exact: true }).press('Enter')
    await page.locator('[data-run]').first().waitFor()

    assert.deepEqual(await page.locator('[data-run] code').allTextContents(), items.map(item => 'run_…' + item.run_id.slice(-7)))
    assert.equal(await page.locator('.run-list li details').count(), 0)
    assert(await page.getByTitle(similar.run_id).isVisible())
    await page.getByTitle(run.run_id).click()
    await page.evaluate(() => {
      Object.defineProperty(navigator, 'clipboard', { value: {
        writeText: (value: string) => { document.body.dataset.copy = value; return Promise.resolve() },
      } })
    })
    await page.getByRole('button', { name: 'Copy run ID' }).press('Enter')

    assert.equal(await page.locator('body').getAttribute('data-copy'), run.run_id)
    diagnostics.check()
  })
  await journey('disabled', async (page, diagnostics) => {
    const newer = Array.from({ length: 10 }, (_, i) => ({ ...run, run_id: 'run_2' + '0'.repeat(24) + String(9 - i) }))
    const recheck = () => page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    const selected = page.locator('[data-run="' + run.run_id + '"]')
    const first = page.locator('[data-run]').first()
    const opener = page.getByRole('button', { name: 'Open run by ID', exact: true })
    const release = new AbortController()
    let held = false
    let items = [run]
    await page.route(origin + root + 'runs?**', async route => {
      if (held && !release.signal.aborted) await once(release.signal, 'abort')
      await route.fulfill({ json: { items, next_cursor: null, observed_at: observed } })
    })
    await page.setViewportSize({ width: 320, height: 480 })
    await page.goto(session)
    await page.getByRole('button', { name: 'Runs', exact: true }).press('Enter')
    await selected.waitFor()
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(selected)

    items = [...newer, run]
    await recheck()
    await selected.waitFor()

    await checkKeyboardFocus(selected)

    await page.evaluate(() => { window.scrollTo(0, 0) })
    await recheck()
    await selected.waitFor()

    assert.equal(await page.evaluate(() => window.scrollY), 0)
    assert(await selected.evaluate(element => element === document.activeElement))
    await page.keyboard.press('Tab')
    await page.keyboard.press('Shift+Tab')
    await checkKeyboardFocus(selected)

    items = newer
    await recheck()
    await first.waitFor()

    await checkKeyboardFocus(page.getByRole('heading', { name: 'Runs', level: 2 }))
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(first)
    held = true

    try {
      await recheck()
      await page.keyboard.press('Shift+Tab')
      await checkKeyboardFocus(opener)
    } finally {
      release.abort()
    }
    await first.waitFor()

    await checkKeyboardFocus(opener)
    diagnostics.check()
  })

  await journey('disabled', async (page, diagnostics) => {
    const refresh = page.getByRole('button', { name: 'Refresh access' })
    const names = page.getByRole('heading', { name: 'Namespaces' })
    let reads = 0
    await page.route(origin + '/api/v1/auth/current-session**', route =>
      route.fulfill({ json: reads++ === 0 ? { ...account, items: [] } : account }))
    await page.setViewportSize({ width: 320, height: 740 })

    await page.goto(session)
    await page.getByText('No namespaces available.').waitFor()

    assert(await page.getByText(/Viewer access/u).isVisible())
    assert.equal(await page.getByRole('button', { name: 'Runs' }).count(), 0)
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))

    await refresh.press('Enter')
    await page.getByRole('button', { name: 'Runs' }).waitFor()

    assert.equal(reads, 2)
    assert.equal(await refresh.count(), 0)
    assert(await names.evaluate(el => el === document.activeElement))

    const dark = page.getByRole('radio', { name: 'Dark' })
    const system = page.getByRole('radio', { name: 'System' })

    await system.press('ArrowLeft')

    assert(await dark.isChecked())
    assert(await dark.evaluate(el => el.matches(':focus-visible') && getComputedStyle(el).outlineStyle !== 'none'))
    assert(await page.getByRole('radio').evaluateAll(inputs => inputs.every(input => {
      const box = input.getBoundingClientRect()
      return box.width >= 44 && box.height >= 44 && document.elementFromPoint(box.x + 22, box.y + 22) === input
    })))

    await page.emulateMedia({ forcedColors: 'active' })
    await dark.press('ArrowRight')

    assert(await system.isChecked())
    assert(await system.evaluate(el => getComputedStyle(el).appearance !== 'none'))
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    diagnostics.check()
  })

  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    let items = [run]
    await page.route(origin + root + 'runs?**', route => route.fulfill({ json: { items, next_cursor: null, observed_at: observed } }))
    await page.route(origin + root + 'launchable-graphs?**', route => route.fulfill({ json: { items: [], next_cursor: null } }))
    await page.goto(session)
    await button('Graphs').waitFor()

    assert.deepEqual(await page.getByRole('radio').evaluateAll(inputs => inputs.map(input =>
      input.parentElement?.textContent)), ['System', 'Light', 'Dark'])
    await button('Runs').press('Enter')
    await page.getByTitle(run.graph_version_id).waitFor()

    assert.equal(await page.getByLabel('Target', { exact: true }).count(), 0)
    assert.equal(await page.getByText(/Graph service account|Target history/u).count(), 0)
    assert.match(await page.locator('.run-list li time').innerText(), /GMT/u)
    assert(await page.getByText('Version gv_…' + run.graph_version_id.slice(-6)).isVisible())

    await page.setViewportSize({ width: 360, height: 740 })
    for (const selector of ['.run-created .run-state', '.run-created time']) {
      const box = await page.locator(selector).boundingBox()
      if (!box) throw new Error('Missing run card field')

      await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2)
      await button('More').press('Enter')
      await button('Show run inputs').waitFor()
      const copy = await button('Copy run ID').boundingBox()

      assert(copy && copy.width >= 36 && copy.height >= 36)
      assert.equal(page.url(), origin + '/console/runs/default/' + run.run_id)

      await page.goBack()
      await page.getByTitle(run.graph_version_id).waitFor()
    }

    await page.setViewportSize({ width: 1280, height: 900 })

    await button('Open run by ID').click()
    await page.getByLabel('Run ID in default').fill(run.run_id)
    await page.keyboard.press('Enter')
    await page.getByRole('heading', { name: 'Events', exact: true }).waitFor()
    items = []
    await page.goBack()
    await button('Published graphs').click()
    await page.getByText(/No published graphs yet/u).waitFor()

    diagnostics.check()
  }, true)

  await journey('enabled', async (page, diagnostics) => {
    const queries: URLSearchParams[] = []
    const search = page.getByRole('searchbox', { name: 'Filter graphs on this page' })
    const history = page.getByRole('button', { name: 'View runs' })
    const items = [
      { graph: 'inventory', graph_version_id: previous.graph_version_id, number: 1 },
      { graph: run.graph, graph_version_id: run.graph_version_id, number: 2 },
    ]
    await page.route(origin + root + 'launchable-graphs?**', route =>
      route.fulfill({ json: { items, next_cursor: 'more' } }))
    await page.route(origin + root + 'runs?**', (route, request) => {
      queries.push(new URL(request.url()).searchParams)
      return route.fulfill({ json: { items: [run, previous], next_cursor: null, observed_at: observed } })
    })

    await page.goto(session)
    await page.getByRole('button', { name: 'default', exact: true }).click()
    await search.fill('absent')

    assert(await page.getByText('No matching graphs on this page.').isVisible())
    assert(await page.getByRole('button', { name: 'Next page', exact: true }).isVisible())
    assert.equal(await history.count(), 0)

    await search.fill(' ORDe ')
    await page.keyboard.press('Tab')
    await page.keyboard.press('Tab')

    assert.equal(await history.count(), 1)
    assert(await history.evaluate(el => el === document.activeElement))
    assert.equal(await history.getAttribute('aria-describedby'), run.graph_version_id)
    assert.equal(queries.length, 0)

    await page.keyboard.press('Enter')
    await page.getByText('elena (user)').waitFor()

    assert.equal(queries.length, 1)
    assert.deepEqual(Object.fromEntries(queries[0] ?? []), { limit: '50', graph: run.graph })
    assert.equal(await page.locator('[data-run]').count(), 2)
    assert.equal(page.url(), session)
    diagnostics.check()
  })

  await journey('Enabled', async (page, diagnostics) => {
    const listing = origin + root + 'runs'
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const rows = (items: object[], next_cursor: string | null = null) => ({ json: { items, next_cursor, observed_at: observed } })
    let reply = (route: Route) => route.fulfill(rows([run, previous]))
    const queries: URLSearchParams[] = []
    await page.route(listing + '?**', async (route, request) => {
      assert.equal(request.method(), 'GET')
      assert.equal(await request.headerValue('authorization'), null)
      assert.equal(new URL(request.url()).origin, origin)
      queries.push(new URL(request.url()).searchParams)
      await reply(route)
    })

    await page.goto(session)
    await button('Runs').waitFor()

    assert.equal(await button('Commit reviews').count(), 0)

    await button('Runs').press('Enter')
    await page.getByText('elena (user)').waitFor()

    assert.equal(await page.getByText(/Unknown$/u).count(), 2)
    assert(await page.getByText(run.graph_account_id).isVisible())

    await appearance(page, output, 'run-list')
    const filters = button('Filters')
    const form = page.getByRole('form', { name: 'Filter runs' })

    assert.equal(await filters.getAttribute('aria-expanded'), 'false')
    assert.equal(await form.count(), 0)
    assert(await page.locator('[data-run]').first().evaluate(element => element.getBoundingClientRect().bottom <= 640))

    await filters.press('Enter')

    assert.equal(await filters.getAttribute('aria-expanded'), 'true')
    assert(await form.isVisible())
    const graphField = page.getByLabel('Graph', { exact: true }).first()
    const edits = page.getByRole('status').filter({ hasText: 'Filter changes not applied' })
    const beforeTime = page.getByLabel('Before (UTC)')
    await graphField.fill('unfinished')
    await page.evaluate(() => { history.replaceState = () => { throw new DOMException('History unavailable') } })

    await page.locator('[data-run]').first().click()
    await page.getByText('Could not open this run.').waitFor()

    assert(await edits.isVisible())
    await page.evaluate(() => { Reflect.deleteProperty(history, 'replaceState') })
    const before = queries.length

    await button('Refresh runs').click()
    await page.getByTitle(previous.graph_version_id).waitFor()

    assert.equal(queries.length, before + 1)
    assert.equal(queries.at(-1)?.has('graph'), false)
    assert.equal(await graphField.inputValue(), 'unfinished')
    assert(await edits.isVisible())
    assert.equal(await page.getByRole('alert').count(), 0)
    assert.match(await edits.innerText(), /Showing all runs/u)
    const target = button('Target history for ' + run.target_key).first()
    await checkRecheck(page, page.getByTitle(previous.graph_version_id), button('Refresh runs'), target)
    const statusFilter = page.getByRole('combobox', { name: 'Status' })
    await page.setViewportSize({ width: 375, height: 900 })
    await checkNativeSelect(statusFilter, 44)
    await page.setViewportSize({ width: 320, height: 900 })
    await statusFilter.focus()

    await statusFilter.evaluate(element => {
      const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
      escape.preventDefault()
      element.dispatchEvent(escape)
    })

    assert(await statusFilter.isVisible())

    await target.press('Enter')
    await page.getByText(/Target history across versions/u).waitFor()
    await page.getByTitle(previous.graph_version_id).waitFor()

    assert.deepEqual(Object.fromEntries(queries.at(-1) ?? []), { limit: '50', target: run.target_key })

    const count = queries.length
    const active = button('Filters (1)')
    assert.equal(await active.getAttribute('aria-expanded'), 'false')
    assert(await page.getByText('Target ' + run.target_key, { exact: true }).isVisible())

    await active.click()
    await page.getByLabel('Graph', { exact: true }).first().fill('orders')
    await statusFilter.selectOption('running')
    await page.getByLabel('From (UTC)').fill('2026-12-15T00:00')
    await page.getByLabel('Before (UTC)').fill('2026-12-14T00:00')

    await button('Apply filters').click()
    await page.getByRole('alert').getByText(/later/u).waitFor()

    assert.equal(queries.length, count)
    assert(await beforeTime.evaluate(el => el === document.activeElement))
    assert.equal(await beforeTime.getAttribute('aria-invalid'), 'true')
    assert(await beforeTime.getAttribute('aria-describedby'))
    assert.equal(await beforeTime.getAttribute('aria-describedby'), await page.getByRole('alert').getAttribute('id'))

    await button('Refresh runs').click()
    await page.getByTitle(previous.graph_version_id).waitFor()

    assert.equal(await beforeTime.getAttribute('aria-invalid'), 'true')
    assert.match(await page.getByRole('alert').innerText(), /later/u)

    await page.getByLabel('Before (UTC)').fill('2026-12-17T00:00')
    reply = route => route.fulfill(rows([run], 'more'))

    await button('Apply filters').click()
    await button('Next page').waitFor()

    assert.equal(await edits.count(), 0)
    assert.deepEqual(Object.fromEntries(queries.at(-1) ?? []), { limit: '50', graph: run.graph, target: run.target_key,
      status: run.status, since: '2026-12-15T00:00:00.000000Z', until: '2026-12-17T00:00:00.000000Z' })

    reply = route => route.fulfill(rows([run]))
    const open = page.locator('[data-run="' + saved.run_id + '"]')

    await button('Next page').press('Enter')
    await open.waitFor()

    assert(await button('First page').isVisible())
    assert.equal(queries.at(-1)?.get('cursor'), 'more')

    const applied = Object.fromEntries(queries.at(-1) ?? [])
    await page.reload()
    await open.waitFor()

    assert.deepEqual(Object.fromEntries(queries.at(-1) ?? []), applied)
    const appliedToggle = button('Filters (5)')

    assert.equal(await appliedToggle.getAttribute('aria-expanded'), 'false')
    assert(await page.getByText(/Status running/u).isVisible())

    await page.setViewportSize({ width: 1280, height: 720 })
    await button('Hide filters').click()

    assert(await button('Clear filters').isVisible())

    await page.setViewportSize({ width: 320, height: 900 })
    await appliedToggle.press('Enter')

    assert(await page.locator('.active-filters').isHidden())
    assert(await button('Clear').isVisible())
    assert.equal(await statusFilter.inputValue(), 'running')
    assert.equal(await page.getByLabel('Before (UTC)').inputValue(), '2026-12-17T00:00')
    await appliedToggle.press('Enter')
    await open.focus()
    const offset = await page.evaluate(() => scrollY)

    await open.press('Enter')
    await page.getByRole('heading', { name: 'Events', exact: true }).waitFor()
    await page.goBack()
    await open.waitFor()

    assert.equal(queries.at(-1)?.get('cursor'), 'more')
    assert.equal(await open.getAttribute('aria-current'), 'true')
    assert(await open.evaluate(el => el === document.activeElement))
    assert.equal(await page.evaluate(() => scrollY), offset)
    assert.equal(page.url(), session)
    await page.goForward()
    await page.getByRole('heading', { name: 'Events', exact: true }).waitFor()
    await page.goBack()
    await open.waitFor()

    assert.deepEqual(Object.fromEntries(queries.at(-1) ?? []), applied)
    await open.press('Enter')
    await page.getByRole('heading', { name: 'Events', exact: true }).waitFor()
    await button('Back to runs').click()
    await open.waitFor()

    assert.equal(await page.getByLabel('Target', { exact: true }).inputValue(), run.target_key)

    await button('First page').click()
    await open.waitFor()

    assert.equal(queries.at(-1)?.has('cursor'), false)
    assert.equal(queries.at(-1)?.get('target'), run.target_key)

    await page.setViewportSize({ width: 1280, height: 720 })
    const appliedPage = Object.fromEntries(queries.at(-1) ?? [])

    await statusFilter.selectOption('failed')
    await button('Refresh runs').click()
    await open.waitFor()

    assert.deepEqual(Object.fromEntries(queries.at(-1) ?? []), appliedPage)
    assert.equal(await statusFilter.inputValue(), 'failed')
    assert(await edits.isVisible())
    assert.match(await edits.innerText(), /Status running/u)

    await statusFilter.selectOption('running')

    assert.equal(await edits.count(), 0)
    await page.setViewportSize({ width: 320, height: 900 })

    await open.press('Enter')
    await page.getByRole('heading', { name: 'Events', exact: true }).waitFor()
    await button('Your session, default').press('Enter')
    const id = await chooseRun(page, 'default', saved.run_id)

    await id.press('Enter')
    await page.getByRole('heading', { name: 'Events', exact: true }).waitFor()

    assert.equal(await button('Back to runs').count(), 0)

    await button('Your session, default').press('Enter')
    await button('Runs').press('Enter')
    await open.waitFor()
    reply = route => route.fulfill(rows([]))

    await button('Target history for ' + run.target_key).click()

    await page.getByText(/No runs match/u).waitFor()

    await button('Clear filters').click()

    await page.getByText(/No runs in this namespace/u).waitFor()
    assert.equal(queries.at(-1)?.has('target'), false)
    await button('Filters').click()
    await graphField.fill('Draft')
    const beforeInvalid = queries.length

    await button('Apply filters').click()

    assert.equal(queries.length, beforeInvalid)
    assert(await graphField.evaluate(el => el === document.activeElement))
    assert.equal(await graphField.getAttribute('aria-invalid'), 'true')
    assert.match(await page.getByRole('alert').innerText(), /lowercase letter/u)

    await graphField.fill('draft')
    await button('Clear').click()
    await page.getByText(/No runs in this namespace/u).waitFor()

    assert.equal(await graphField.inputValue(), '')
    assert.equal(await graphField.getAttribute('aria-invalid'), null)
    assert.equal(await edits.count(), 0)

    reply = route => route.fulfill(rows([{ ...run, graph_account_revision: null }]))

    await button('Refresh runs').click()

    await page.getByText(/response was invalid/u).waitFor()
    diagnostics.check()

    for (const [status, message] of [[503, 'Service unavailable'], [403, 'don’t have access'], [401, 'Sign in to view']] as const) {
      reply = route => route.fulfill({ status, body: 'private details', headers: { 'X-Request-ID': 'req_runs' } })

      await button('Refresh runs').click()
      await page.getByText(message, { exact: false }).waitFor()

      assert(!await page.getByText('private details').count())
      if (status !== 401) assert(await page.getByText('Request req_runs').isVisible())
    }

    assert.deepEqual(diagnostics.events.filter(event => event.kind === 'http').map(event => event.detail), ['503', '403', '401'])
    assert(diagnostics.events.every(event => event.kind === 'http' || event.kind === 'console'
      || (event.kind === 'requestfailed' && event.detail === 'net::ERR_ABORTED')))
  })
}

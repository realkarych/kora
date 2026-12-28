import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { Browser } from 'playwright'
import { build } from 'vite'
import { webRoot } from './build.ts'
import { checkCleanup, Ownership } from './ownership.ts'
import { contextFor, Diagnostics } from './page.ts'

const origin = 'https://127.0.0.1:44443'
const assets = join(webRoot, '../src/kora/api/static')

function injectMeta(html: string, mode: string | null): string {
  if (mode === null) return html
  return html.replace('</head>', `<meta name="kora-auth-mode" content="${mode}" />\n  </head>`)
}

async function clientBundle(module: 'runEvents' | 'graphs'): Promise<string> {
  const bundle = await build({
    configFile: false, logLevel: 'error',
    build: { write: false, lib: { entry: join(webRoot, 'src/api/' + module + '.ts'), formats: ['es'] } },
  })
  const output = Array.isArray(bundle) ? bundle[0] : bundle
  assert(output && 'output' in output)
  const entry = output.output.find(chunk => chunk.type === 'chunk' && chunk.isEntry)
  assert(entry?.type === 'chunk')
  return entry.code
}

async function browserOrigins(browser: Browser, diagnostics: Diagnostics, html: string) {
  const eventsClient = await clientBundle('runEvents')
  const graphsClient = await clientBundle('graphs')
  const team = 'https://team.example.invalid'
  const local = 'http://127.0.0.1:44443'
  const run = 'run_00000000000000000000000001'
  const events = '/console/api/v1/namespaces/default/runs/' + run + '/events'
  const start = '/console/api/v1/namespaces/default/graphs/report/runs'
  const candidates = [team, team + ':8443', origin, local, 'https://192.0.2.1:65535', 'https://other.example.invalid',
    'http://127.0.0.1', 'http://127.0.0.1:44444', 'http://127.0.0.2:44443', 'http://localhost:44443',
    'http://team.example.invalid', 'https://user:pass@team.example.invalid', 'https://TEAM.example.invalid',
    'https://bad_host.invalid', 'https://-bad.invalid', 'https://team..invalid',
    ...[':0', ':0443', ':443', ':65536', ':99999', '/', '/path', '?query', '#fragment', '\n'].map(s => team + s)]
  for (const [site, mode, allowed] of [
    [team, 'local', false], [team, null, false], [team, 'unknown', false],
    [local, 'local', true], [local, null, true], [local, 'unknown', true], [local, 'oidc', false],
    [origin, 'local', true], ['http://127.0.0.1', 'local', false], ['http://localhost:44443', 'local', false],
    ['http://127.0.0.2:44443', 'local', false], ['http://team.example.invalid', 'local', false],
    [team, 'oidc', true], [team + ':8443', 'oidc', true], ['https://192.0.2.1:65535', 'oidc', true],
    [origin, 'oidc', true], ['https://bad_host.invalid', 'oidc', false], ['http://team.example.invalid', 'oidc', false],
  ] as const) {
    const context = await contextFor(browser, site, diagnostics)
    const page = await context.newPage()
    const requests: string[] = []
    const eventRequests: string[] = []
    const secure = site.startsWith('https:')
    const plainCookie = 'kora_csrf=' + 'a'.repeat(64) + '; Path=/; SameSite=Lax'
    let cookie = secure ? '__Host-kora_csrf=' + 'a'.repeat(64) + '; Secure; Path=/; SameSite=Strict' : plainCookie
    await page.route(site + '/**', async (route, request) => {
      const { pathname } = new URL(request.url())
      if (pathname === '/console/session') {
        await route.fulfill({
          contentType: 'text/html; charset=utf-8', body: injectMeta(html, mode),
          headers: {
            'Set-Cookie': cookie,
            'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src data:",
          },
        })
      } else if (pathname === '/run-events.js') {
        await route.fulfill({ contentType: 'text/javascript', body: eventsClient })
      } else if (pathname === '/graphs.js') {
        await route.fulfill({ contentType: 'text/javascript', body: graphsClient })
      } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(pathname)) {
        await route.fulfill({ path: join(assets, pathname) })
      } else if (pathname === '/api/v1/auth/current-session') {
        requests.push(request.method() + ' ' + request.url())
        assert.equal(await request.headerValue('authorization'), null)
        assert.equal(await request.headerValue('referer'), null)
        await route.fulfill({ json: {
          owner: 'operator', approve: false, platform: false, items: [], next_cursor: null,
          observed_at: '2026-12-16T09:00:00.123456Z',
        } })
      } else if (pathname === events) {
        eventRequests.push(request.url())
        assert.equal(await request.headerValue('authorization'), null)
        assert.equal(await request.headerValue('referer'), null)
        await route.fulfill({ json: {
          graph: 'report', graph_version_id: 'gv_01JCE8H63M86YBS2P0NN4R3JDN', graph_version_number: 1,
          items: [], next_cursor: null, observed_at: '2026-12-16T09:00:00.123456Z',
        } })
      } else if (pathname === '/api/v1/auth/session' || pathname === start) {
        requests.push(request.method() + ' ' + request.url())
        assert.equal(await request.headerValue('x-csrf-token'), 'a'.repeat(64))
        assert.equal(await request.headerValue('origin'), site)
        assert.equal(await request.headerValue('referer'), site + '/')
        assert.equal(await request.headerValue('authorization'), null)
        if (pathname === start) await route.fulfill({ json: { outcome: 'skipped', reason: 'overlap', run_id: null } })
        else await route.fulfill({ status: 204 })
      } else {
        await route.abort('blockedbyclient')
      }
    })

    await page.goto(site + '/console/session')
    if (allowed) await page.getByText('operator', { exact: true }).waitFor()
    const tokens = page.getByRole('button', { name: 'Access tokens', exact: true })
    assert.equal(await tokens.count(), allowed && mode === 'oidc' ? 1 : 0)
    assert.equal(await page.getByRole('region', { name: 'Access tokens' }).count(), 0)
    const result = await page.evaluate(async ({ candidates, run }) => {
      const path = '/run-events.js'
      const api = await import(path) as typeof import('../../src/api/runEvents.ts')
      const graphsPath = '/graphs.js'
      const graphs = await import(graphsPath) as typeof import('../../src/api/graphs.ts')
      const selection = { namespace: 'default', run }
      const browserRead = await api.readBrowserRunEvents(selection)
      const selected = { graph: 'report', graph_version_id: 'gv_' + '1'.repeat(26), number: 1 }
      const submission = await graphs.graphRequest('default', {
        kind: 'start', selected, key: 'synthetic', body: JSON.stringify({ graph_version: selected.graph_version_id }),
      }, 'a'.repeat(64), new AbortController().signal)
      let dispatched = false
      const bearer = await api.readRunEvents({
        ...selection, origin: window.location.origin, authorization: 'Bearer synthetic',
        fetch: () => {
          dispatched = true
          return Promise.resolve(Response.json({
            graph: selected.graph, graph_version_id: selected.graph_version_id, graph_version_number: selected.number,
            items: [], next_cursor: null, observed_at: '2026-12-16T09:00:00.123456Z',
          }))
        },
      })
      return {
        accepted: candidates.filter(api.allowedBrowserOrigin),
        browser: browserRead.kind === 'client-error' ? browserRead.reason : browserRead.kind,
        start: submission.kind === 'client-error' ? submission.reason : submission.kind,
        bearer: bearer.kind === 'client-error' ? bearer.reason : bearer.kind, dispatched,
      }
    }, { candidates, run })

    const expected = mode === 'oidc' ? (allowed ? [site] : []) : site === local ? [origin, local] : [origin]
    assert.deepEqual(result, {
      accepted: expected, browser: allowed ? 'page' : 'destination_policy',
      start: allowed ? 'skipped' : 'destination_policy',
      bearer: site === local ? 'page' : 'destination_policy', dispatched: site === local,
    }, site + ' ' + String(mode))
    assert.deepEqual(eventRequests, allowed ? [site + events] : [])
    const signedOut = mode === 'oidc' ? page.getByRole('link', { name: 'Sign in with OIDC' })
      : page.locator('code', { hasText: 'kora open' })
    if (secure || allowed) {
      if (!allowed) await page.getByText('Request not sent.', { exact: true }).waitFor()

      await page.getByRole('button', { name: 'Sign out', exact: true }).click()
      if (allowed) await signedOut.waitFor()
      else await page.getByText('Could not confirm sign-out.', { exact: true }).waitFor()
    } else {
      await signedOut.waitFor()
    }
    if (mode === 'local' && allowed) {
      if (secure) {
        await context.clearCookies()
        cookie = plainCookie
      } else {
        await page.evaluate(() => { document.cookie = 'kora_csrf=' + 'b'.repeat(64) + '; Path=/console' })
        assert.equal(await page.evaluate(() => document.cookie.split('kora_csrf=').length), 3)
      }

      await page.reload()

      await signedOut.waitFor()
    }
    assert.deepEqual(requests, allowed ? [
      'GET ' + site + '/api/v1/auth/current-session?limit=100', 'POST ' + site + start, 'DELETE ' + site + '/api/v1/auth/session',
    ] : [])
    await context.close()
  }
}

export async function authModeChecks(screens?: string): Promise<void> {
  const owner = new Ownership()
  owner.origin = origin
  const diagnostics = new Diagnostics()
  const baseHtml = await readFile(join(assets, 'index.html'), 'utf8')
  const loginRequests: string[] = []
  let activeMode: string | null = 'oidc'

  try {
    const browser = await owner.startBrowser()
    const context = await contextFor(browser, origin, diagnostics)
    const page = await context.newPage()
    await page.route(origin + '/**', async (route, request) => {
      const { pathname } = new URL(request.url())
      if (pathname === '/console/session' || pathname.startsWith('/console/runs/')) {
        await route.fulfill({
          contentType: 'text/html; charset=utf-8',
          body: injectMeta(baseHtml, activeMode),
        })
      } else if (pathname === '/api/v1/auth/oidc/login') {
        loginRequests.push(request.method() + ' ' + pathname)
        await route.fulfill({ contentType: 'text/plain', body: 'oidc-login-reached' })
      } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(pathname)) {
        await route.fulfill({ path: join(assets, pathname) })
      } else {
        await route.abort('blockedbyclient')
      }
    })

    activeMode = 'oidc'
    await page.goto(origin + '/console/session')
    const link = page.getByRole('link', { name: 'Sign in with OIDC', exact: true })
    await link.waitFor({ state: 'visible' })
    assert.equal(await link.getAttribute('href'), '/api/v1/auth/oidc/login')
    assert.equal(await page.locator('code', { hasText: 'kora open' }).count(), 0)
    assert(await link.evaluate(el => el.getBoundingClientRect().height >= 44))
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))

    await page.setViewportSize({ width: 375, height: 900 })
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
    await page.setViewportSize({ width: 1280, height: 900 })

    await page.goto(origin + '/console/runs/default/run_00000000000000000000000001')
    await page.getByRole('link', { name: 'Sign in with OIDC', exact: true }).waitFor({ state: 'visible' })
    assert.equal(await page.getByText('After signing in, reopen this link to view the run.').count(), 1)
    assert.equal(await page.locator('code', { hasText: 'kora open' }).count(), 0)

    await page.goto(origin + '/console/runs/default/malformed')
    await page.getByText('This run link is invalid.').waitFor()
    assert.equal(await page.getByText('malformed', { exact: false }).count(), 0)
    await page.getByRole('link', { name: 'Go to your session' }).click()
    assert.equal(page.url(), origin + '/console/session')
    await page.getByRole('link', { name: 'Sign in with OIDC', exact: true }).click()
    await page.getByText('oidc-login-reached', { exact: true }).waitFor()
    assert.deepEqual(loginRequests, ['GET /api/v1/auth/oidc/login'])

    for (const mode of ['local', null, 'unknown']) {
      activeMode = mode
      await page.goto(origin + '/console/session')
      await page.locator('code', { hasText: 'kora open' }).waitFor({ state: 'visible' })
      assert.equal(await page.getByText('Run this command in a terminal on the computer running Kora.').count(), 1)
      assert.equal(await page.getByRole('link', { name: 'Sign in with OIDC' }).count(), 0)
      assert.equal(await page.locator('a[href="/api/v1/auth/oidc/login"]').count(), 0)
    }

    activeMode = 'local'
    for (const namespace of ['default', 'a'.repeat(64)]) {
      const id = 'run_00000000000000000000000001'
      const expected = 'kora open ' + id + ' --namespace ' + namespace
      const command = page.locator('code.sign-in-command')
      const copy = page.getByRole('button', { name: 'Copy command' })
      await page.goto(origin + '/console/runs/' + namespace + '/' + id)
      await command.waitFor()
      await page.evaluate(async () => { await document.fonts.ready })

      assert.equal(await command.textContent(), expected)
      assert.equal(await page.getByRole('link', { name: 'Sign in with OIDC' }).count(), 0)
      for (const colorScheme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme })
        for (const width of [320, 375, 390, 768, 1280, 1440]) {
          await page.setViewportSize({ width, height: 844 })
          for (const zoom of ['1', '2']) {
            await command.evaluate((el, scale) => { el.style.zoom = scale }, zoom)

            assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
            assert(await command.locator('span').evaluate(el => {
              const range = document.createRange()
              range.selectNodeContents(el)
              const rects = range.getClientRects()
              const rect = rects[0]
              return el.textContent === '--namespace' && rects.length === 1 && rect && rect.width > 0
                && rect.left >= 0 && rect.right <= innerWidth
            }))
            if (screens && width === 390 && zoom === '1' && namespace === 'default' && colorScheme === 'light') {
              await page.screenshot({ path: join(screens, 'guest-390.png') })
            }
          }
        }
      }
      await command.evaluate(el => { el.style.zoom = '' })
      await page.evaluate(() => {
        Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
          writeText: (value: string) => { document.body.dataset.copy = value; return Promise.resolve() },
        } })
      })

      await copy.press('Enter')

      assert.equal(await page.locator('body').getAttribute('data-copy'), expected)
      await page.evaluate(() => { Object.defineProperty(navigator, 'clipboard', { value: null }) })
      await copy.press('Enter')
      await page.getByText('Select the command to copy it manually.').waitFor()
      await command.selectText()
      assert.equal(await page.evaluate(() => getSelection()?.toString()), expected)
    }

    await context.close()
    await browserOrigins(browser, diagnostics, baseHtml)
    diagnostics.check()
  } finally {
    checkCleanup(await owner.close())
  }
}

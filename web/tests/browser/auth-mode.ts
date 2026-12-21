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

async function browserOrigins(browser: Browser, diagnostics: Diagnostics, html: string) {
  const bundle = await build({
    configFile: false, logLevel: 'error',
    build: { write: false, lib: { entry: join(webRoot, 'src/api/runEvents.ts'), formats: ['es'] } },
  })
  const output = Array.isArray(bundle) ? bundle[0] : bundle
  assert(output && 'output' in output)
  const entry = output.output.find(chunk => chunk.type === 'chunk' && chunk.isEntry)
  assert(entry?.type === 'chunk')
  const team = 'https://team.example.invalid'
  const run = 'run_00000000000000000000000001'
  const events = '/console/api/v1/namespaces/default/runs/' + run + '/events'
  const candidates = [team, team + ':8443', origin, 'https://192.0.2.1:65535', 'https://other.example.invalid',
    'http://team.example.invalid', 'https://user:pass@team.example.invalid', 'https://TEAM.example.invalid',
    'https://bad_host.invalid', 'https://-bad.invalid', 'https://team..invalid',
    ...[':0', ':0443', ':443', ':65536', ':99999', '/', '/path', '?query', '#fragment', '\n'].map(s => team + s)]
  for (const [site, mode, allowed] of [
    [team, 'local', false], [team, null, false], [team, 'unknown', false],
    [team, 'oidc', true], [team + ':8443', 'oidc', true], ['https://192.0.2.1:65535', 'oidc', true],
    [origin, 'oidc', true], ['https://bad_host.invalid', 'oidc', false], ['http://team.example.invalid', 'oidc', false],
  ] as const) {
    const context = await contextFor(browser, site, diagnostics)
    const page = await context.newPage()
    const requests: string[] = []
    const eventRequests: string[] = []
    await page.route(site + '/**', async (route, request) => {
      const { pathname } = new URL(request.url())
      if (pathname === '/console/session') {
        await route.fulfill({
          contentType: 'text/html; charset=utf-8', body: injectMeta(html, mode),
          headers: {
            'Set-Cookie': '__Host-kora_csrf=' + 'a'.repeat(64) + '; Secure; Path=/; SameSite=Strict',
            'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src data:",
          },
        })
      } else if (pathname === '/run-events.js') {
        await route.fulfill({ contentType: 'text/javascript', body: entry.code })
      } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(pathname)) {
        await route.fulfill({ path: join(assets, pathname) })
      } else if (pathname === '/api/v1/auth/current-session') {
        requests.push(request.method() + ' ' + request.url())
        assert.equal(await request.headerValue('authorization'), null)
        await route.fulfill({ json: {
          owner: 'operator', approve: false, platform: false, items: [], next_cursor: null,
          observed_at: '2026-12-16T09:00:00.123456Z',
        } })
      } else if (pathname === events) {
        eventRequests.push(request.url())
        assert.equal(await request.headerValue('authorization'), null)
        await route.fulfill({ json: {
          graph: 'report', graph_version_id: 'gv_01JCE8H63M86YBS2P0NN4R3JDN', graph_version_number: 1,
          items: [], next_cursor: null, observed_at: '2026-12-16T09:00:00.123456Z',
        } })
      } else if (pathname === '/api/v1/auth/session') {
        requests.push(request.method() + ' ' + request.url())
        assert.equal(await request.headerValue('x-csrf-token'), 'a'.repeat(64))
        await route.fulfill({ status: 204 })
      } else {
        await route.abort('blockedbyclient')
      }
    })

    await page.goto(site + '/console/session')
    const result = await page.evaluate(async ({ candidates, run }) => {
      const path = '/run-events.js'
      const api = await import(path) as typeof import('../../src/api/runEvents.ts')
      const selection = { namespace: 'default', run }
      const browserRead = await api.readBrowserRunEvents(selection)
      let dispatched = false
      const bearer = await api.readRunEvents({
        ...selection, origin: window.location.origin, authorization: 'Bearer synthetic',
        fetch: () => {
          dispatched = true
          return Promise.reject(new Error('Unexpected bearer request'))
        },
      })
      return {
        accepted: candidates.filter(api.allowedBrowserOrigin),
        browser: browserRead.kind === 'client-error' ? browserRead.reason : browserRead.kind,
        bearer: bearer.kind === 'client-error' ? bearer.reason : bearer.kind, dispatched,
      }
    }, { candidates, run })

    const expected = mode === 'oidc' ? (allowed ? [site] : []) : [origin]
    assert.deepEqual(result, {
      accepted: expected, browser: allowed ? 'page' : 'destination_policy',
      bearer: 'destination_policy', dispatched: false,
    }, site + ' ' + String(mode))
    assert.deepEqual(eventRequests, allowed ? [site + events] : [])
    if (site.startsWith('https:')) {
      await page.getByText(allowed ? 'operator' : 'Request not sent.', { exact: true }).waitFor()

      await page.getByRole('button', { name: 'Sign out', exact: true }).click()
      if (allowed) await page.getByRole('link', { name: 'Sign in with OIDC' }).waitFor()
      else await page.getByText('Could not confirm sign-out.', { exact: true }).waitFor()

      assert.deepEqual(requests, allowed ? [
        'GET ' + site + '/api/v1/auth/current-session?limit=100', 'DELETE ' + site + '/api/v1/auth/session',
      ] : [])
    }
    await context.close()
  }
}

export async function authModeChecks(): Promise<void> {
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
    assert.equal(await page.locator('code', { hasText: 'kora open' }).count(), 0)

    await page.goto(origin + '/console/session')
    await page.getByRole('link', { name: 'Sign in with OIDC', exact: true }).click()
    await page.getByText('oidc-login-reached', { exact: true }).waitFor()
    assert.deepEqual(loginRequests, ['GET /api/v1/auth/oidc/login'])

    for (const mode of ['local', null, 'unknown']) {
      activeMode = mode
      await page.goto(origin + '/console/session')
      await page.locator('code', { hasText: 'kora open' }).waitFor({ state: 'visible' })
      assert.equal(await page.getByRole('link', { name: 'Sign in with OIDC' }).count(), 0)
      assert.equal(await page.locator('a[href="/api/v1/auth/oidc/login"]').count(), 0)
    }

    await context.close()
    await browserOrigins(browser, diagnostics, baseHtml)
    diagnostics.check()
  } finally {
    checkCleanup(await owner.close())
  }
}

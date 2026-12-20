import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { webRoot } from './build.ts'
import { checkCleanup, Ownership } from './ownership.ts'
import { contextFor, Diagnostics } from './page.ts'

const origin = 'https://127.0.0.1:44443'

function injectMeta(html: string, mode: string | null): string {
  if (mode === null) return html
  return html.replace('</head>', `<meta name="kora-auth-mode" content="${mode}" />\n  </head>`)
}

export async function authModeChecks(): Promise<void> {
  const owner = new Ownership()
  owner.origin = origin
  const diagnostics = new Diagnostics()
  const assets = join(webRoot, '../src/kora/api/static')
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

    diagnostics.check()
    await context.close()
  } finally {
    checkCleanup(await owner.close())
  }
}

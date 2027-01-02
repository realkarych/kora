import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdir, mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { promisify } from 'node:util'
import type { Browser, Page } from 'playwright'
import { checkCleanup, childEnvironment, closeOwners, Ownership } from './ownership.ts'

type InboxOutcome = { run: string } | { digest: string } | { revision: string }
type InboxAction = (page: Page, data: Record<string, unknown>) => Promise<InboxOutcome>
type InboxClock = 'fixed' | 'fixed-on-approval'
type ReleaseMessage =
  | { type: 'login'; nonce: string }
  | { type: 'selected' | 'started' | 'closed' }
  | { type: 'result'; run: string; artifact: string; digest: string }
  | { type: 'denied'; artifact: string }
  | { type: 'failed'; stage: string }

export function send(fields: ReleaseMessage | InboxOutcome | { nonce: string } | { failed: string }) {
  process.stdout.write(JSON.stringify(fields) + '\n')
}

export function record(value: unknown): Record<string, unknown> {
  assert(value !== null && typeof value === 'object' && !Array.isArray(value))
  return value as Record<string, unknown>
}

export function text(value: unknown) {
  assert(typeof value === 'string' && value.length > 0)
  return value
}

async function profile(home: string, authority: string) {
  const database = join(home, '.local', 'share', 'pki', 'nssdb')
  await mkdir(database, { recursive: true, mode: 0o700 })
  const certutil = async (args: string[]) => {
    await promisify(execFile)('/usr/bin/certutil', args, {
      env: { HOME: home, PATH: '/usr/bin:/bin', LANG: 'C.UTF-8' }, timeout: 5000, maxBuffer: 8192,
    })
  }
  await certutil(['-N', '-d', `sql:${database}`, '--empty-password'])
  await certutil(['-A', '-d', `sql:${database}`, '-n', 'Kora team browser', '-t', 'C,,', '-i', authority])
}

export class TeamDriver {
  stage = 'configuration'
  private readonly input = createInterface({ input: process.stdin })
  private readonly lines = this.input[Symbol.asyncIterator]()
  private readonly stop = () => { this.input.close(); void closeOwners() }

  constructor() {
    process.once('SIGTERM', this.stop)
    process.once('SIGINT', this.stop)
  }

  async close() {
    this.input.close()
    process.stdin.pause()
    await closeOwners()
    process.removeListener('SIGINT', this.stop)
    process.removeListener('SIGTERM', this.stop)
  }

  async receive() {
    const line = await this.lines.next()
    assert(!line.done && line.value.length <= 65_536)
    return record(JSON.parse(line.value))
  }

  async signIn(page: Page, origin: string, protocol: 'inbox' | 'release') {
    this.stage = 'login'
    await page.goto(origin + '/console/session')
    const [login, type] = await Promise.all([
      page.waitForResponse(origin + '/api/v1/auth/oidc/login'),
      page.evaluate(async () => (await fetch('/api/v1/auth/oidc/login', { redirect: 'manual' })).type),
    ])
    assert.equal(type, 'opaqueredirect')
    this.stage = 'login-status'
    assert.equal(login.status(), 303)
    this.stage = 'login-redirect'
    const redirect = new URL(text(login.headers()['location']))
    assert.equal(redirect.origin + redirect.pathname, 'https://id.example.test/tenant/authorize')
    assert.equal(redirect.searchParams.get('redirect_uri'), origin + '/api/v1/auth/oidc/callback')
    const nonce = text(redirect.searchParams.get('nonce'))
    send(protocol === 'release' ? { type: 'login', nonce } : { nonce })
    const callback = new URL(text(redirect.searchParams.get('redirect_uri')))
    callback.searchParams.set('code', text((await this.receive()).code))
    callback.searchParams.set('state', text(redirect.searchParams.get('state')))

    this.stage = 'callback'
    await page.goto(callback.href)
    await page.getByRole('heading', { name: 'Your session' }).waitFor()

    assert.equal(page.url(), origin + '/console/session')
    await page.getByRole('rowheader', { name: 'default' }).waitFor()
    return redirect.href
  }

  async withBrowser<T>(
    home: string, data: Record<string, unknown>, visit: (browser: Browser, origin: string) => Promise<T>,
  ) {
    const origin = text(data.origin)
    this.stage = 'profile'
    await profile(home, text(data.authority))
    const owner = new Ownership(undefined, {
      browserEnvironment: { ...childEnvironment(), HOME: home, TMPDIR: home },
    })
    owner.origin = origin
    try {
      this.stage = 'browser'
      const browser = await owner.startBrowser()
      return await visit(browser, origin)
    } finally {
      checkCleanup(await owner.close())
    }
  }

  async runInbox(clock: InboxClock, action: InboxAction) {
    try {
      const data = await this.receive()
      const home = await mkdtemp(join(tmpdir(), 'kora-inbox-'))
      try {
        const outcome = await this.withBrowser(home, data, (browser, origin) =>
          this.visitInbox(browser, origin, data, clock, action))
        send(outcome)
      } finally {
        await rm(home, { recursive: true, force: true })
      }
    } catch (error) {
      if (error instanceof Error && /certificate/iu.test(error.message)) this.stage = 'certificate'
      send({ failed: this.stage })
      process.exitCode = 1
    } finally {
      await this.close()
    }
  }

  private async visitInbox(
    browser: Browser, origin: string, data: Record<string, unknown>, clock: InboxClock, action: InboxAction,
  ) {
    const context = await browser.newContext({ serviceWorkers: 'block' })
    context.setDefaultTimeout(10_000)
    try {
      const page = await context.newPage()
      if (clock === 'fixed' || data.phase === 'approve') await page.clock.setFixedTime(new Date(text(data.now)))
      let errors = 0
      const redirects: string[] = []
      page.on('pageerror', () => { errors++ })
      page.on('request', request => {
        if (new URL(request.url()).origin === origin) {
          if ('authorization' in request.headers()) errors++
        } else if (request.redirectedFrom()?.url() === origin + '/api/v1/auth/oidc/login') redirects.push(request.url())
        else errors++
      })
      page.on('response', response => { if (new URL(response.url()).origin !== origin) errors++ })
      const authorization = await this.signIn(page, origin, 'inbox')
      const outcome = await action(page, data)

      this.stage = 'sign-out'
      const [logout] = await Promise.all([
        page.waitForResponse(origin + '/api/v1/auth/session'),
        page.getByRole('button', { name: 'Sign out', exact: true }).click(),
      ])

      assert.equal(logout.status(), 204)
      await page.getByText(/Sign in to view/u).waitFor()
      assert.equal(await page.locator('pre, textarea, [data-personal], .history-list').count(), 0)
      assert(await page.evaluate(() => sessionStorage.length === 0 && localStorage.length === 0))
      assert.equal(errors, 0)
      assert.deepEqual(redirects, [authorization])
      return outcome
    } finally {
      await context.close()
    }
  }
}

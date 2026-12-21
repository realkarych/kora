import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdir, mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { promisify } from 'node:util'
import type { Page } from 'playwright'
import { checkCleanup, childEnvironment, closeOwners, Ownership } from './ownership.ts'

const input = createInterface({ input: process.stdin })
const lines = input[Symbol.asyncIterator]()
let stage = 'configuration'
const stop = () => { input.close(); void closeOwners() }
process.once('SIGTERM', stop)
process.once('SIGINT', stop)

function send(fields: Record<string, string>) {
  process.stdout.write(JSON.stringify(fields) + '\n')
}

function record(value: unknown): Record<string, unknown> {
  assert(value !== null && typeof value === 'object' && !Array.isArray(value))
  return value as Record<string, unknown>
}

function text(value: unknown) {
  assert(typeof value === 'string' && value.length > 0)
  return value
}

async function receive() {
  const line = await lines.next()
  assert(!line.done && line.value.length <= 65_536)
  return record(JSON.parse(line.value))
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

async function signIn(page: Page, origin: string) {
  stage = 'login'
  await page.goto(origin + '/console/session')
  const [login, type] = await Promise.all([
    page.waitForResponse(origin + '/api/v1/auth/oidc/login'),
    page.evaluate(async () => (await fetch('/api/v1/auth/oidc/login', { redirect: 'manual' })).type),
  ])
  assert.equal(type, 'opaqueredirect')
  stage = 'login-status'
  assert.equal(login.status(), 303)
  stage = 'login-redirect'
  const redirect = new URL(text(login.headers()['location']))
  assert.equal(redirect.origin + redirect.pathname, 'https://id.example.test/tenant/authorize')
  assert.equal(redirect.searchParams.get('redirect_uri'), origin + '/api/v1/auth/oidc/callback')
  send({ nonce: text(redirect.searchParams.get('nonce')) })
  const callback = new URL(text(redirect.searchParams.get('redirect_uri')))
  callback.searchParams.set('code', text((await receive()).code))
  callback.searchParams.set('state', text(redirect.searchParams.get('state')))

  stage = 'callback'
  await page.goto(callback.href)
  await page.getByRole('heading', { name: 'Your session' }).waitFor()

  assert.equal(page.url(), origin + '/console/session')
  await page.getByRole('rowheader', { name: 'default' }).waitFor()
  return redirect.href
}

async function decide(page: Page, data: Record<string, unknown>) {
  const queue = text(data.origin) + '/console/api/v1/namespaces/default/inbox/bound'
  const detail = queue + '/' + text(data.id)
  const sha = text(data.sha)
  stage = 'queue'
  const [listing] = await Promise.all([
    page.waitForResponse(queue + '?status=pending'),
    page.getByRole('button', { name: 'Commit reviews' }).press('Enter'),
  ])
  assert.equal(listing.status(), 200)
  assert.equal(listing.headers()['cache-control'], 'no-store')
  stage = 'evidence'
  const [review] = await Promise.all([
    page.waitForResponse(detail),
    page.getByRole('button', { name: /approve_release/u }).press('Enter'),
  ])
  const revision = text(record(await review.json()).revision)
  const commits = page.getByRole('article').locator('dl').filter({
    has: page.getByText('Last observed head', { exact: true }),
  })
  await commits.getByText(sha, { exact: true }).waitFor()
  assert.deepEqual(await commits.locator('dt:visible, dd:visible').allInnerTexts(),
    ['Bound commit', sha, 'Last observed head', 'No observation recorded.'])
  assert.equal(await page.getByRole('region', { name: 'Changed paths' }).innerText(), 'a.txt')
  await page.getByRole('textbox', { name: /Feedback/u }).fill('Checked a.txt')
  stage = 'response'

  const [response] = await Promise.all([
    page.waitForResponse(detail + '/respond'),
    page.getByRole('button', { name: 'Approve commit' }).press('Enter'),
  ])

  assert.equal(response.request().method(), 'POST')
  assert(await response.request().headerValue('x-csrf-token'))
  assert.deepEqual(response.request().postDataJSON(), { revision, decision: 'approve', comments: 'Checked a.txt' })
  if (data.moved) {
    assert.equal(response.status(), 409)
    await page.getByText(/candidate head moved/u).waitFor()
    assert.deepEqual(await commits.locator('dt:visible, dd:visible').allInnerTexts(),
      ['Original bound commit', sha, 'Last observed head', text(data.moved)])
  } else {
    assert.equal(response.status(), 200)
    assert.deepEqual(await response.json(), { id: data.id, status: 'approved', decision: 'approve',
      node_status: 'succeeded', bound_commit_sha: sha, observed_head_sha: sha })
    await page.getByText(/Commit approved/u).waitFor()
  }
  assert.equal(await page.locator('textarea').count(), 0)
  return { revision }
}

async function visit(home: string, data: Record<string, unknown>) {
  const origin = text(data.origin)
  stage = 'profile'
  await profile(home, text(data.authority))
  const owner = new Ownership(undefined, {
    browserEnvironment: { ...childEnvironment(), HOME: home, TMPDIR: home },
  })
  owner.origin = origin
  try {
    stage = 'browser'
    const browser = await owner.startBrowser()
    const context = await browser.newContext({ serviceWorkers: 'block' })
    context.setDefaultTimeout(10_000)
    try {
      const page = await context.newPage()
      await page.clock.setFixedTime(new Date(text(data.now)))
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
      const authorization = await signIn(page, origin)
      const outcome = await decide(page, data)

      stage = 'sign-out'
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
  } finally {
    checkCleanup(await owner.close())
  }
}

try {
  const data = await receive()
  const home = await mkdtemp(join(tmpdir(), 'kora-inbox-'))
  try {
    send(await visit(home, data))
  } finally {
    await rm(home, { recursive: true, force: true })
  }
} catch (error) {
  if (error instanceof Error && /certificate/iu.test(error.message)) stage = 'certificate'
  send({ failed: stage })
  process.exitCode = 1
} finally {
  input.close()
  process.stdin.pause()
  await closeOwners()
  process.removeListener('SIGINT', stop)
  process.removeListener('SIGTERM', stop)
}

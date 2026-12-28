import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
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

const api = '/console/api/v1/namespaces/default'
const inbox = api + '/inbox'
const question = 'Accept the classifications for this report?'

function digest(value: unknown) {
  return createHash('sha256').update(JSON.stringify(value)).digest('hex')
}

async function launch(page: Page, data: Record<string, unknown>) {
  stage = 'catalog'
  await page.getByRole('button', { name: 'default', exact: true }).click()
  await page.getByRole('button', { name: 'feedback Version 1', exact: true }).click()
  await page.locator('[data-disclosure="version"] summary').press('Enter')
  assert.equal(await page.locator('.graph-version').innerText(), data.version)
  await page.getByRole('textbox', { name: 'Parameters as a JSON object' }).fill(JSON.stringify(data.input))

  stage = 'start'
  const [start] = await Promise.all([
    page.waitForResponse(text(data.origin) + api + '/graphs/feedback/runs'),
    page.getByRole('button', { name: 'Start run' }).click(),
  ])

  assert.equal(start.status(), 201)
  assert.deepEqual(start.request().postDataJSON(), { graph_version: data.version, params: data.input })
  stage = 'history-start'
  await page.getByRole('heading', { name: 'Run history' }).waitFor()
  await page.getByRole('list', { name: 'Run events' }).getByText('run.created', { exact: true }).waitFor()
  const run = text(await page.locator('.run-id').getAttribute('title'))
  assert.equal(page.url(), text(data.origin) + '/console/runs/default/' + run)
  return { run }
}

async function evidence(page: Page, review: Record<string, unknown>, data: Record<string, unknown>) {
  const item = record(review.item)
  const result = record(review.result)
  const cost = record(review.cost)
  const article = page.getByRole('article')
  await article.getByRole('heading', { name: question }).waitFor()

  assert.deepEqual(item, data.item)
  assert.equal(review.revision, data.revision)
  assert.equal(item.question, question)
  assert.equal(result.run_id, item.run_id)
  assert.equal(result.graph_version_id, item.graph_version_id)
  assert.equal(result.attempt_id, 'att_' + text(item.attempt_id))
  assert.equal(result.node_path, 'triage')
  assert.deepEqual(result.output, data.answer)
  assert.deepEqual(JSON.parse(await article.locator('pre:visible').innerText()), data.answer)
  await article.getByText(text(item.run_id), { exact: true }).waitFor()
  await article.getByText('feedback / review', { exact: true }).waitFor()
  await article.getByText(/^60 min left/u).waitFor()
  await article.getByText(/Kora verified the output schema and saved result and session digests/u).waitFor()
  stage = 'digests'
  await article.getByText('Versions and SHA-256 digests').click()
  const expected = {
    'Graph version': item.graph_version_id, Graph: item.graph_digest, Attempt: item.attempt_id,
    Source: item.source_digest, Schema: item.schema_digest, 'Result version': item.result_id,
    Result: item.result_digest, 'Session version': item.session_id, Session: item.session_digest,
    Cost: item.cost_digest, Revision: review.revision,
  }
  assert.deepEqual(await article.locator('details[open] dt:visible, details[open] dd:visible').allInnerTexts(),
    Object.entries(expected).flat())

  stage = 'cost'
  assert.equal(cost.pricing_status, 'unpriced')
  assert.equal(cost.usd_estimate, null)
  assert.equal(cost.completeness, 'partial')
  assert.equal(digest(cost), item.cost_digest)
  await article.getByText('Estimated cost unpriced · partial coverage').waitFor()
  await article.getByText('Run usage', { exact: false }).click()
  await article.getByText('fixture (api_key, partial)').waitFor()
  assert.deepEqual(await article.locator('.run-usage dt:visible, .run-usage dd:visible').allInnerTexts(), [
    'Fresh input', '50', 'Cached input', '20', 'Cache writes', '30', 'Output', '10', 'Of which reasoning', '4',
  ])
  return digest(result)
}

async function approve(page: Page, data: Record<string, unknown>) {
  const endpoint = text(data.origin) + inbox
  const item = record(data.item)
  const path = endpoint + '/' + text(item.id)
  stage = 'inbox'
  const [list] = await Promise.all([
    page.waitForResponse(endpoint),
    page.getByRole('button', { name: 'Inbox' }).click(),
  ])
  assert.equal(list.status(), 200)
  assert.deepEqual(await list.json(), { items: [item], next_cursor: null })
  stage = 'review'
  const [detail] = await Promise.all([
    page.waitForResponse(path),
    page.getByRole('button', { name: /Accept the classifications/u }).click(),
  ])
  assert.equal(detail.status(), 200)
  const saved = await evidence(page, record(await detail.json()), data)
  await page.getByRole('textbox', { name: /Feedback/u }).fill(text(data.feedback))

  stage = 'approve'
  const [receipt] = await Promise.all([
    page.waitForResponse(path + '/respond'),
    page.getByRole('button', { name: 'Approve and finish' }).click(),
  ])

  assert.equal(receipt.status(), 200)
  assert.equal(receipt.request().method(), 'POST')
  assert(await receipt.request().headerValue('x-csrf-token'))
  assert.deepEqual(receipt.request().postDataJSON(), {
    revision: data.revision, decision: 'approve', comments: data.feedback,
  })
  assert.deepEqual(await receipt.json(), { id: item.id, decision: 'approve', run_status: 'succeeded' })
  await page.getByText('Result approved. Run succeeded.').waitFor()
  return { digest: saved }
}

async function reopen(page: Page, data: Record<string, unknown>) {
  const item = record(data.item)
  const run = text(item.run_id)
  stage = 'empty-inbox'
  await page.getByRole('button', { name: 'Inbox' }).click()
  await page.getByText('No pending questions on this page.').waitFor()

  stage = 'stale'
  const stale = await page.evaluate(async ({ path, revision }) => {
    const csrf = document.cookie.split('; ').find(value => value.startsWith('__Host-kora_csrf='))?.split('=')[1]
    if (!csrf) throw new Error('Missing CSRF token')
    const response = await fetch(path, {
      method: 'POST', mode: 'same-origin', redirect: 'error', signal: AbortSignal.timeout(10_000),
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
      body: JSON.stringify({ decision: 'reject', revision }),
    })
    return { status: response.status, body: await response.text() }
  }, { path: inbox + '/' + text(item.id) + '/respond', revision: text(data.revision) })

  assert.equal(stale.status, 409)
  const error = record(record(JSON.parse(stale.body)).error)
  assert.equal(error.code, 'API006')
  assert.equal(error.message, 'This question has already been answered.')
  assert.deepEqual(error.details, {})

  stage = 'result'
  const origin = text(data.origin)
  const [result, events] = await Promise.all([
    page.waitForResponse(origin + api + '/runs/' + run + '/result'),
    page.waitForResponse(response => new URL(response.url()).pathname === api + '/runs/' + run + '/events'),
    page.goto(origin + '/console/runs/default/' + run),
  ])

  assert.equal(result.status(), 200)
  assert.deepEqual(JSON.parse(await page.locator('pre[aria-label="Output JSON"]:visible').innerText()), data.answer)
  stage = 'history'
  assert.equal(events.status(), 200)
  const body = await events.text()
  assert(!body.includes(text(data.feedback)))
  for (const value of Object.values(record(data.answer))) assert(!body.includes(text(value)))
  await page.locator('#map-review').getByText('Succeeded', { exact: true }).waitFor()
  assert.equal(await page.locator('.graph-stage path[data-wire]').count(), 1)
  const history = page.getByRole('list', { name: 'Run events' })
  const answered = history.getByRole('listitem').filter({ hasText: 'approval.responded' })
  await answered.getByText(text(data.reviewer), { exact: true }).waitFor()
  const ids = answered.getByRole('button', { name: /Event IDs and actor/u })
  await ids.press('Enter')
  assert.equal(await ids.getAttribute('aria-expanded'), 'true')
  await answered.getByText('node_' + text(item.id), { exact: true }).waitFor()
  for (const kind of ['approval.requested', 'approval.responded', 'run.succeeded']) {
    assert.equal(await history.getByText(kind, { exact: true }).count(), 1)
  }
  assert.equal(await page.getByRole('button', { name: 'Review in Inbox' }).count(), 0)
  return { digest: digest(await result.json()) }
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
      if (data.phase === 'approve') await page.clock.setFixedTime(new Date(text(data.now)))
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
      const outcome = data.phase === 'launch' ? await launch(page, data)
        : data.phase === 'approve' ? await approve(page, data) : await reopen(page, data)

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

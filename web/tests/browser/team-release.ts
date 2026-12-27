import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { mkdir, mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { promisify } from 'node:util'
import type { Browser, Page } from 'playwright'
import { accessTokenChecks } from './access-tokens.ts'
import { checkCleanup, childEnvironment, closeOwners, Ownership } from './ownership.ts'

const input = createInterface({ input: process.stdin })
const lines = input[Symbol.asyncIterator]()
let stage = 'configuration'
const stop = () => { input.close(); void closeOwners() }
process.once('SIGTERM', stop)
process.once('SIGINT', stop)

function send(type: string, fields: Record<string, string> = {}) {
  process.stdout.write(JSON.stringify({ type, ...fields }) + '\n')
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
  send('login', { nonce: text(redirect.searchParams.get('nonce')) })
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

async function openVersion(page: Page, number: 1 | 2, version: string) {
  stage = 'catalog'
  await page.getByRole('button', { name: 'default', exact: true }).press('Enter')
  await page.getByRole('button', { name: 'feedback Version ' + String(number), exact: true }).press('Enter')
  assert.equal(await page.locator('.graph-version').textContent(), version)
}

async function launch(page: Page, origin: string, version: string, params: Record<string, unknown>) {
  await openVersion(page, 2, version)
  const raw = page.getByRole('textbox', { name: 'Parameters as a JSON object' })
  const fields = await raw.count() ? [{ editor: raw, value: params }]
    : Object.entries(params).map(([name, value]) => ({ editor: page.getByRole('textbox', { name }), value }))
  for (const { editor, value } of fields) {
    assert.equal(await editor.inputValue(), '')
    await editor.fill(JSON.stringify(value))
  }
  stage = 'rollback'
  send('selected')
  assert.equal((await receive()).type, 'rolled-back')

  assert.equal(await page.locator('.graph-version').textContent(), version)
  for (const { editor, value } of fields) assert.deepEqual(JSON.parse(await editor.inputValue()), value)
  stage = 'start'
  const [start, topology] = await Promise.all([
    page.waitForResponse(origin + '/console/api/v1/namespaces/default/graphs/feedback/runs'),
    page.waitForResponse(origin + '/console/api/v1/namespaces/default/launchable-graphs/feedback/topology?graph_version=' + version),
    page.getByRole('button', { name: 'Start run' }).press('Enter'),
  ])

  assert.equal(start.status(), 201)
  assert.equal(start.request().method(), 'POST')
  assert.deepEqual(start.request().postDataJSON(), { graph_version: version, params })
  assert.equal(await start.request().headerValue('authorization'), null)
  stage = 'pinned-topology'
  const definition = record(await topology.json())
  assert.equal(topology.status(), 200)
  assert.equal(topology.request().method(), 'GET')
  assert.equal(await topology.request().headerValue('authorization'), null)
  assert.deepEqual(definition, {
    graph: 'feedback', graph_version_id: version, number: 2,
    root: { nodes: [{ id: 'triage', kind: 'agent', body: null }], edges: [] }, subgraphs: {},
  })
  await page.locator('#map-triage').waitFor()
  stage = 'accepted'
  await page.getByRole('heading', { name: 'Run history' }).waitFor()
  await page.getByRole('button', { name: 'Check for result' }).waitFor()
  const run = text(await page.locator('.run-id').textContent())
  assert.match(run, /^run_[0-9A-HJKMNP-TV-Z]{26}$/u)
  assert.equal(page.url(), origin + '/console/runs/default/' + run)
  send('started')
  assert.equal((await receive()).type, 'completed')
  return run
}

type Preview = { kind: 'inline'; answer: Record<string, unknown> } | { kind: 'redacted' } | { kind: 'session' }

async function inspectArtifact(page: Page, origin: string, run: string, expected: Preview) {
  stage = 'artifact-list'
  const dialog = page.getByRole('dialog')
  const base = origin + '/console/api/v1/namespaces/default/'
  const [list] = await Promise.all([
    page.waitForResponse(base + 'runs/' + run + '/artifacts?limit=100'),
    page.getByRole('button', { name: 'Show run artifacts' }).press('Enter'),
  ])
  const session = expected.kind === 'session'
  const row = dialog.getByRole('button', { name: session ? /session · AgentSession/u : /summary · StructuredOutput/u })
  const id = text(await row.getByText(/^art_/u).textContent())

  assert.equal(list.status(), 200)
  assert.equal(await list.request().headerValue('authorization'), null)
  assert.match(id, /^art_[0-7][0-9A-HJKMNP-TV-Z]{25}$/u)
  stage = 'artifact-detail'
  const [response] = await Promise.all([
    page.waitForResponse(base + 'artifacts/' + id),
    row.press('Enter'),
  ])
  const detail = record(await response.json())
  const preview = dialog.locator('pre[aria-label="JSON preview"]')

  assert.equal(response.status(), 200)
  assert.equal(await response.request().headerValue('authorization'), null)
  assert.equal(detail.id, id)
  assert.equal(detail.run_id, run)
  assert.equal(detail.status, 'published')
  assert.equal(detail.type_name, session ? 'AgentSession' : 'StructuredOutput')
  assert.equal(detail.preview_redacted, expected.kind === 'redacted')
  assert.equal(detail.preview_truncated, false)
  stage = 'artifact-preview'
  if (expected.kind === 'inline') {
    assert.equal(detail.preview_source, 'inline')
    assert.deepEqual(detail.preview, expected.answer)
    await dialog.getByText('Inline · Complete', { exact: true }).waitFor()
    assert.deepEqual(JSON.parse(await preview.innerText()), expected.answer)
  } else {
    assert.equal(detail.preview_source, null)
    assert.equal(detail.preview, null)
    if (session) {
      await dialog.getByText(/^(No preview was recorded|Inline previews are not recorded for AgentSession artifacts)\.$/u).waitFor()
    } else {
      await dialog.getByText('Preview redacted. Transcript access is required.', { exact: true }).waitFor()
    }
    assert.equal(await preview.count(), 0)
  }
  stage = 'artifact-digests'
  const digests = dialog.locator('dl').filter({ has: page.getByText('Contract', { exact: true }) })
  assert.deepEqual(await digests.locator('dt:visible, dd code:visible').allInnerTexts(),
    ['Contract', detail.contract_digest, 'Artifact', detail.digest, 'Payload', detail.payload_digest])
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'detached' })
  return text(detail.digest)
}

async function inspect(page: Page, origin: string, data: Record<string, unknown>) {
  const version = text(data.selected)
  if (data.run !== null) await openVersion(page, 1, text(data.restored))
  const run = data.run === null ? await launch(page, origin, version, record(data.input)) : text(data.run)
  const endpoint = origin + '/console/api/v1/namespaces/default/runs/' + run + '/result'
  stage = data.run === null ? 'reload' : 'reopen'
  const [response] = await Promise.all([
    page.waitForResponse(endpoint),
    data.run === null ? page.getByRole('button', { name: 'Reload latest' }).press('Enter')
      : page.goto(origin + '/console/runs/default/' + run),
  ])
  assert.equal(response.status(), 200)
  assert.equal(await response.request().headerValue('authorization'), null)
  const result = record(await response.json())
  const digest = createHash('sha256').update(await response.body()).digest('hex')

  stage = 'output'
  assert.equal(result.run_id, run)
  assert.equal(result.graph_version_id, version)
  assert.equal(result.status, 'succeeded')
  assert.deepEqual(result.output, data.answer)
  await page.getByRole('heading', { name: 'Output JSON' }).waitFor()
  assert.deepEqual(JSON.parse(await page.locator('pre[aria-label="Output JSON"]').innerText()), data.answer)
  stage = 'topology-outcome'
  await page.locator('#map-triage').getByText('Succeeded', { exact: true }).waitFor()
  assert.equal(await page.locator('.run-version code').innerText(), version)
  assert.equal(await page.locator('.step-overview h2').innerText(), 'triage')
  stage = 'identifiers'
  const summary = page.getByText('Run identifiers', { exact: true })
  await summary.press('Enter')
  const identifiers = page.locator('details[open]').filter({ has: summary })
  assert.deepEqual(await identifiers.locator('dt:visible, dd:visible').allInnerTexts(),
    ['Graph version', version, 'Final attempt', text(result.attempt_id)])
  const artifact = await inspectArtifact(page, origin, run, { kind: 'inline', answer: record(data.answer) })
  await inspectArtifact(page, origin, run, { kind: 'session' })
  stage = 'external-actions'
  await page.getByRole('button', { name: 'Show external actions' }).press('Enter')
  await page.getByText('No draft PR actions recorded on this page.').waitFor()
  await page.keyboard.press('Escape')
  if (data.run !== null) {
    stage = 'reopened-draft'
    await page.goto(origin + '/console/runs/default/' + text(data.draft_run))
    await page.getByRole('button', { name: 'Show external actions' }).press('Enter')
    const dialog = page.getByRole('dialog')
    const link = dialog.getByRole('link', { name: 'Open draft PR #42 on GitHub' })

    assert.equal(await link.getAttribute('href'), 'https://github.com/acme/repo/pull/42')
    assert.equal(await link.getAttribute('rel'), 'noopener noreferrer')
    assert.match(await dialog.innerText(), /Created/u)
    assert.deepEqual(await dialog.getByText('a'.repeat(40), { exact: true }).allTextContents(), ['a'.repeat(40), 'a'.repeat(40)])
    await page.keyboard.press('Escape')
  }
  send('result', { run, artifact, digest })
}

async function checkDenied(page: Page, origin: string, run: string) {
  stage = 'author'
  const path = '/console/api/v1/namespaces/default/runs/' + run + '/result'
  let requests = 0
  page.on('request', request => { if (request.url() === origin + path) requests++ })

  await page.goto(origin + '/console/runs/default/' + run)
  await page.getByText('You need transcript access in this namespace to read saved results.').waitFor()

  await page.locator('#map-triage').getByText('Succeeded', { exact: true }).waitFor()
  assert(await page.locator('.history-list li').count() > 0)
  assert.equal(requests, 0)
  assert.equal(await page.locator('pre, .output-heading').count(), 0)
  stage = 'refusal'
  const refusal = await page.evaluate(async path => {
    const response = await fetch(path, { cache: 'no-store', signal: AbortSignal.timeout(10_000) })
    return { status: response.status, id: response.headers.get('x-request-id'), body: await response.text() }
  }, path)
  assert.equal(refusal.status, 403)
  stage = 'refusal-body'
  assert.match(text(refusal.id), /^[0-9A-HJKMNP-TV-Z]{26}$/u)
  assert.deepEqual(JSON.parse(refusal.body), {
    error: {
      code: 'API005', message: 'Operation is forbidden.', location: null,
      retryable: false, details: {}, request_id: refusal.id,
    },
  })
  assert.equal(requests, 1)
  const artifact = await inspectArtifact(page, origin, run, { kind: 'redacted' })
  send('denied', { artifact })
}

async function visit(browser: Browser, origin: string, action: (page: Page) => Promise<void>) {
  const context = await browser.newContext({ serviceWorkers: 'block' })
  context.setDefaultTimeout(10_000)
  try {
    const page = await context.newPage()
    let errors = 0
    const redirects: string[] = []
    page.on('pageerror', () => { errors++ })
    page.on('request', request => {
      if (new URL(request.url()).origin === origin) return
      if (request.redirectedFrom()?.url() !== origin + '/api/v1/auth/oidc/login' || redirects.length) errors++
      else redirects.push(request.url())
    })
    page.on('response', response => { if (new URL(response.url()).origin !== origin) errors++ })
    const authorization = await signIn(page, origin)
    await action(page)

    stage = 'sign-out'
    await page.getByRole('button', { name: 'Sign out', exact: true }).click()
    await page.getByText('Sign in to view this run’s events.').waitFor()
    stage = 'clear-page'
    assert.equal(await page.locator('pre, [data-personal], .history-list, .graph-stage, .step-overview').count(), 0)
    assert(await page.evaluate(() => sessionStorage.length === 0 && localStorage.length === 0))
    stage = 'browser-errors'
    assert.equal(errors, 0)
    stage = 'issuer-redirect'
    assert.deepEqual(redirects, [authorization])
    stage = 'context-close'
  } finally {
    await context.close()
  }
}

async function journey(home: string, data: Record<string, unknown>) {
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
    await visit(browser, origin, async page => {
      if (data.run === null) {
        stage = 'access-tokens'
        await accessTokenChecks(page, origin)
      }
      await inspect(page, origin, data)
    })
    if (data.run !== null) await visit(browser, origin, page => checkDenied(page, origin, text(data.run)))
    stage = 'cleanup'
  } finally {
    checkCleanup(await owner.close())
  }
}

try {
  const data = await receive()
  const home = await mkdtemp(join(tmpdir(), 'kora-team-'))
  try {
    await journey(home, data)
  } finally {
    await rm(home, { recursive: true, force: true })
  }
  send('closed')
} catch (error) {
  if (error instanceof Error && /certificate/iu.test(error.message)) stage = 'certificate'
  send('failed', { stage })
  process.exitCode = 1
} finally {
  input.close()
  process.stdin.pause()
  await closeOwners()
  process.removeListener('SIGINT', stop)
  process.removeListener('SIGTERM', stop)
}

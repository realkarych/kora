import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { once } from 'node:events'
import { mkdir, writeFile } from 'node:fs/promises'
import { createServer } from 'node:net'
import { join } from 'node:path'
import { createInterface } from 'node:readline'
import { promisify } from 'node:util'
import type { Browser, BrowserContext, CDPSession, Locator, Page, Request, Response } from 'playwright'
import { ArtifactLimit } from './artifacts.ts'
import { navigationResponse, type ReadResponse } from './navigation-response.ts'
import { checkLogo } from './page.ts'
import { checkChoices, checkSessionEditor, checkShortName, chooseRun } from './session-run.ts'
import { checkCleanup, childEnvironment, closeOwners, Ownership } from './ownership.ts'

type Document = Record<string, unknown>
type Theme = 'light' | 'dark'
type HistoryTimeZone = 'UTC' | 'Europe/Moscow'
type PageRead = { response: Response; body: Document }
type RouteClass = 'access' | 'session' | 'timeline' | 'asset' | 'event' | 'canonical' | 'signIn' | 'signOut'
type SignInStep = 'start' | 'open-page' | 'navigate' | 'redemption' | 'redirect-headers'
  | 'fetch-metadata' | 'document-headers' | 'cookies' | 'cookie-visibility'
  | 'event-response' | 'event-headers' | 'event-selector' | 'latest-dom'
  | 'clean-page' | 'open-replay' | 'replay-navigation' | 'replay-response' | 'close-replay'
  | 'canonical-cookie' | 'complete'
type PageSelection = 'earlier' | 'latest'
type PaginationStep = 'start' | 'focus-account' | 'tab-sign-out' | 'tab-reload' | 'tab-earlier'
  | 'restored-focus' | 'append-event' | 'complete'
  | `${PageSelection}-${'enter' | 'response' | 'headers' | 'selector' | 'dom'}`
type HeldReadDelivery = 'unobserved' | 'finished' | 'failed' | 'deadline'
type BodyCaptureStep = 'response-pause' | 'response-finish' | 'response-metadata' | 'body-acquisition'
  | 'response-continuation' | 'body-validation'
type BodyCaptureRefusal = BodyCaptureStep | 'response-pause-deadline' | 'response-finish-deadline'
type ReadRefusal = BodyCaptureRefusal
  | 'observer-setup' | 'unexpected-interception' | 'response-match' | 'response-match-deadline'
  | 'response-agreement' | 'exercise' | 'request-settlement' | 'detach'
type LatestReadEvidence = {
  firstRequest: 'unobserved' | 'latest' | 'earlier' | 'other'
  firstRequestStart: 'unobserved' | 'before-action' | 'after-action-start'
  repetition: 'unobserved' | 'single-observed' | 'repeated'
  playwrightResponse: 'unobserved' | 'matched-first-request' | 'deadline' | 'refused'
  captureStep: 'unobserved' | BodyCaptureStep | 'complete'
  captureRefusal: 'unobserved' | BodyCaptureRefusal
  captureAgreement: 'unobserved' | 'same-url' | 'different-url'
  firstRefusal: 'unobserved' | ReadRefusal
  detach: 'unobserved' | 'started' | 'settled' | 'refused'
}

const browserTimeoutMs = 10000
const pageByteLimit = 1024 * 1024
const fixtureTime = '2026-10-20T22:30:00.123456Z'
const eventLabels = {
  UTC: '20 Oct 2026, 22:30:00 GMT',
  'Europe/Moscow': '21 Oct 2026, 01:30:00 GMT+3',
} satisfies Record<HistoryTimeZone, string>
const input = createInterface({ input: process.stdin, crlfDelay: Infinity })
const lines = input[Symbol.asyncIterator]()

function object(value: unknown): Document {
  assert(value !== null && typeof value === 'object' && !Array.isArray(value))
  return value as Document
}

function string(value: unknown): string {
  assert(typeof value === 'string')
  return value
}

function pageItems(document: Document): Document[] {
  assert(Array.isArray(document.items))
  return (document.items as unknown[]).map(object)
}

async function receive(): Promise<Document> {
  const next = await lines.next()
  assert(next.done === false && Buffer.byteLength(next.value) <= 65536)
  const message: unknown = JSON.parse(next.value)
  return object(message)
}

function send(message: Document): void {
  process.stdout.write(`${JSON.stringify(message)}\n`)
}

const bootstrap = await receive()
const origin = string(bootstrap.origin)
const output = string(bootstrap.output)
const root = string(bootstrap.root)
const authority = string(bootstrap.authority)
const accessOnly = bootstrap.journey === 'access'
const namespace = accessOnly ? undefined : string(bootstrap.namespace)
const run = accessOnly ? undefined : string(bootstrap.run_id)
const navigating = bootstrap.journey === 'navigation'
const scheduled = bootstrap.journey === 'scheduled' || navigating
const retryOnly = bootstrap.journey === 'retry'
const attemptHistory = bootstrap.journey === 'attempt'
const singleRun = scheduled || retryOnly || attemptHistory
const empty = singleRun || accessOnly ? undefined : string(bootstrap.empty_run)
const denied = singleRun || accessOnly ? undefined : string(bootstrap.denied_run)
const timeline = accessOnly ? '/console/session' : `/console/runs/${string(namespace)}/${string(run)}`
const eventPath = accessOnly ? '' : `/console/api/v1/namespaces/${string(namespace)}/runs/${string(run)}/events`
const knownScopes = namespace === undefined || run === undefined ? [] : singleRun ? [[namespace, run] as const] : [
  [namespace, run], [namespace, string(empty)], ['installed_browser_denied', string(denied)],
  [namespace, 'run_00000000000000000000000000'],
] as const
const knownEventPaths = new Set(knownScopes.map(([ns, run]) =>
  `/console/api/v1/namespaces/${ns}/runs/${run}/events`))
const knownTimelinePaths = new Set(knownScopes.map(([ns, run]) =>
  `/console/runs/${ns}/${run}`))

const absentRun = 'run_00000000000000000000000000'
if (accessOnly) knownEventPaths.add(`/console/api/v1/namespaces/account_1/runs/${absentRun}/events`)

if (scheduled || retryOnly) {
  const target = scheduled ? string(pageItems(object(bootstrap.other_page))[0]?.run_id) : string(bootstrap.empty_run)
  knownEventPaths.add(`/console/api/v1/namespaces/${string(namespace)}/runs/${target}/events`)
  knownTimelinePaths.add(`/console/runs/${string(namespace)}/${target}`)
}

const canonical = accessOnly ? undefined : object(bootstrap.page)
const canonicalCursor = scheduled || !canonical ? null : string(canonical.next_cursor)
let canonicalRows = canonical ? pageItems(canonical) : []
const canonicalEarlierRows = scheduled || accessOnly ? [] : pageItems(object(bootstrap.earlier_page))

const latestRead: LatestReadEvidence = {
  firstRequest: 'unobserved',
  firstRequestStart: 'unobserved',
  repetition: 'unobserved',
  playwrightResponse: 'unobserved',
  captureStep: 'unobserved',
  captureRefusal: 'unobserved',
  captureAgreement: 'unobserved',
  firstRefusal: 'unobserved',
  detach: 'unobserved',
}

const evidence = {
  status: 'failed',
  stage: 'certificate',
  checks: [] as string[],
  sessionReads: { started: 0, settled: 0, confirmed: 0 },
  timers: { deadlines: 0, removed: 0, loading: 0, polls: 0, fired: 0, remaining: 0 },
  diagnostics: { pageError: 0, warning: 0, error: 0, validatedReadTerminations: 0 },
  nativeSignIn: {
    step: 'start' as SignInStep,
    failedStep: null as SignInStep | null,
    eventFinished: false,
    eventFailed: false,
  },
  pagination: {
    step: 'start' as PaginationStep,
    failedStep: null as PaginationStep | null,
    contextSettled: false,
    ownerSettled: false,
    latestRead,
    earlierRead: { ...latestRead },
  },
  sharedSession: { delivery: 'unobserved' as HeldReadDelivery, staleCheckReached: false },
  routes: {} as Partial<Record<RouteClass, number[]>>,
}
const cancellation = new AbortController()
const stop = (): void => { cancellation.abort(); input.close(); void closeOwners() }
process.once('SIGTERM', stop)
process.once('SIGINT', stop)
const limits = new ArtifactLimit(output, stop)

function stage(next: string): void {
  evidence.checks.push(evidence.stage)
  evidence.stage = next
  assert(!cancellation.signal.aborted)
}

function signInStep(step: SignInStep): void {
  if (evidence.stage === 'native-sign-in') evidence.nativeSignIn.step = step
}

function paginationStep(step: PaginationStep): void {
  if (evidence.stage === 'pagination') evidence.pagination.step = step
}

async function profile(name: string, trust: boolean): Promise<Ownership> {
  const home = join(root, name)
  const paths = {
    HOME: home,
    XDG_CONFIG_HOME: join(home, '.config'),
    XDG_DATA_HOME: join(home, '.local', 'share'),
    XDG_CACHE_HOME: join(home, '.cache'),
    XDG_RUNTIME_DIR: join(home, 'runtime'),
  }
  for (const path of Object.values(paths)) await mkdir(path, { recursive: true, mode: 0o700 })
  const database = join(paths.XDG_DATA_HOME, 'pki', 'nssdb')
  await mkdir(database, { recursive: true, mode: 0o700 })
  if (trust) {
    const certutil = async (args: string[]): Promise<void> => {
      await promisify(execFile)('/usr/bin/certutil', args, {
        env: { PATH: '/usr/bin:/bin', HOME: home, LANG: 'C.UTF-8' },
        timeout: 5000, maxBuffer: 8192,
      })
    }
    await certutil(['-N', '-d', `sql:${database}`, '--empty-password'])
    await certutil(['-A', '-d', `sql:${database}`, '-n', 'Kora local browser fixture',
      '-t', 'C,,', '-i', authority])
  }
  const owner = new Ownership(undefined, {
    browserEnvironment: { ...childEnvironment(), ...paths, TMPDIR: home },
  })
  owner.origin = origin
  return owner
}

async function checkUntrustedCertificate(): Promise<void> {
  const owner = await profile('untrusted-chromium', false)
  try {
    const browser = await owner.startBrowser()
    const context = await browser.newContext({ serviceWorkers: 'block' })
    try {
      const page = await context.newPage()
      let httpResponses = 0
      page.on('response', () => { httpResponses++ })
      await assert.rejects(page.goto(origin + timeline, { timeout: 10000 }), /ERR_CERT_AUTHORITY_INVALID/u)
      assert.equal(httpResponses, 0)
    } finally {
      await context.close()
    }
  } finally {
    checkCleanup(await owner.close())
  }
}

async function checkSecondAuthority(page: Page, owner: Ownership): Promise<void> {
  let connections = 0
  const listener = createServer(socket => { connections++; socket.destroy() })
  listener.listen(0, '127.0.0.1')
  await once(listener, 'listening')
  try {
    const address = listener.address()
    assert(address && typeof address !== 'string')
    const denied = owner.proxy.denied
    await assert.rejects(page.goto(`https://127.0.0.1:${String(address.port)}/`, {
      timeout: 10000,
    }), /ERR_TUNNEL_CONNECTION_FAILED/u)
    assert.equal(connections, 0)
    assert(owner.proxy.denied > denied)
  } finally {
    const closed = once(listener, 'close')
    listener.close()
    await closed
  }
}

const expectedRefusals = attemptHistory ? ['attempt-denied:event:403'] : retryOnly || navigating ? [] : accessOnly ? ['account-missing:event:404', 'stale-grants:access:422'] : scheduled ? [
  'grant-focus:event:403', 'grant-recheck:event:403', 'grant-reload:event:403', 'grant-session:event:403',
] : [
  'native-sign-in:signIn:401',
  'native-sign-in:canonical:401',
  'denied-and-missing:event:403',
  'denied-and-missing:event:404',
  'expired-authority:event:401',
  'revoked-authority:event:401',
].sort()
const accessPath = '/api/v1/auth/current-session'
const offlineReads = attemptHistory ? ['offline:event'] : navigating ? [] : accessOnly ? ['offline:access']
  : scheduled ? ['offline:event', 'offline-grant:event'] : retryOnly ? [
    'offline:event', 'offline-editor:event', 'offline-editor:access', 'offline-opener:event', 'offline-opener:access',
  ] : []
const expectedAborts = [...offlineReads, ...(attemptHistory ? ['attempt-cancel:event', 'attempt-refocus:event', 'attempt-superseded:event'] : retryOnly ? ['paged-navigation:event'] : navigating ? [] : accessOnly ? ['account-next:access', 'no-run-sign-out:access']
  : scheduled ? ['grant-focus:event'] : ['obsolete-read:event', 'sign-out:event'])].sort()
const httpRefusals = new Set<string>()
const consoleRefusals = new Set<string>()
const requestAborts = new Set<string>()
const expectedRequests = new WeakMap<Request, string>()
const abortedRequests = new WeakSet<Request>()
const responseStatuses = new WeakMap<Request, number>()
const pendingReads = new WeakMap<Page, Map<Request, EventTarget>>()
const validatedReads = new WeakSet<Request>()
const accessReads = new WeakMap<Page, Request>()
const pendingAccess = new Map<Page, Request>()
type DiagnosticContext = { phase: string; route: RouteClass | 'other'; status: number }
const postResponseAborts = new Map<Request, DiagnosticContext>()
const unexpected = new Map<string, DiagnosticContext>()

function rejectDiagnostic(kind: string, route: RouteClass | undefined, status = 0): void {
  unexpected.set(kind, { phase: evidence.stage, route: route ?? 'other', status })
}

function remember(received: Set<string>, receipt: string): void {
  if (received.has(receipt)) rejectDiagnostic('duplicate-diagnostic', undefined)
  received.add(receipt)
}

function routeClass(url: string): RouteClass | undefined {
  if (!url.startsWith(`${origin}/`)) return undefined
  const path = new URL(url).pathname
  if (/^\/api\/v1\/auth\/session\/[0-9a-f]{64}$/u.test(path)) return 'signIn'
  if (path === '/api/v1/auth/current-session') return 'access'
  if (path === '/console/session') return 'session'
  if (path === '/api/v1/auth/session') return 'signOut'
  if (path === eventPath.replace('/console', '')) return 'canonical'
  if (knownEventPaths.has(path)) return 'event'
  if (knownTimelinePaths.has(path)) return 'timeline'
  if (/^\/assets\/[A-Za-z0-9_.-]+\.(?:js|css|woff2)$/u.test(path)) return 'asset'
  return undefined
}

function watchSafeDiagnostics(page: Page): void {
  const pending = new Map<Request, EventTarget>()
  pendingReads.set(page, pending)
  const settle = (request: Request): void => {
    if (pendingAccess.get(page) === request) {
      pendingAccess.delete(page)
      evidence.sessionReads.settled++
    }
    const terminal = pending.get(request)
    pending.delete(request)
    terminal?.dispatchEvent(new Event('settled'))
  }
  page.on('request', request => {
    if (routeClass(request.url()) === 'access') {
      if (pendingAccess.has(page) || !isPageRead(request, accessPath)) rejectDiagnostic('parallel-read', 'access')
      pendingAccess.set(page, request)
      evidence.sessionReads.started++
      pending.set(request, new EventTarget())
      return
    }
    if (routeClass(request.url()) !== 'event') return
    if (pending.size < 128) pending.set(request, new EventTarget())
    else rejectDiagnostic('request-overflow', 'event')
  })
  page.on('close', () => {
    if (pendingAccess.has(page)) rejectDiagnostic('unsettled-page', 'access')
  })
  page.on('pageerror', () => {
    evidence.diagnostics.pageError++
    rejectDiagnostic('page-error', undefined)
  })
  page.on('console', message => {
    const type = message.type()
    if (type !== 'warning' && type !== 'error') return
    evidence.diagnostics[type]++
    const route = routeClass(message.location().url)
    const status = [401, 403, 404, 422].find(value =>
      message.text().startsWith(`Failed to load resource: the server responded with a status of ${String(value)} (`))
    if (type === 'error' && offlineReads.includes(`${evidence.stage}:${route ?? 'other'}`)
      && message.text() === 'Failed to load resource: net::ERR_INTERNET_DISCONNECTED') {
      remember(consoleRefusals, `${evidence.stage}:${route ?? 'other'}`)
      return
    }
    const receipt = `${evidence.stage}:${route ?? 'other'}:${String(status ?? 0)}`
    if (type === 'error' && expectedRefusals.includes(receipt)) remember(consoleRefusals, receipt)
    else rejectDiagnostic('console-diagnostic', route, status)
  })
  page.on('response', response => {
    const route = routeClass(response.url())
    const status = response.status()
    responseStatuses.set(response.request(), status)
    if (route === 'access') {
      accessReads.set(page, response.request())
      if ('x-kora-inbox' in response.headers()) rejectDiagnostic('unexpected-team-inbox', route, status)
    }
    if (route === undefined) {
      rejectDiagnostic('http-route', route, status)
      return
    }
    const statuses = evidence.routes[route] ??= []
    if (statuses.length < 128) statuses.push(status)
    const expected = route === 'signIn' ? 303 : route === 'signOut' ? 204 : 200
    const receipt = `${evidence.stage}:${route}:${String(status)}`
    if (expectedRefusals.includes(receipt)) remember(httpRefusals, receipt)
    else if (status !== expected || route === 'canonical') rejectDiagnostic('http-status', route, status)
  })
  page.on('requestfinished', request => {
    settle(request)
    if (evidence.stage === 'native-sign-in' && routeClass(request.url()) === 'event') {
      evidence.nativeSignIn.eventFinished = true
    }
  })
  page.on('requestfailed', request => {
    settle(request)
    const route = routeClass(request.url())
    if (evidence.stage === 'native-sign-in' && route === 'event') evidence.nativeSignIn.eventFailed = true
    const receipt = expectedRequests.get(request)
    const status = responseStatuses.get(request)
    if (offlineReads.includes(`${evidence.stage}:${route ?? 'other'}`) && status === undefined
      && request.failure()?.errorText === 'net::ERR_INTERNET_DISCONNECTED') {
      remember(requestAborts, `${evidence.stage}:${route ?? 'other'}`)
    } else if ((route !== 'event' && route !== 'access') || request.failure()?.errorText !== 'net::ERR_ABORTED') {
      rejectDiagnostic('request-failure', route, status)
    } else if (receipt !== undefined) {
      if (!abortedRequests.has(request)) {
        remember(requestAborts, receipt)
        abortedRequests.add(request)
      }
    } else if (status !== undefined && postResponseAborts.size < 128) {
      postResponseAborts.set(request, { phase: evidence.stage, route, status })
    } else rejectDiagnostic('request-failure', route, status)
  })
}

function checkDiagnostics(): void {
  for (const [request, event] of postResponseAborts) {
    if (validatedReads.has(request)) evidence.diagnostics.validatedReadTerminations++
    else unexpected.set('unvalidated-read-termination', event)
  }
  for (const [kind, { phase, route, status }] of unexpected) {
    evidence.checks.push(`${kind}:${phase}:${route}:${String(status)}`)
  }
  assert.deepEqual([...unexpected.values()], [])
  assert.equal(pendingAccess.size, 0)
  assert.equal(evidence.sessionReads.started, evidence.sessionReads.settled)
  const failedAccess = accessOnly ? ['account-next:access', 'no-run-sign-out:access', 'offline:access'] : retryOnly ? ['offline-editor:access', 'offline-opener:access'] : []
  for (const receipt of failedAccess) assert(requestAborts.has(receipt))
  assert.equal(evidence.sessionReads.confirmed + failedAccess.length, evidence.sessionReads.started)
  assert.deepEqual([...httpRefusals].sort(), expectedRefusals)
  assert.deepEqual([...consoleRefusals].sort(), [...offlineReads, ...expectedRefusals].sort())
  assert.deepEqual([...requestAborts].sort(), expectedAborts)
  evidence.checks.push('expected-browser-diagnostics')
}

function isPageRead(request: Request, path: string): boolean {
  const url = new URL(request.url())
  return url.origin === origin && url.pathname === path && request.method() === 'GET'
}

function waitEventPage(page: Page, path = eventPath): Promise<Response> {
  return page.waitForResponse(response => isPageRead(response.request(), path))
}

function recordReadRefusal(observation: LatestReadEvidence | undefined, refusal: ReadRefusal): void {
  if (observation?.firstRefusal === 'unobserved') observation.firstRefusal = refusal
}

function observingRead(
  observation: LatestReadEvidence | undefined,
): observation is LatestReadEvidence & { detach: 'unobserved' } {
  return observation?.detach === 'unobserved'
}

async function detachReadObserver(
  devtools: CDPSession, observations: LatestReadEvidence[], readFailed: boolean,
): Promise<void> {
  for (const observation of observations) observation.detach = 'started'
  try {
    await devtools.detach()
    for (const observation of observations) observation.detach = 'settled'
  } catch (error) {
    evidence.checks.push('read-observer-detach-refused')
    for (const observation of observations) {
      observation.detach = 'refused'
      recordReadRefusal(observation, 'detach')
    }
    if (!readFailed) throw error
  }
}

type Pause = {
  requestId: string
  request: { method: string; url: string }
  responseStatusCode?: number
  responseHeaders?: { name: string; value: string }[]
}
type Exercise = (response: Promise<PageRead>, began: number) => Promise<Response>
type ReadPage = (exercise: Exercise, observation?: LatestReadEvidence, held?: () => Promise<void>) => Promise<void>
type Capture = {
  mode: 'pause' | 'finish'
  held?: () => Promise<void>
  record?: (request: Request) => void
  accept?: (response: ReadResponse) => void
  observation?: LatestReadEvidence
}

async function observePageBody(
  devtools: CDPSession, capture: Capture, observation: LatestReadEvidence | undefined,
): Promise<{ url: string; body: Document }> {
  let metadataRefusal: Error | undefined
  let captureDeadline: Error | undefined
  const received = new Promise<ReadResponse>((resolve, reject) => {
    capture.accept = response => {
      const { status, length } = response
      if (status !== 200 || !Number.isSafeInteger(length) || length < 1 || length > pageByteLimit) {
        metadataRefusal = new Error('Unexpected event response metadata')
        reject(metadataRefusal)
      } else resolve(response)
    }
  })
  const timeout = AbortSignal.timeout(browserTimeoutMs)
  let step: BodyCaptureStep = `response-${capture.mode}`
  const advance = (next: BodyCaptureStep) => {
    step = next
    if (observingRead(observation)) observation.captureStep = next
  }
  advance(step)
  try {
    const { requestId, url, length } = await Promise.race([received, once(timeout, 'abort').then(() => {
      captureDeadline = new Error('Event response capture deadline')
      throw captureDeadline
    })])
    advance('body-acquisition')
    const method = capture.mode === 'pause' ? 'Fetch.getResponseBody' : 'Network.getResponseBody'
    const wire = await devtools.send(method, { requestId })
    if (capture.mode === 'pause') {
      if (capture.held) await capture.held()
      advance('response-continuation')
      await devtools.send('Fetch.continueResponse', { requestId })
    }
    advance('body-validation')
    const bytes = Buffer.from(wire.body, wire.base64Encoded ? 'base64' : 'utf8')
    assert.equal(bytes.length, length)
    const document: unknown = JSON.parse(bytes.toString('utf8'))
    const body = object(document)
    if (observingRead(observation)) observation.captureStep = 'complete'
    return { url, body }
  } catch (error) {
    if (error === metadataRefusal && metadataRefusal !== undefined) advance('response-metadata')
    if (observingRead(observation)) {
      const refusal: BodyCaptureRefusal = error === captureDeadline && captureDeadline !== undefined
        ? `response-${capture.mode}-deadline` : step
      observation.captureRefusal = refusal
      recordReadRefusal(observation, refusal)
    }
    throw error
  }
}

async function withPageReads(
  page: Page, path: string, use: (read: ReadPage) => Promise<void>, mode: Capture['mode'] = 'pause',
): Promise<void> {
  const capture: Capture = { mode }
  const observations: LatestReadEvidence[] = []
  const refusal = new AbortController()
  const devtools = await page.context().newCDPSession(page)
  const unexpectedRead = () => {
    if (refusal.signal.aborted) return
    recordReadRefusal(capture.observation, 'unexpected-interception')
    evidence.checks.push('unexpected-page-interception')
    refusal.abort()
  }
  const prefix = origin + path + '?'
  const record = (request: Request) => {
    if (request.url().startsWith(prefix) && request.method() !== 'GET') {
      unexpectedRead()
      return
    }
    if (!isPageRead(request, path)) return
    if (capture.record) capture.record(request)
    else unexpectedRead()
  }
  const acceptResponse = (response: ReadResponse) => {
    const accept = capture.accept
    delete capture.accept
    if (!accept) unexpectedRead()
    else accept(response)
  }
  const pause = (event: Pause) => {
    if (event.request.method !== 'GET' || !event.request.url.startsWith(prefix)) {
      unexpectedRead()
      return
    }
    const length = Number(event.responseHeaders?.find(header => header.name.toLowerCase() === 'content-length')?.value)
    acceptResponse({ requestId: event.requestId, url: event.request.url, status: event.responseStatusCode, length })
  }
  const navigation = navigationResponse(prefix, acceptResponse, unexpectedRead)
  let failed = true
  let active: Promise<void> | undefined
  page.on('request', record)
  try {
    if (mode === 'finish') {
      devtools.on('Network.responseReceived', navigation.received)
      devtools.on('Network.loadingFinished', navigation.finished)
      await devtools.send('Network.enable', { maxResourceBufferSize: pageByteLimit, maxTotalBufferSize: pageByteLimit * 2 })
    } else {
      devtools.on('Fetch.requestPaused', pause)
      await devtools.send('Fetch.enable', {
        patterns: [{ urlPattern: origin + path + '\\?*', requestStage: 'Response' }],
      })
    }
    assert(!refusal.signal.aborted)
    const interrupted = once(refusal.signal, 'abort').then(() => { throw new Error('Unexpected page interception') })
    const read: ReadPage = async (exercise, observation, held) => {
      assert(!refusal.signal.aborted && !capture.record && !capture.accept)
      if (held) {
        assert.equal(mode, 'pause')
        capture.held = held
      }
      if (observation) {
        observations.push(observation)
        capture.observation = observation
      }
      try {
        await exercisePageRead(page, devtools, capture, exercise, observation, unexpectedRead)
        assert(!capture.accept)
      } finally {
        delete capture.record
        delete capture.accept
        delete capture.observation
        delete capture.held
      }
    }
    active = use(read)
    await Promise.race([active, interrupted])
    failed = false
  } finally {
    try {
      await detachReadObserver(devtools, observations, failed)
    } finally {
      page.off('request', record)
      devtools.off('Fetch.requestPaused', pause)
      devtools.off('Network.responseReceived', navigation.received)
      devtools.off('Network.loadingFinished', navigation.finished)
      if (refusal.signal.aborted && active) await Promise.allSettled([active])
    }
  }
  assert(!refusal.signal.aborted)
}

function checkPageRead(page: Page, exercise: Exercise, path = eventPath): Promise<void> {
  return withPageReads(page, path, read => read(exercise))
}

async function exercisePageRead(
  page: Page, devtools: CDPSession, capture: Capture, exercise: Exercise,
  observation: LatestReadEvidence | undefined, unexpectedRead: () => void,
): Promise<void> {
  const pending = pendingReads.get(page)
  const starts: { request: Request | null; repeated: boolean } = { request: null, repeated: false }
  let actionStarted = false
  capture.record = (request: Request) => {
    if (starts.request !== null) {
      starts.repeated = true
      if (observation !== undefined) observation.repetition = 'repeated'
      unexpectedRead()
      return
    }
    starts.request = request
    if (observation !== undefined) {
      const selector = new URL(request.url()).searchParams
      const limits = selector.getAll('limit')
      const cursors = selector.getAll('cursor')
      observation.firstRequest = 'other'
      if (limits.length === 1 && limits[0] === '20') {
        if (cursors.length === 0) observation.firstRequest = 'latest'
        if (cursors.length === 1 && cursors[0] === canonicalCursor) observation.firstRequest = 'earlier'
      }
      observation.firstRequestStart = actionStarted ? 'after-action-start' : 'before-action'
      observation.repetition = 'single-observed'
    }
    if (!actionStarted) unexpectedRead()
  }
  let readStep: ReadRefusal = 'observer-setup'
  try {
    assert(pending !== undefined && pending.size === 0)
    const response = page.waitForResponse(response => {
      const matched = response.request() === starts.request
      if (matched && observingRead(observation)) observation.playwrightResponse = 'matched-first-request'
      return matched
    })
    if (observation !== undefined) {
      void response.catch((error: unknown) => {
        if (observingRead(observation)) {
          const deadline = error instanceof Error && error.name === 'TimeoutError'
          observation.playwrightResponse = deadline ? 'deadline' : 'refused'
          recordReadRefusal(observation, deadline ? 'response-match-deadline' : 'response-match')
        }
      })
    }
    const observed = Promise.all([response, observePageBody(devtools, capture, observation)]).then(([response, captured]) => {
      const responseUrl = response.url()
      if (observingRead(observation)) {
        observation.captureAgreement = responseUrl === captured.url ? 'same-url' : 'different-url'
        if (observation.captureAgreement === 'different-url') recordReadRefusal(observation, 'response-agreement')
      }
      assert.equal(responseUrl, captured.url)
      return { response, body: captured.body }
    })
    readStep = 'exercise'
    actionStarted = true
    const [exercised] = await Promise.all([exercise(observed, Date.now()), observed])
    readStep = 'request-settlement'
    const request = exercised.request()
    const terminal = pending.get(request)
    if (terminal !== undefined) {
      await once(terminal, 'settled', { signal: AbortSignal.timeout(browserTimeoutMs) })
    }
    assert(!starts.repeated && request === starts.request)
    validatedReads.add(request)
  } catch (error) {
    recordReadRefusal(observation, readStep)
    throw error
  }
}

const rows = (page: Page) => page.locator('.history-list ol > li')
const inspectStep = (row: Locator, id: string) => row.getByRole('button', { name: 'Inspect step for ' + id, exact: true })
const refresh = (page: Page) => page.getByRole('button', { name: 'Reload latest' })
const earlier = (page: Page) => page.getByRole('button', { name: 'Earlier events' })
const signOut = (page: Page) => page.getByRole('button', { name: 'Sign out' })

async function assertPageResponse(response: Response, cursor: string | null): Promise<void> {
  const selection: PageSelection = cursor === null ? 'latest' : 'earlier'
  signInStep('event-headers')
  paginationStep(`${selection}-headers`)
  assert.equal(response.status(), 200)
  assert.match(string(await response.headerValue('cache-control')), /no-store/iu)
  signInStep('event-selector')
  paginationStep(`${selection}-selector`)
  const query = new URL(response.url()).searchParams
  assert.deepEqual(query.getAll('limit'), ['20'])
  assert.deepEqual(query.getAll('cursor'), cursor === null ? [] : [cursor])
}

async function assertTime(time: Locator, datetime: string, label: string): Promise<void> {
  assert(await time.isVisible())
  assert.equal(await time.getAttribute('datetime'), datetime)
  assert.equal(string(await time.textContent()).replace(/ GMT\+0$/u, ' GMT'), label)
}

function eventCodes(event: Document): string[] {
  const id = string(event.id)
  const path = event.node_path
  return path === null || path === undefined ? [id] : [string(path), id]
}

async function assertPageRows(page: Page, expected: Document[], timeZone: HistoryTimeZone): Promise<void> {
  const first = expected[0]
  if (first !== undefined) {
    await rows(page).first().getByText(string(first.id), { exact: true }).waitFor({ state: 'visible' })
  }
  assert.equal(await rows(page).count(), expected.length)
  for (const [index, event] of expected.entries()) {
    const row = rows(page).nth(index)
    const actor = object(event.actor)
    const timestamp = string(event.at)
    if (!scheduled) assert.equal(timestamp, fixtureTime)
    await assertTime(row.locator(':scope > time'), timestamp,
      scheduled ? observationLabel(Date.parse(timestamp), timeZone) : eventLabels[timeZone])
    const details = row.locator(':scope > div').first()
    assert.equal(await details.locator(':scope > strong').textContent(), event.kind)
    const identities = [event.node_instance_id, event.attempt_id]
      .filter(value => value !== null).map(string)
    assert.deepEqual(await details.locator(':scope > code').allTextContents(), [...eventCodes(event), ...identities])
    const attribution = row.locator(':scope > div').last()
    if (actor.kind === 'system') {
      assert.equal(await attribution.textContent(), `${string(actor.component)} (system)`)
      assert.equal(await attribution.locator('code, bdi').count(), 0)
    } else {
      assert.deepEqual(await attribution.locator(':scope > bdi').allTextContents(), [actor.owner])
      assert.deepEqual(await attribution.locator(':scope > code').allTextContents(), [actor.token_id])
      assert.equal(await attribution.textContent(), `${string(actor.owner)} (${string(actor.kind)})${string(actor.token_id)}`)
    }
  }
}

function observationLabel(observed: number, timeZone: HistoryTimeZone): string {
  const date = new Date(observed)
  const day = date.toLocaleDateString('en-GB', { timeZone, day: '2-digit', month: 'short', year: 'numeric' })
  const clock = date.toLocaleTimeString('en-GB', {
    timeZone, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
  })
  return `${day}, ${clock} ${timeZone === 'UTC' ? 'GMT' : 'GMT+3'}`
}

async function assertRenderedPage(
  page: Page, body: Document, expected: Document[], began: number, timeZone: HistoryTimeZone = 'UTC',
): Promise<void> {
  const events = pageItems(body)
  assert.deepEqual(events, expected)
  await page.locator('.history-list ol[aria-busy=false]').waitFor({ state: 'visible' })
  await assertPageRows(page, expected, timeZone)
  const datetime = string(body.observed_at)
  const observed = Date.parse(datetime)
  assert(began <= observed && observed <= Date.now())
  const observation = page.locator('.timeline-observed time')
  await observation.waitFor({ state: 'visible' })
  await assertTime(observation, datetime, observationLabel(observed, timeZone))
}

async function latest(
  page: Page, { response, body }: PageRead, began: number, timeZone: HistoryTimeZone = 'UTC',
): Promise<void> {
  await assertPageResponse(response, null)
  signInStep('latest-dom')
  paginationStep('latest-dom')
  await assertRenderedPage(page, body, canonicalRows, began, timeZone)
  assert.equal(await earlier(page).isVisible(), !scheduled)
}

async function signIn(
  page: Page, context: BrowserContext, url: string, timeZone: HistoryTimeZone,
  readPage: ReadPage = exercise => checkPageRead(page, exercise),
): Promise<void> {
  assert.equal(new URL(url).origin, origin)
  assert.match(new URL(url).pathname, /^\/api\/v1\/auth\/session\/[0-9a-f]{64}$/u)
  await readPage(async (observed, began) => {
    const redemption = page.waitForResponse(response => response.url() === url)
    signInStep('navigate')
    const navigation = await page.goto(url, { waitUntil: 'domcontentloaded' })
    signInStep('redemption')
    const response = await redemption
    signInStep('redirect-headers')
    assert.equal(response.status(), 303)
    assert.equal(await response.headerValue('location'), timeline)
    assert.equal(await response.headerValue('referrer-policy'), 'no-referrer')
    assert.match(string(await response.headerValue('cache-control')), /no-store/iu)
    const request = response.request()
    signInStep('fetch-metadata')
    const metadata = await Promise.all([
      'sec-fetch-site', 'sec-fetch-mode', 'sec-fetch-dest', 'sec-fetch-user',
    ].map(name => request.headerValue(name)))
    assert.deepEqual(metadata, ['none', 'navigate', 'document', '?1'])
    signInStep('document-headers')
    assert.equal(navigation?.status(), 200)
    assert.equal(await navigation.request().headerValue('referer'), null)
    assert.equal(page.url(), origin + timeline)
    signInStep('cookies')
    const cookies = await context.cookies(origin)
    const session = cookies.find(cookie => cookie.name === '__Host-kora_session')
    const csrf = cookies.find(cookie => cookie.name === '__Host-kora_csrf')
    assert(session && csrf && session.value !== csrf.value)
    send({ type: 'markers', values: [session.value, csrf.value] })
    for (const cookie of [session, csrf]) {
      assert.equal(cookie.domain, '127.0.0.1')
      assert.equal(cookie.path, '/')
      assert.equal(cookie.sameSite, 'Strict')
      assert(cookie.secure)
    }
    assert(session.httpOnly && !csrf.httpOnly)
    signInStep('cookie-visibility')
    assert.equal(await page.evaluate(() => document.cookie.includes('__Host-kora_session=')), false)
    signInStep('event-response')
    const read = await observed
    await latest(page, read, began, timeZone)
    await checkBar(page)
    signInStep('clean-page')
    const rendered = await page.locator('body').innerText()
    assert(![url, new URL(url).pathname, session.value, csrf.value].some(marker => rendered.includes(marker)))
    return read.response
  })
}

async function captureHistory(
  page: Page, theme: Theme, width: number, fullPage = false,
  name: 'timeline' | 'interrupted' | 'recovered' | 'destination' = 'timeline',
): Promise<void> {
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
  await page.screenshot({
    path: join(output, `${name}-${theme}-${String(width)}.png`), timeout: 5000, fullPage,
    mask: [page.locator('.event-actor:has(code), [data-personal], .run-brand code')],
    maskColor: theme === 'dark' ? '#23272E' : '#ECEEF1',
  })
}

async function appearance(page: Page): Promise<void> {
  assert.equal(await page.title(), `Run history · ${string(namespace)} · kora`)
  assert.equal(await page.locator('html').getAttribute('lang'), 'en')
  assert.equal(await page.getByRole('main').count(), 1)
  await page.getByRole('heading', { name: 'Run history', level: 1 }).waitFor()
  assert.equal(await page.getByText(string(bootstrap.inert_event), { exact: true }).count(), 1)
  assert.equal(await rows(page).locator('img').count(), 0)
  const loaded = await page.evaluate(async () => {
    await document.fonts.ready
    return [...document.fonts]
      .filter(font => font.status === 'loaded')
      .map(font => `${font.family.replaceAll('"', '')}:${font.weight === 'normal' ? '400' : font.weight}`)
      .sort()
  })
  assert.deepEqual(loaded, ['IBM Plex Mono:400', 'IBM Plex Sans:400', 'IBM Plex Sans:700'])
  evidence.checks.push('installed-fonts')
  for (const theme of ['light', 'dark'] as const satisfies readonly Theme[]) {
    await page.emulateMedia({ colorScheme: theme })
    for (const width of [1280, 768, 375]) {
      await page.setViewportSize({ width, height: 900 })
      const visual = await page.locator('.run-timeline').evaluate(element => ({
        foreground: getComputedStyle(element).color,
        background: getComputedStyle(element).backgroundColor,
        fits: document.documentElement.scrollWidth <= window.innerWidth,
      }))
      assert(visual.fits)
      assert.equal(visual.foreground, theme === 'light' ? 'rgb(21, 33, 57)' : 'rgb(237, 241, 249)')
      assert.equal(visual.background, theme === 'light' ? 'rgb(255, 255, 255)' : 'rgb(21, 27, 37)')
      await captureHistory(page, theme, width)
    }
  }
}

const retryPage = (page: Page) => page.getByRole('button', { name: 'Retry page' })

async function recoveryAppearance(page: Page, phase: 'interrupted' | 'recovered'): Promise<void> {
  for (const theme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: theme })
    for (const width of [1280, 768, 375]) {
      await page.setViewportSize({ width, height: 900 })
      if (phase === 'interrupted') {
        const fits = await page.evaluate(() => {
          const notice = document.querySelector('.history-notice')?.getBoundingClientRect()
          if (!notice || notice.top < 0 || notice.bottom > innerHeight) return false
          const actions = document.querySelectorAll('.run-brand [aria-label="Sign out"], .timeline-actions [aria-label="Reload latest"], .history-failure button')
          return actions.length === 3 && [...actions].every(button => {
            const box = button.getBoundingClientRect()
            return box.top >= 0 && box.bottom <= innerHeight && box.left >= 0 && box.right <= innerWidth
              && (innerWidth >= 768 || (box.height >= 44 && box.width >= 44))
              && (box.top >= notice.bottom || box.bottom <= notice.top)
              && button.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2))
          })
        })
        assert(fits)
        assert(await retryPage(page).evaluate(element => element === document.activeElement))
      }
      await captureHistory(page, theme, width, false, phase)
    }
  }
}

async function interruptPage(page: Page, phase: 'offline' | 'offline-grant' = 'offline'): Promise<void> {
  stage(phase)
  const control = scheduled ? refresh(page) : earlier(page)
  const status = page.locator('.history-notice')
  const region = await status.elementHandle()
  await control.focus()
  const failure = page.waitForEvent('requestfailed', { predicate: request => isPageRead(request, eventPath) })
  void failure.catch(() => undefined)
  await page.context().setOffline(true)
  try {
    await page.keyboard.press('Enter')
    const request = await failure
    const query = new URL(request.url()).searchParams
    assert(query.get('limit') === '20' && query.get('cursor') === canonicalCursor)
    await status.getByText('CLT001').waitFor()
    assert.equal(await page.getByRole('status').count(), 1)
    assert.equal(await status.getAttribute('aria-atomic'), 'true')
    assert(await status.evaluate((node, before) => node === before, region))
    assert.deepEqual(await status.locator('p').allTextContents(), [
      canonicalCursor === null
        ? 'CLT001 Connection interrupted while loading events. Choose Retry page to check again and resume updates.'
        : 'CLT001 Connection interrupted while loading events. Choose Retry page to check again.',
    ])
    assert.equal(await rows(page).count(), 0)
    assert.equal(await page.locator('#event-inspector').count(), 0)
    assert(await retryPage(page).evaluate(element => element === document.activeElement))
    assert(await refresh(page).isEnabled())
    assert(await signOut(page).isEnabled())
  } finally {
    await page.context().setOffline(false)
    await region.dispose()
  }
  stage('retry-page')
}

async function retryEarlier(page: Page): Promise<void> {
  await interruptPage(page)
  await recoveryAppearance(page, 'interrupted')
  await checkPageRead(page, async (observed, began) => {
    await page.keyboard.press('Enter')
    const { response, body } = await observed
    await assertPageResponse(response, canonicalCursor)
    await assertRenderedPage(page, body, canonicalEarlierRows, began)
    assert.equal(await retryPage(page).count(), 0)
    assert.equal(await page.locator('.history-notice').textContent(), '')
    assert(await page.getByRole('heading', { name: 'Events', exact: true })
      .evaluate(element => element === document.activeElement))
    return response
  })
  await recoveryAppearance(page, 'recovered')
  await withPageReads(page, eventPath, read => read(async (observed, began) => {
    await refresh(page).click()
    const latestRead = await observed
    await latest(page, latestRead, began)
    return latestRead.response
  }, undefined, async () => {
    await page.getByText('Refreshing…', { exact: true }).waitFor()
    await assertPageRows(page, canonicalEarlierRows, 'UTC')
    assert.equal(await page.locator('.history-notice').textContent(), '')
    assert.equal(await page.locator('.history-freshness[data-stale=true]').count(), 0)
  }))
  assert.equal(await page.getByText('Refreshing…', { exact: true }).isVisible(), false)
  evidence.checks.push('earlier-retry-then-latest')
}

async function retryScheduled(page: Page): Promise<void> {
  await interruptPage(page)
  let started = 0
  const record = (request: Request) => { if (isPageRead(request, eventPath)) started++ }
  page.on('request', record)
  try {
    const read = waitEventPage(page)
    void read.catch(() => undefined)
    await withHeldRead(page, page.context(), () => page.keyboard.press('Enter'), 'retry', async release => {
      assert(await retryPage(page).isDisabled())
      await page.keyboard.press('Enter')
      await page.getByRole('button', { name: 'Account and access' }).click()
      const panel = page.getByRole('dialog', { name: 'Account and access' })
      await panel.waitFor()
      await release()
      const response = await read
      await assertPageResponse(response, null)
      await page.locator('.history-list ol[aria-busy=false]').waitFor()
      assert(await panel.evaluate(element => element.contains(document.activeElement)))
      await page.keyboard.press('Escape')
      await panel.waitFor({ state: 'detached' })
      await assertPageRows(page, canonicalRows, 'UTC')
      validatedReads.add(response.request())
      assert.equal(started, 1)
    })
  } finally {
    page.off('request', record)
  }
  evidence.checks.push('scheduled-retry-once-account-focus')
}

async function paginate(page: Page, readPage: ReadPage): Promise<void> {
  async function tabTo(control: Locator): Promise<void> {
    await page.keyboard.press('Tab')
    assert(await control.evaluate(element => element === document.activeElement && element.matches(':focus-visible')))
  }

  await page.setViewportSize({ width: 1280, height: 900 })
  const unsafe = string(bootstrap.inert_event)
  const inert = canonicalRows.find(event => event.kind === unsafe)
  assert(inert)
  await inspectStep(rows(page).filter({ hasText: unsafe }), string(inert.id)).click()
  const inspector = page.getByRole('dialog')
  assert.equal(await inspector.getByText(unsafe, { exact: true }).count(), 1)
  assert.equal(await inspector.locator('img').count(), 0)
  paginationStep('focus-account')
  const brand = page.locator('.run-brand')
  await brand.getByRole('button', { name: 'Account and access' }).focus()
  paginationStep('tab-sign-out')
  await tabTo(brand.getByRole('button', { name: 'Sign out' }))
  paginationStep('tab-reload')
  await tabTo(page.getByRole('button', { name: 'Copy run ID' }))
  await tabTo(page.getByLabel('Run identifiers'))
  await tabTo(refresh(page))
  paginationStep('tab-earlier')
  for (const event of canonicalRows) {
    const id = string(event.id)
    await tabTo(rows(page).getByRole('button', { name: 'Show full event ID ' + id, exact: true }))
    await tabTo(inspectStep(rows(page), id))
  }
  await tabTo(earlier(page))
  assert(await inspector.isVisible())
  await readPage(async (observed, began) => {
    paginationStep('earlier-enter')
    await page.keyboard.press('Enter')
    paginationStep('earlier-response')
    const { response, body } = await observed
    await assertPageResponse(response, canonicalCursor)
    paginationStep('earlier-dom')
    await assertRenderedPage(page, body, canonicalEarlierRows, began)
    assert.equal(await earlier(page).count(), 0)
    assert.equal(await page.locator('#event-inspector').count(), 0)
    paginationStep('restored-focus')
    assert(await refresh(page).evaluate(element => element === document.activeElement))
    return response
  }, evidence.pagination.earlierRead)
  paginationStep('append-event')
  send({ type: 'append-event' })
  const updated = pageItems(object((await receive()).page))
  assert.notEqual(string(updated[0]?.id), string(canonicalRows[0]?.id))
  canonicalRows = updated
  await readPage(async (observed, began) => {
    paginationStep('latest-enter')
    await page.keyboard.press('Enter')
    paginationStep('latest-response')
    const read = await observed
    await latest(page, read, began)
    return read.response
  }, latestRead)
  paginationStep('complete')
}

async function withHeldRead(
  page: Page,
  context: BrowserContext,
  start: () => Promise<unknown>,
  check: string,
  use: (release: () => Promise<void>, devtools: CDPSession) => Promise<void>,
  observation?: { delivery: HeldReadDelivery },
  path = eventPath,
  expectedStatus = 200,
): Promise<void> {
  const devtools = await context.newCDPSession(page)
  const deadline = new AbortController()
  const timer = setTimeout(() => { deadline.abort() }, 10000)
  let observing = true
  const recordDelivery = (outcome: HeldReadDelivery): void => {
    if (observing && observation?.delivery === 'unobserved') observation.delivery = outcome
  }
  try {
    await devtools.send('Fetch.enable', {
      patterns: [{ urlPattern: origin + path + '*', requestStage: 'Response' }],
    })
    await devtools.send('Network.enable')
    const paused = new Promise<{ requestId: string; networkId: string }>((resolve, reject) => {
      devtools.once('Fetch.requestPaused', event => {
        const networkId = event.networkId
        if (event.responseStatusCode === expectedStatus && networkId !== undefined) {
          if (observation !== undefined) {
            devtools.on('Network.loadingFailed', failure => {
              if (failure.requestId === networkId) recordDelivery('failed')
            })
          }
          resolve({ requestId: event.requestId, networkId })
        } else reject(new Error('Unexpected paused status'))
      })
    })
    const request = Promise.race([paused, once(deadline.signal, 'abort').then(() => {
      throw new Error('Pause deadline')
    })])
    void request.catch(() => undefined)
    await start()
    const { requestId, networkId } = await request
    clearTimeout(timer)
    evidence.checks.push(`${check}-response-paused`)
    await use(async () => {
      if (observation === undefined) {
        const response = path === '/api/v1/auth/session'
          ? page.waitForResponse(item => item.url() === origin + path && item.request().method() === 'DELETE')
          : waitEventPage(page, path)
        void response.catch(() => undefined)
        await devtools.send('Fetch.continueResponse', { requestId })
        assert.equal((await response).status(), expectedStatus)
        return
      }
      const finished = new Promise<void>(resolve => {
        devtools.on('Network.loadingFinished', event => {
          if (event.requestId !== networkId) return
          recordDelivery('finished')
          resolve()
        })
      })
      const timeout = AbortSignal.timeout(10000)
      await devtools.send('Fetch.continueResponse', { requestId })
      await Promise.race([finished, once(timeout, 'abort').then(() => {
        recordDelivery('deadline')
        throw new Error('Delivery deadline')
      })])
    }, devtools)
    await devtools.send('Fetch.disable')
  } finally {
    observing = false
    clearTimeout(timer)
    deadline.abort()
    await devtools.detach()
  }
}

async function revalidate(page: Page): Promise<void> {
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
}

async function cancelHeldRead(
  page: Page, context: BrowserContext, transition: () => Promise<void>, check: string,
): Promise<void> {
  const started = page.waitForRequest(request => request.method() === 'GET'
    && new URL(request.url()).pathname === eventPath)
  void started.catch(() => undefined)
  const relation = page.getByRole('dialog').getByRole('button', { name: /Inspect attempt/u }).first()
  await relation.focus()
  await withHeldRead(page, context, () => revalidate(page), check, async () => {
    await relation.and(page.locator('[aria-disabled=true]')).waitFor()
    assert(await relation.evaluate(element => element === document.activeElement))
    await page.keyboard.press('Enter')
    assert(await page.getByRole('dialog', { name: 'Node instance' }).isVisible())
    const request = await started
    expectedRequests.set(request, `${evidence.stage}:event`)
    const aborted = page.waitForEvent('requestfailed', {
      predicate: pending => pending === request && pending.failure()?.errorText === 'net::ERR_ABORTED',
      timeout: 10000,
    })
    void aborted.catch(() => undefined)
    await transition()
    await aborted
    evidence.checks.push(`${check}-request-aborted`)
  })
  assert.equal(await rows(page).count(), 0)
  assert.equal(await page.locator('#event-inspector').count(), 0)
}

async function checkObsoleteRead(page: Page, context: BrowserContext): Promise<void> {
  await cancelHeldRead(page, context, async () => {
    assert(empty)
    const emptyPage = `/console/runs/${string(namespace)}/${empty}`
    const emptyEventPath = `/console/api/v1/namespaces/${string(namespace)}/runs/${empty}/events`
    const newPage = waitEventPage(page, emptyEventPath)
    await page.evaluate(target => {
      const current = location.pathname
      history.replaceState(null, '', target)
      history.pushState(null, '', current)
      history.back()
    }, emptyPage)
    await page.waitForURL(origin + emptyPage)
    evidence.checks.push('obsolete-scope-navigated')
    const response = await newPage
    assert.equal(response.status(), 200)
    await page.getByRole('status').filter({ hasText: 'No events yet.' }).waitFor()
    validatedReads.add(response.request())
    await checkBar(page)
  }, 'obsolete')
}

async function checkRefusal(
  page: Page, ns: string, runId: string, status: number, message: string,
  open: () => Promise<unknown> = () => page.goto(`${origin}/console/runs/${ns}/${runId}`, { waitUntil: 'domcontentloaded' }),
): Promise<void> {
  const path = `/console/api/v1/namespaces/${ns}/runs/${runId}/events`
  const response = waitEventPage(page, path)
  void response.catch(() => undefined)
  if (status === 403) {
    await withHeldRead(page, page.context(), open, 'denied', async release => {
      await checkBar(page)
      await release()
    }, undefined, path, status)
  } else await open()
  const refused = await response
  assert.equal(refused.status(), status)
  const notice = page.getByRole('status').filter({ hasText: message })
  await notice.waitFor()
  await notice.getByText(status === 403 ? 'API005' : 'API001', { exact: true }).waitFor()
  const correlation = string(await refused.headerValue('x-request-id'))
  assert((await notice.innerText()).includes(correlation))
  assert.equal(await retryPage(page).count(), 0)
  assert.equal(await page.locator('#event-inspector').count(), 0)
  assert.equal(await rows(page).count(), 0)
  validatedReads.add(refused.request())
  await checkBar(page)
}

async function navigateLatest(page: Page, navigate: () => Promise<Response | null>): Promise<void> {
  await checkPageRead(page, async (observed, began) => {
    assert.equal((await navigate())?.status(), 200)
    const read = await observed
    await latest(page, read, began)
    await checkBar(page)
    return read.response
  })
}

function reload(page: Page): Promise<void> {
  return navigateLatest(page, () => page.reload({ waitUntil: 'domcontentloaded' }))
}

function openCurrentRun(page: Page): Promise<void> {
  return navigateLatest(page, () => page.goto(origin + timeline, { waitUntil: 'domcontentloaded' }))
}

async function loseAuthority(page: Page): Promise<void> {
  const response = waitEventPage(page)
  const relation = page.getByRole('dialog').getByRole('button', { name: /Inspect attempt/u }).first()
  await relation.focus()
  await revalidate(page)
  const refused = await response
  assert.equal(refused.status(), 401)
  await page.getByRole('status').filter({ hasText: 'Sign in to view this run’s events.' }).waitFor()
  assert.equal(await rows(page).count(), 0)
  assert.equal(await page.locator('#event-inspector').count(), 0)
  assert(await page.getByRole('heading', { level: 1 }).evaluate(element => element === document.activeElement))
  validatedReads.add(refused.request())
  evidence.checks.push('inspector-cleared-on-authority-loss')
}

async function historyContext(browser: Browser, timezoneId: HistoryTimeZone): Promise<BrowserContext> {
  const context = await browser.newContext({ serviceWorkers: 'block', locale: 'en-GB', timezoneId })
  context.setDefaultTimeout(browserTimeoutMs)
  context.setDefaultNavigationTimeout(browserTimeoutMs)
  if (scheduled) await context.addInitScript(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
  })
  return context
}

async function inspectFirstRow(page: Page): Promise<void> {
  const row = rows(page).first()
  const button = inspectStep(row, string(await row.locator('.event-id').textContent()))
  await button.click()
  await page.getByRole('dialog', { name: 'Node instance' }).waitFor()
  assert.equal(await button.getAttribute('aria-expanded'), 'true')
}

async function confirmAccess(page: Page, continued = false, status = 200): Promise<void> {
  const request = accessReads.get(page)
  assert(request && !validatedReads.has(request))
  assert.equal(responseStatuses.get(request), status)
  assert.equal(request.method(), 'GET')
  assert.equal(request.postData(), null)
  const { searchParams } = new URL(request.url())
  assert.deepEqual([...searchParams.keys()], continued ? ['limit', 'cursor'] : ['limit'])
  assert.equal(searchParams.get('limit'), '100')
  if (continued) assert(string(searchParams.get('cursor')).length <= 8192)
  assert.equal(await request.headerValue('sec-fetch-site'), 'same-origin')
  assert.equal(await request.headerValue('authorization'), null)
  const pending = pendingReads.get(page)?.get(request)
  if (pending) await once(pending, 'settled', { signal: AbortSignal.timeout(browserTimeoutMs) })
  evidence.sessionReads.confirmed++
  validatedReads.add(request)
}

async function checkBar(page: Page): Promise<void> {
  await page.locator('.account[aria-label^="Account and access, "]').waitFor()
  await confirmAccess(page)
}

async function checkOwner(page: Page) {
  const disclosure = page.locator('.account-summary details:not([open]) summary')
  if (await disclosure.isVisible()) await disclosure.press('Enter')

  assert.equal(await page.locator('.account-summary bdi').innerText(), string(bootstrap.owner))
}

async function signInWithoutRun(context: BrowserContext, url: string, approve = true): Promise<Page> {
  const page = await context.newPage()
  watchSafeDiagnostics(page)
  const exchange = page.waitForResponse(response => response.url() === url)
  const access = page.waitForResponse(response => routeClass(response.url()) === 'access')
  const sessionDocument = await page.goto(url, { waitUntil: 'domcontentloaded' })
  const redirect = await exchange
  assert.equal(redirect.status(), 303)
  assert.equal(await redirect.headerValue('location'), '/console/session')
  assert.equal(sessionDocument?.status(), 200)
  assert.equal(page.url(), origin + '/console/session')
  const cookies = await context.cookies(origin)
  const values = ['__Host-kora_session', '__Host-kora_csrf'].map(name =>
    string(cookies.find(cookie => cookie.name === name)?.value))
  send({ type: 'markers', values })
  const response = await access
  assert.equal(response.status(), 200)
  assert.equal(response.url(), origin + '/api/v1/auth/current-session?limit=100')
  stage('session-document')
  await page.getByRole('heading', { name: 'Your session' }).waitFor()
  await page.locator('.access-list[aria-busy=false]').waitFor()
  stage('session-identity')
  assert.equal(await page.getByRole('status').count(), 0)
  assert.equal(await page.locator('tbody tr').count(), 1)
  stage('session-grant')
  await page.getByRole('rowheader', { name: 'default' }).waitFor()
  await checkOwner(page)
  assert.deepEqual(await page.locator('dd').allTextContents(), [approve ? 'Yes' : 'No', 'Yes'])
  assert.equal(await page.locator('tbody td:nth-child(2)').textContent(), 'Yes')
  assert.equal(response.request(), accessReads.get(page))
  await confirmAccess(page)
  await page.evaluate(async () => { await document.fonts.ready })
  return page
}

async function controlPositions(page: Page): Promise<number[]> {
  return page.locator('.themes, .session-exit').evaluateAll(elements =>
    elements.map(element => element.getBoundingClientRect().top + scrollY))
}

async function longIdentity(page: Page, context: BrowserContext, readPage: ReadPage): Promise<void> {
  stage('initial-long-identity')
  const entry = await context.newPage()
  watchSafeDiagnostics(entry)
  try {
    await entry.setViewportSize({ width: 375, height: 900 })
    await withHeldRead(entry, context, () => entry.goto(origin + '/console/session',
      { waitUntil: 'domcontentloaded' }), 'initial-long-identity', async release => {
      await entry.locator('.pending-grants').waitFor()
      await entry.evaluate(async () => { await document.fonts.ready })
      assert.equal(await entry.locator('[data-personal]').count(), 0)
      const initialPositions = await controlPositions(entry)
      assert.equal(initialPositions.length, 2)
      await release()
      const name = entry.locator('.account-summary bdi')
      await name.waitFor()
      assert(await name.evaluate(el => el.getBoundingClientRect().height > parseFloat(getComputedStyle(el).lineHeight)))
      assert.deepEqual(await controlPositions(entry), initialPositions)
      await confirmAccess(entry)
      evidence.checks.push('initial-long-identity-stable')
    }, undefined, accessPath)
  } finally {
    await entry.close()
  }
  stage('long-identity')
  await page.setViewportSize({ width: 375, height: 900 })
  await page.getByRole('button', { name: 'Account and access' }).click()
  const owner = page.locator('.account-summary bdi')
  assert(await owner.evaluate(el => el.getBoundingClientRect().height > parseFloat(getComputedStyle(el).lineHeight)))
  const positions = await controlPositions(page)
  await withHeldRead(page, context, () => readPage(async (observed, began) => {
    await revalidate(page)
    const read = await observed
    await latest(page, read, began)
    return read.response
  }), 'long-identity', async release => {
    await page.locator('.pending-grants').waitFor()
    assert.equal(await page.locator('.session-panel [data-personal]').count(), 0)
    assert.deepEqual(await controlPositions(page), positions)
    evidence.checks.push('long-identity-size-preserved')
    await release()
  }, undefined, accessPath)
  await owner.waitFor()
  assert.deepEqual(await controlPositions(page), positions)
  await confirmAccess(page)
  await page.keyboard.press('Escape')
  await assertPageRows(page, canonicalRows, 'UTC')
}

async function checkReadTimers(page: Page, exercise: () => Promise<void>): Promise<void> {
  const observer = await page.context().newCDPSession(page)
  const active = new Map<number, number>()
  const counters = evidence.timers
  observer.on('Tracing.dataCollected', ({ value }) => {
    for (const event of value) {
      if (event.name !== 'TimerInstall' && event.name !== 'TimerRemove' && event.name !== 'TimerFire') continue
      const data = object(object(event.args).data)
      const id = data.timerId
      if (typeof id !== 'number') continue
      if (event.name === 'TimerInstall') {
        if (data.timeout === 2500) {
          counters.polls++
          if (!navigating) continue
        } else if (data.timeout !== 15_000 && data.timeout !== 1000) continue
        if (active.size >= 128 || active.has(id)) {
          rejectDiagnostic('timer-overlap', retryOnly || navigating ? 'event' : 'access')
          continue
        }
        active.set(id, data.timeout)
        if (data.timeout === 15_000) counters.deadlines++
        if (data.timeout === 1000) counters.loading++
      } else {
        const duration = active.get(id)
        if (duration === 15_000 && event.name === 'TimerRemove') counters.removed++
        if (duration === 1000 && event.name === 'TimerFire') counters.fired++
        if (duration === 2500 && event.name === 'TimerFire') rejectDiagnostic('unexpected-poll', 'event')
        active.delete(id)
      }
    }
  })
  try {
    await observer.send('Tracing.start', {
      traceConfig: { includedCategories: ['devtools.timeline'], excludedCategories: ['*'],
        recordMode: 'recordUntilFull', traceBufferSizeInKb: 4096 },
    })
    await exercise()
    const complete = new Promise<boolean>(resolve => {
      observer.once('Tracing.tracingComplete', result => { resolve(!result.dataLossOccurred) })
    })
    await observer.send('Tracing.end')
    assert(await Promise.race([complete, once(AbortSignal.timeout(browserTimeoutMs), 'abort').then(() => false)]))
    counters.remaining = active.size
    assert.equal(counters.deadlines, navigating ? 6 : retryOnly || attemptHistory ? 3 : 14)
    assert.equal(counters.removed, counters.deadlines)
    if (navigating) assert.equal(counters.polls, 3)
    if (retryOnly || navigating || attemptHistory) {
      if (retryOnly) assert.deepEqual([counters.loading, counters.polls], [2, 1])
      else assert.equal(counters.loading, 3)
      assert.equal(pendingReads.get(page)?.size, 0)
    } else assert(counters.loading > 0 && counters.fired > 0)
    assert.equal(active.size, 0)
    assert(!pendingAccess.has(page))
    evidence.checks.push(attemptHistory ? 'attempt-timers-released' : navigating ? 'navigation-timers-released' : retryOnly ? 'retry-timers-released' : 'session-timers-released')
  } finally {
    await observer.detach()
  }
}

async function accountBack(page: Page, context: BrowserContext) {
  stage('account-missing')
  await chooseRun(page, 'account_1', absentRun)
  assert.equal(evidence.routes.event, undefined)

  await checkRefusal(page, 'account_1', absentRun, 404, 'Run not found.', () => page.keyboard.press('Enter'))
  await page.getByRole('button', { name: 'Account and access' }).press('Enter')
  const account = page.getByRole('dialog', { name: 'Account and access' })
  const next = account.getByRole('button', { name: 'Next page' })
  const started = page.waitForRequest(request => isPageRead(request, accessPath))
  void started.catch(() => undefined)
  stage('account-next')
  await returnToSession(page, () => withHeldRead(page, context, () => next.press('Enter'), 'account-next', async () => {
    const request = await started
    assert(new URL(request.url()).searchParams.has('cursor'))
    expectedRequests.set(request, 'account-next:access')
    const aborted = page.waitForEvent('requestfailed', { predicate: pending => pending === request })
    void aborted.catch(() => undefined)
    await page.evaluate(() => { history.back() })
    await aborted
  }, undefined, accessPath), 100)

  assert.equal(await page.getByRole('button', { name: 'First page' }).count(), 0)
  assert.equal(await page.getByRole('rowheader').first().textContent(), 'account_101')
  assert.equal(pendingReads.get(page)?.size, 0)
}

async function accessChanges(page: Page, context: BrowserContext): Promise<void> {
  stage('offline')
  await chooseRun(page, 'default', 'draft')
  await context.setOffline(true)
  await revalidate(page)
  assert.equal(await page.locator('textarea').count(), 0)
  await page.getByRole('status').filter({ hasText: 'CLT001' }).waitFor()
  await page.getByText('Choose Retry to check access again.').waitFor()
  assert.equal(await page.locator('[data-personal]').count(), 0)
  assert(await signOut(page).isEnabled())
  await context.setOffline(false)
  await page.getByRole('button', { name: 'Retry' }).click()
  await page.getByRole('rowheader', { name: 'default' }).waitFor()
  await confirmAccess(page)
  stage('many-grants')
  send({ type: 'many' })
  assert.equal((await receive()).changed, 'many')
  await revalidate(page)
  const next = page.getByRole('button', { name: 'Next page' })
  await next.waitFor()
  assert.deepEqual(await page.getByRole('rowheader').allTextContents(),
    Array.from({ length: 100 }, (_, index) => `account_${String(101 - index)}`))
  assert.deepEqual(await page.locator('dd').allTextContents(), ['No', 'Yes'])
  await confirmAccess(page)
  await checkChoices(page)
  await next.press('Enter')
  const first = page.getByRole('button', { name: 'First page' })
  await first.waitFor()
  assert.deepEqual(await page.getByRole('rowheader').allTextContents(), ['account_1', 'a'])
  assert.deepEqual(await page.locator('tbody td:nth-child(2)').allTextContents(), ['Yes', 'No'])
  assert(await page.getByRole('heading', { name: 'Namespaces' }).evaluate(el => el === document.activeElement))
  await confirmAccess(page, true)
  await checkShortName(page)
  await accountBack(page, context)
  await next.press('Enter')
  await first.waitFor()
  await confirmAccess(page, true)
  await checkShortName(page)
  await first.click()
  await next.waitFor()
  await confirmAccess(page)
  assert.equal(await page.locator('textarea').count(), 0)
  await chooseRun(page, 'account_101', 'draft')
  send({ type: 'empty' })
  assert.equal((await receive()).changed, 'empty')
  stage('stale-grants')
  await next.click()
  await page.getByText('The list has changed.', { exact: false }).waitFor()
  assert.equal(await page.locator('textarea').count(), 0)
  assert.equal(await page.locator('[data-personal]').count(), 0)
  await page.getByRole('status').filter({ hasText: 'API003' }).waitFor()
  const stale = await accessReads.get(page)?.response()
  assert(stale)
  assert((await page.getByRole('status').innerText()).includes(string(await stale.headerValue('x-request-id'))))
  await confirmAccess(page, true, 422)
  await first.click()
  await page.getByText('No namespaces available.').waitFor()
  await confirmAccess(page)
  assert.equal(await page.getByRole('rowheader').count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Open run by ID' }).count(), 0)
  stage('no-run-sign-out')
  const readyPositions = await controlPositions(page)
  const started = page.waitForRequest(request => isPageRead(request, accessPath))
  void started.catch(() => undefined)
  await withHeldRead(page, context, () => revalidate(page), 'session-sign-out', async () => {
    const request = await started
    await page.locator('.pending-grants').waitFor()
    assert.equal(await page.locator('[data-personal]').count(), 0)
    assert.deepEqual(await controlPositions(page), readyPositions)
    await page.getByRole('status').filter({ hasText: 'Loading…' }).waitFor()
    assert.deepEqual(await controlPositions(page), readyPositions)
    expectedRequests.set(request, 'no-run-sign-out:access')
    const cancelled = page.waitForEvent('requestfailed', { predicate: pending => pending === request })
    void cancelled.catch(() => undefined)
    await signOut(page).click()
    await cancelled
    await page.getByText('Sign in to view your account.').waitFor()
  }, undefined, accessPath)
  assert.equal(await page.locator('[data-personal]').count(), 0)
  assert.deepEqual(evidence.routes.event, [404])
  assert.deepEqual(evidence.routes.signOut, [204])
}

async function accessJourney(): Promise<void> {
  stage('no-run-sign-in')
  const owner = await profile('session-chromium', true)
  try {
    const browser = await owner.startBrowser()
    const context = await historyContext(browser, 'UTC')
    try {
      const page = await signInWithoutRun(context, string(bootstrap.url))
      assert.deepEqual(evidence.routes.signIn, [303])
      assert.deepEqual(evidence.routes.access, [200])
      for (const theme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme: theme === 'light' ? 'dark' : 'light' })
        for (const width of [1280, 768, 375]) {
          stage(`session-${theme}-${String(width)}`)
          await page.setViewportSize({ width, height: 900 })
          const radio = page.getByRole('radio', { name: theme, exact: false })
          await radio.focus()
          await page.keyboard.press('Space')
          assert(await radio.isChecked())
          assert.equal(await page.getByRole('main').evaluate(el => getComputedStyle(el).colorScheme), theme)
          await checkLogo(page, theme)
          await captureHistory(page, theme, width, true)
          await checkSessionEditor(page)
        }
      }
      await page.getByRole('radio', { name: 'System' }).check()
      assert.equal(await page.getByRole('main').evaluate(el => getComputedStyle(el).colorScheme), 'light dark')
      for (const colorScheme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme })
        await checkLogo(page, colorScheme)
        assert.equal(await page.getByRole('main').evaluate(el => getComputedStyle(el).color),
          colorScheme === 'light' ? 'rgb(21, 33, 57)' : 'rgb(237, 241, 249)')
      }
      await checkReadTimers(page, () => accessChanges(page, context))
    } finally {
      await context.close()
    }
    checkDiagnostics()
    send({ type: 'finish' })
  } finally {
    checkCleanup(await owner.close())
  }
}

async function returnToSession(page: Page, action: () => Promise<unknown>, grants = 1) {
  const before = evidence.routes.event?.length
  const next = waitEventPage(page, accessPath)
  void next.catch(() => undefined)

  await action()
  const response = await next
  assert.equal(response.status(), 200)
  await page.locator('.access-list[aria-busy=false]').waitFor()
  await confirmAccess(page)

  assert.equal(page.url(), origin + '/console/session')
  assert.equal(await page.getByRole('rowheader').count(), grants)
  assert.equal(await page.locator('.history-list, dialog, textarea').count(), 0)
  assert(await page.getByRole('heading', { name: 'Your session' }).evaluate(el => el === document.activeElement))
  await checkOwner(page)
  assert.equal(evidence.routes.event?.length, before)
  assert(await page.evaluate(() => {
    const state: unknown = history.state
    return typeof state === 'string' && /^[0-9a-f-]{36}$/u.test(state)
      && sessionStorage.length === 0 && localStorage.length === 0
  }))
}

async function sessionToRun(page: Page) {
  stage('open-from-session')
  const prior = evidence.routes.event?.length
  const queued = canonicalRows.find(item => item.kind === 'node.queued')
  assert(queued && queued.attempt_id)
  await page.setViewportSize({ width: 375, height: 900 })
  await page.getByRole('radio', { name: 'Dark' }).check()
  await chooseRun(page, string(namespace), string(run))
  assert.equal(evidence.routes.event?.length, prior)

  await navigationRead(page, () => page.keyboard.press('Enter'), string(run), canonicalRows)

  assert(await page.locator('h1').evaluate(el => el === document.activeElement))
  assert.equal(await page.locator('main').getAttribute('data-theme'), 'dark')
  assert(await page.locator('.run-brand').evaluate(el => el.scrollWidth <= el.clientWidth
    && [...el.querySelectorAll('strong, code')].every(value =>
      value.clientHeight <= parseFloat(getComputedStyle(value).lineHeight))))
  await page.getByRole('button', { name: `Inspect step for ${string(queued.id)}` }).press('Enter')
  await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
  const selected = page.getByRole('dialog', { name: 'Attempt', exact: true })
  await selected.waitFor()
  assert.equal(await selected.locator('.inspected-id').textContent(), queued.attempt_id)
  await page.keyboard.press('Escape')
  stage('back-to-session')
  await returnToSession(page, () => page.getByRole('button', { name: 'Your session' }).press('Enter'))
  assert(await page.getByRole('radio', { name: 'Dark' }).isChecked())
  await chooseRun(page, string(namespace), 'draft')
  await navigationRead(page, () => page.evaluate(() => { history.back() }), string(run), canonicalRows)
  await page.getByRole('button', { name: 'Account and access' }).press('Enter')
  await page.getByRole('dialog', { name: 'Account and access' }).waitFor()
  assert.equal(await page.locator('dialog .run-choice').count(), 0)
  stage('forward-to-session')
  await returnToSession(page, () => page.evaluate(() => { history.forward() }))
  const reads = evidence.routes.event?.length
  await revalidate(page)
  await page.getByRole('rowheader', { name: 'default' }).waitFor()
  await confirmAccess(page)
  assert.equal(await page.locator('.history-list, dialog, textarea').count(), 0)
  assert.equal(evidence.routes.event?.length, reads)
  assert.equal(pendingReads.get(page)?.size, 0)
}

async function bookmarkJourney(browser: Browser): Promise<void> {
  stage('session-bookmark')
  const context = await historyContext(browser, 'UTC')
  try {
    const previous = evidence.routes.event?.length
    const page = await signInWithoutRun(context, string(bootstrap.entry))
    assert.equal(evidence.routes.event?.length, previous)
    const signedIn = evidence.routes.signIn?.length
    await sessionToRun(page)
    stage('session-bookmark-open')
    await page.setViewportSize({ width: 1280, height: 900 })
    await openCurrentRun(page)
    const account = page.getByRole('button', { name: 'Account and access' })
    assert(await page.getByRole('button', { name: `Account and access, ${string(bootstrap.owner)}` }).isVisible())
    await inspectFirstRow(page)
    await page.getByRole('button', { name: /Inspect attempt/u }).first().click()
    const identity = await page.locator('.inspected-id').textContent()
    assert(identity)
    await account.press('Enter')
    const panel = page.getByRole('dialog', { name: 'Account and access' })
    await panel.getByRole('rowheader', { name: 'default' }).waitFor()
    await panel.getByText('Time zone UTC').waitFor()
    assert.equal(await signOut(page).count(), 1)
    assert(await panel.getByRole('button', { name: 'Sign out' }).isVisible())
    for (const theme of ['light', 'dark'] as const) {
      await panel.getByRole('radio', { name: theme }).check()
      for (const width of [1280, 375, 768]) {
        await page.setViewportSize({ width, height: 900 })
        assert(await panel.evaluate(el => el.scrollWidth <= el.clientWidth && el.contains(document.activeElement)))
        assert.equal(await panel.evaluate(el => getComputedStyle(el).backgroundColor),
          theme === 'dark' ? 'rgb(21, 27, 37)' : 'rgb(255, 255, 255)')
        await panel.screenshot({
          path: join(output, `account-${theme}-${String(width)}.png`), timeout: 5000,
          mask: [panel.locator('[data-personal]')], maskColor: theme === 'dark' ? '#23272E' : '#ECEEF1',
        })
      }
    }
    assert.equal(await page.locator('dialog[open]').count(), 1)
    await page.keyboard.press('Escape')
    await page.getByRole('dialog', { name: 'Attempt' }).waitFor()
    assert.equal(await page.locator('.inspected-id').textContent(), identity)
    assert(await page.locator('#event-inspector').evaluate(el => el.contains(document.activeElement)))
    await page.keyboard.press('Escape')
    await account.press('Enter')
    await page.keyboard.press('Escape')
    assert(await account.evaluate(element => element === document.activeElement))
    await account.press('Enter')
    await panel.getByRole('button', { name: 'Sign out' }).click()
    await page.getByText('Sign in to view this run’s events.').waitFor()
    assert.equal(await rows(page).count(), 0)
    assert.equal(await page.locator('[data-personal]').count(), 0)
    stage('session-signed-out-return')
    const reads = evidence.routes.event?.length
    await page.goBack()
    await page.getByText('Sign in to view your account.').waitFor()
    await page.evaluate(async () => { await document.fonts.ready })
    assert.equal(await page.locator('textarea, [data-personal], dialog, .history-list').count(), 0)
    stage('session-signed-out-bookmark')
    await page.goto(origin + timeline)
    await page.getByText('Sign in to view this run’s events.').waitFor()
    await page.evaluate(async () => { await document.fonts.ready })
    assert.equal(await rows(page).count(), 0)
    assert.equal(evidence.routes.event?.length, reads)
    assert.equal(evidence.routes.signIn?.length, signedIn)
    assert.equal(page.url(), origin + timeline)
    evidence.checks.push('session-bookmark-cleared')
  } finally {
    await context.close()
  }
}

async function assertGrantRevoked(page: Page, observed: Promise<Response>, focused?: Locator): Promise<void> {
  const response = await observed
  assert.equal(response.status(), 403)
  const notice = page.getByRole('status').filter({ hasText: 'You don’t have access' })
  await notice.getByText(string(await response.headerValue('x-request-id')), { exact: true }).waitFor()
  if (focused) assert(await focused.evaluate(element => element === document.activeElement))
  assert.equal(await retryPage(page).count(), 0)
  assert.equal(await refresh(page).count(), 0)
  assert.equal(await page.locator('#event-inspector').count(), 0)
  assert.equal(await rows(page).count(), 0)
  validatedReads.add(response.request())
  await page.getByRole('button', { name: 'Account and access' }).click()
  const panel = page.getByRole('dialog', { name: 'Account and access' })
  await panel.getByText('No namespaces available.').waitFor()
  assert.equal(await panel.getByRole('rowheader').count(), 0)
  await checkOwner(page)
  await confirmAccess(page)
}

async function changeGrants(context: BrowserContext, stale: Page): Promise<void> {
  stage('grant-setup')
  await chooseRun(stale, string(namespace), string(run))
  const peer = await context.newPage()
  watchSafeDiagnostics(peer)
  const manual = await context.newPage()
  watchSafeDiagnostics(manual)
  await openCurrentRun(manual)
  await openCurrentRun(peer)
  await interruptPage(peer, 'offline-grant')
  stage('grant-focus')
  const started = peer.waitForRequest(request => isPageRead(request, eventPath))
  void started.catch(() => undefined)
  const denied = peer.waitForResponse(response => isPageRead(response.request(), eventPath) && response.status() === 403)
  void denied.catch(() => undefined)
  await withHeldRead(peer, context, () => retryPage(peer).click(), 'grant-focus', async () => {
    const request = await started
    expectedRequests.set(request, 'grant-focus:event')
    send({ type: 'remove' })
    assert.equal((await receive()).removed, true)
    const aborted = peer.waitForEvent('requestfailed', { predicate: pending => pending === request })
    void aborted.catch(() => undefined)
    await revalidate(peer)
    await aborted
  })
  await assertGrantRevoked(peer, denied)
  stage('grant-reload')
  const refused = waitEventPage(manual)
  void refused.catch(() => undefined)
  const heading = manual.getByRole('heading', { name: 'Events', exact: true })
  await withHeldRead(manual, context, () => refresh(manual).click(), 'grant-reload', async release => {
    await heading.focus()
    await release()
  }, undefined, eventPath, 403)
  await assertGrantRevoked(manual, refused, heading)
  await manual.keyboard.press('Escape')
  stage('grant-recheck')
  const exit = signOut(manual)
  await exit.focus()
  const repeated = waitEventPage(manual)
  void repeated.catch(() => undefined)
  await withHeldRead(manual, context, () => revalidate(manual), 'grant-recheck', async release => {
    assert(await exit.evaluate(element => element === document.activeElement))
    await release()
  }, undefined, eventPath, 403)
  await assertGrantRevoked(manual, repeated, exit)
  evidence.checks.push('grant-refusal-focus-preserved')
  await manual.close()
  stage('grant-session')
  const rejected = waitEventPage(stale)
  void rejected.catch(() => undefined)
  await withHeldRead(stale, context, () => stale.keyboard.press('Enter'), 'grant-session', async release => {
    await checkBar(stale)
    await release()
  }, undefined, eventPath, 403)
  await stale.getByRole('status').getByText('API005', { exact: true }).waitFor()
  await assertGrantRevoked(stale, rejected)
  await stale.keyboard.press('Escape')
  await returnToSession(stale, () => stale.getByRole('button', { name: 'Your session' }).press('Enter'), 0)
  await stale.getByText('No namespaces available.').waitFor()
  await stale.close()
  stage('revoked-grant-sign-out')
  const panel = peer.getByRole('dialog', { name: 'Account and access' })
  await panel.getByRole('button', { name: 'Sign out' }).click()
  await peer.getByText('Sign in to view this run’s events.').waitFor()
}

async function scheduledJourney(): Promise<void> {
  stage('scheduled-profile')
  const owner = await profile('scheduled-chromium', true)
  try {
    const browser = await owner.startBrowser()
    const context = await historyContext(browser, 'UTC')
    try {
      const page = await context.newPage()
      watchSafeDiagnostics(page)
      stage('scheduled-sign-in')
      await signIn(page, context, string(bootstrap.url), 'UTC')
      await page.evaluate(async () => { await document.fonts.ready })
      const queued = canonicalRows.find(item => item.kind === 'node.queued')
      const ready = canonicalRows.find(item => item.kind === 'node.ready')
      assert(queued && ready)
      const node = string(queued.node_instance_id)
      const attempt = string(queued.attempt_id)
      assert.equal(ready.node_instance_id, node)
      assert.equal(ready.attempt_id, null)
      assert.equal(canonicalRows.length, 4)
      assert.equal(await rows(page).getByRole('button', { name: /^Inspect step for event_/u }).count(), 2)
      assert.equal(await rows(page).getByRole('button', { name: /^Show full event ID event_/u }).count(), 4)
      assert.equal(await rows(page).getByRole('button').count(), 6)
      await retryScheduled(page)
      const opener = page.getByRole('button', { name: `Inspect step for ${string(queued.id)}` })
      let requests = 0
      page.on('request', () => { requests++ })
      const panel = page.getByRole('dialog')
      const related = panel.getByRole('list', { name: 'Related events' })
      for (const theme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme: theme })
        for (const width of [1280, 768, 375]) {
          stage(`scheduled-${theme}-${String(width)}`)
          await page.setViewportSize({ width, height: 900 })
          assert.equal(await page.locator('.run-id').getAttribute('title'), run)
          assert.equal(await page.locator('.run-brand code').textContent(), namespace)
          if (theme === 'dark' && width !== 768) await captureHistory(page, theme, width, true)
          await opener.focus()
          await page.keyboard.press('Enter')
          await panel.getByRole('heading', { name: 'Node instance' }).waitFor()
          assert(await panel.evaluate(element => element.contains(document.activeElement)))
          assert.equal(await panel.locator('.inspected-id').textContent(), node)
          assert(await panel.evaluate(element => {
            const box = element.getBoundingClientRect()
            return box.width === Math.min(innerWidth, 400) && box.right <= innerWidth && box.left >= 0
          }))
          assert.deepEqual(await related.locator('code').allTextContents(),
            canonicalRows.filter(item => item.node_instance_id === node).flatMap(eventCodes))
          assert.equal(await related.getByRole('listitem').count(), 2)
          const selected = related.getByRole('listitem').filter({ hasText: 'Inspecting' })
          assert.deepEqual(await selected.locator('code').allTextContents(), eventCodes(queued))
          assert.equal(await selected.locator('.event-actor').textContent(), 'scheduler (system)')
          assert.equal(await rows(page).count(), 4)
          assert(await panel.evaluate(element => element.scrollWidth <= element.clientWidth))
          if ((theme === 'light' && width === 1280) || (theme === 'dark' && width === 768)) {
            await captureHistory(page, theme, width)
          }
          await page.keyboard.press('Tab')
          assert(await panel.getByRole('button', { name: 'Close details' })
            .evaluate(element => element === document.activeElement))
          await page.keyboard.press('Tab')
          const next = panel.getByRole('button', { name: /Inspect attempt/u })
          assert.equal(await next.locator('code').textContent(), attempt)
          assert(await next.evaluate(element => element === document.activeElement))
          await page.keyboard.press('Enter')
          await panel.getByRole('heading', { name: 'Attempt', exact: true }).waitFor()
          assert.equal(await panel.locator('.inspected-id').textContent(), attempt)
          assert.deepEqual(await related.locator('code').allTextContents(), eventCodes(queued))
          assert(await panel.evaluate(element => element.scrollWidth <= element.clientWidth))
          if (theme === 'light' && width !== 1280) await captureHistory(page, theme, width)
          await panel.getByRole('button', { name: /Node instance/u }).click()
          await panel.getByRole('heading', { name: 'Node instance' }).waitFor()
          if (width < 1280) {
            assert(await panel.evaluate(element => element.matches(':modal')))
            await page.keyboard.press('Tab')
            assert(await panel.evaluate(element => element.contains(document.activeElement)))
          }
          if (width === 1280 && theme === 'dark') {
            await refresh(page).focus()
            assert(await refresh(page).evaluate(element => element === document.activeElement))
          }
          if (width === 768 && theme === 'dark') await page.mouse.click(12, 24)
          else await page.keyboard.press('Escape')
          await panel.waitFor({ state: 'detached' })
          assert(await opener.evaluate(element => element === document.activeElement))
          assert.equal(page.url(), origin + timeline)
          await assertPageRows(page, canonicalRows, 'UTC')
        }
      }
      assert.equal(requests, 0)
      stage('scheduled-return')
      await page.setViewportSize({ width: 1280, height: 900 })
      await opener.click()
      const relation = panel.getByRole('button', { name: /Inspect attempt/u })
      await relation.focus()
      await checkPageRead(page, async (observed, began) => {
        await revalidate(page)
        const read = await observed
        await latest(page, read, began)
        return read.response
      })
      assert(await relation.evaluate(element => element === document.activeElement))
      assert.equal(await panel.locator('.inspected-id').textContent(), node)
      await page.keyboard.press('Enter')
      assert.equal(await panel.locator('.inspected-id').textContent(), attempt)
      evidence.checks.push('inspector-revalidated')
      await checkBar(page)
      stage('session-return-position')
      const waitingRows = pageItems(object(bootstrap.other_page))
      const other = string(waitingRows[0]?.run_id)
      await enterRun(page, other)
      stage('session-read-other')
      await navigationRead(page, () => page.keyboard.press('Enter'), other, waitingRows)
      stage('session-inspect-other')
      await inspectFirstRow(page)
      stage('session-back-to-attempt')
      await navigationRead(page, () => page.evaluate(() => { history.back() }), string(run), canonicalRows)
      stage('session-restored-attempt')
      assert.equal(await panel.locator('.inspected-id').textContent(), attempt)
      await followAttempt(page, attempt, canonicalRows, true, false)
      stage('session-draft')
      const draft = await context.newPage()
      watchSafeDiagnostics(draft)
      await draft.goto(origin + '/console/session')
      await draft.getByRole('rowheader', { name: 'default' }).waitFor()
      await confirmAccess(draft)
      await chooseRun(draft, string(namespace), string(run))
      stage('session-replacement')
      const pending = waitEventPage(page, accessPath)
      void pending.catch(() => undefined)
      await withHeldRead(page, context, () => checkPageRead(page, async (observed, began) => {
        await revalidate(page)
        const read = await observed
        await latest(page, read, began)
        return read.response
      }), 'session-replacement', async release => {
        await page.getByRole('button', { name: 'Account and access' }).click()
        await page.getByText('Loading…', { exact: true }).waitFor()
        send({ type: 'switch' })
        const peer = await signInWithoutRun(context, string((await receive()).url), false)
        stage('session-replacement')
        await release()
        const previous = await pending
        assert.equal(previous.status(), 200)
        await page.getByText('Sign in to view this run’s events.').waitFor()
        assert.equal(await rows(page).count(), 0)
        assert.equal(await page.locator('[data-personal], dialog').count(), 0)
        await confirmAccess(page)
        evidence.checks.push('same-owner-late-page-cleared')
        const reads = evidence.routes.event?.length
        await draft.keyboard.press('Enter')
        await draft.getByText('Sign in to view your account.').waitFor()
        assert.equal(draft.url(), origin + '/console/session')
        assert.equal(await draft.locator('textarea, [data-personal], dialog').count(), 0)
        await draft.close()
        await page.evaluate(() => { history.forward() })
        await page.waitForURL(`${origin}/console/runs/${string(namespace)}/${other}`)
        await page.getByText('Sign in to view this run’s events.').waitFor()
        assert.equal(await page.locator('.history-list, [data-personal], dialog').count(), 0)
        assert.equal(evidence.routes.event?.length, reads)
        evidence.checks.push('replacement-position-cleared')
        await changeGrants(context, peer)
      }, undefined, accessPath)
    } finally {
      await context.close()
    }
    checkDiagnostics()
    send({ type: 'finish' })
  } finally {
    checkCleanup(await owner.close())
  }
}

const openById = (page: Page) => page.getByRole('button', { name: 'Open run by ID', exact: true })
const destination = (page: Page) => page.getByRole('textbox', { name: `Run ID in ${string(namespace)}` })

async function enterRun(page: Page, id: string): Promise<void> {
  if (!await openById(page).isVisible()) await page.getByRole('button', { name: 'More', exact: true }).press('Enter')
  await openById(page).press('Enter')
  const input = destination(page)
  assert(await input.evaluate(element => element === document.activeElement))
  await input.fill(id)
}

async function navigationRead(
  page: Page, action: () => Promise<unknown>, id: string, items: Document[], cursor: string | null = null,
): Promise<void> {
  const path = `/console/api/v1/namespaces/${string(namespace)}/runs/${id}/events`
  const address = `${origin}/console/runs/${string(namespace)}/${id}`
  const count = evidence.routes.event?.length ?? 0
  const emptyTarget = retryOnly && !items.length
  if (emptyTarget) stage('empty-run-open')
  await withPageReads(page, path, read => read(async (observed, began) => {
    await action()
    if (emptyTarget) stage('empty-run-response')
    const { response, body } = await observed
    if (emptyTarget) stage('empty-run-identity')
    assert.equal(page.url(), address)
    assert.equal(await page.locator('.run-id').getAttribute('title'), id)
    await assertPageResponse(response, cursor)
    if (items.length) await assertRenderedPage(page, body, items, began)
    else {
      assert.deepEqual(pageItems(body), [])
      if (emptyTarget) stage('empty-run-render')
      await page.getByText('No events yet.').waitFor()
      assert.equal(await rows(page).count(), 0)
    }
    if (emptyTarget) stage('empty-run-access')
    await checkBar(page)
    if (scheduled) await page.evaluate(() => {
      for (const state of ['visible', 'hidden']) {
        Object.defineProperty(document, 'visibilityState', { configurable: true, value: state })
        document.dispatchEvent(new Event('visibilitychange'))
      }
    })
    if (emptyTarget) stage('empty-run-position')
    assert.equal(evidence.routes.event?.length, count + 1)
    assert(await page.evaluate(() => {
      const entry: unknown = history.state
      return typeof entry === 'string' && /^[0-9a-f-]{36}$/u.test(entry)
        && sessionStorage.length === 0 && localStorage.length === 0
        && !document.querySelector('textarea')
    }))
    return response
  }, emptyTarget ? evidence.pagination.latestRead : undefined), 'finish')
  if (emptyTarget) stage('paged-navigation')
}

async function interruptDestination(page: Page): Promise<void> {
  for (const surface of ['opener', 'editor']) {
    stage(`offline-${surface}`)
    if (surface === 'editor') await enterRun(page, string(bootstrap.empty_run))
    else {
      if (!await openById(page).isVisible()) await page.getByRole('button', { name: 'More', exact: true }).press('Enter')
      await openById(page).focus()
    }
    const failed = page.waitForEvent('requestfailed', { predicate: request => isPageRead(request, accessPath) })
    void failed.catch(() => undefined)
    await page.context().setOffline(true)
    try {
      await revalidate(page)
      await page.locator('.history-notice').getByText('CLT001').waitFor()
      assert.equal((await failed).failure()?.errorText, 'net::ERR_INTERNET_DISCONNECTED')
      assert(await retryPage(page).evaluate(element => element === document.activeElement))
      assert.equal(await page.locator('.open-run, .run-destination').count(), 0)
    } finally {
      await page.context().setOffline(false)
    }
    await checkPageRead(page, async (observed, began) => {
      await revalidate(page)
      const read = await observed
      await latest(page, read, began)
      await checkBar(page)
      return read.response
    })
  }
}

async function returnToEarlierPage(page: Page): Promise<void> {
  stage('paged-navigation')
  await checkPageRead(page, async (observed, began) => {
    await earlier(page).press('Enter')
    const { response, body } = await observed
    await assertPageResponse(response, canonicalCursor)
    await assertRenderedPage(page, body, canonicalEarlierRows, began)
    return response
  })
  await inspectFirstRow(page)
  const target = string(bootstrap.empty_run)
  await enterRun(page, target)
  await navigationRead(page, () => page.keyboard.press('Enter'), target, [])
  await navigationRead(page, () => page.evaluate(() => { history.back() }), string(run), canonicalEarlierRows,
    canonicalCursor)
  const selected = page.locator('#event-inspector .source-marker')
  assert(await selected.isVisible())
  await cancelHeldRead(page, page.context(), async () => {
    const emptyPage = waitEventPage(page, `/console/api/v1/namespaces/${string(namespace)}/runs/${target}/events`)
    void emptyPage.catch(() => undefined)
    await page.evaluate(() => { history.forward() })
    const response = await emptyPage
    await assertPageResponse(response, null)
    await page.getByText('No events yet.').waitFor()
    validatedReads.add(response.request())
    await checkBar(page)
  }, 'earlier-refresh')
  await navigationRead(page, () => page.evaluate(() => { history.back() }), string(run), canonicalEarlierRows,
    canonicalCursor)
  assert(await selected.isVisible())
  const id = string(canonicalEarlierRows[0]?.id)
  await page.keyboard.press('Escape')
  assert(await page.getByRole('button', { name: `Inspect step for ${id}` })
    .evaluate(element => element === document.activeElement))
  evidence.checks.push('earlier-selection-restored')
}

async function checkDestination(page: Page, other: string): Promise<void> {
  stage('destination-input')
  const length = await page.evaluate(() => history.length)
  let requests = 0
  const count = () => { requests++ }
  page.on('request', count)
  try {
    await enterRun(page, string(run))
    const input = destination(page)
    const message = page.getByRole('alert')
    await page.keyboard.press('Enter')
    await message.getByText(/already open/u).waitFor()
    for (const value of [other.slice(1), `${other} `, `${other}\n`, other + 'X', origin + timeline, string(namespace)]) {
      await input.fill(value)
      await page.keyboard.press('Enter')
      await message.getByText(/full run ID/u).waitFor()
      assert.equal(await input.getAttribute('aria-invalid'), 'true')
      assert.equal(await input.getAttribute('aria-describedby'), await message.getAttribute('id'))
    }
    await page.getByRole('form', { name: 'Open run by ID' }).getByRole('button', { name: 'Cancel', exact: true }).press('Enter')
    assert(await openById(page).evaluate(el => el === document.activeElement))
    for (const theme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme: theme })
      for (const width of [1280, 768, 375]) {
        await page.setViewportSize({ width, height: 900 })
        await enterRun(page, other)
        assert(await input.evaluate(el => el.scrollWidth <= el.clientWidth && el.matches(':focus-visible')))
        await input.fill('')
        await page.keyboard.press('Enter')
        await message.getByText(/full run ID/u).waitFor()
        const form = page.getByRole('form', { name: 'Open run by ID' })
        assert(await form.evaluate(el => el.scrollWidth <= el.clientWidth
          && Array.from(el.querySelectorAll('button, textarea')).every(item => item.clientHeight + 2 >= 44)))
        await captureHistory(page, theme, width, false, 'destination')
        await page.keyboard.press('Escape')
        assert(await openById(page).evaluate(el => el === document.activeElement))
      }
    }
    assert.equal(await page.evaluate(() => history.length), length)
    assert.equal(page.url(), origin + timeline)
    assert.equal(requests, 0)
  } finally {
    page.off('request', count)
  }
}

async function checkNestedEditor(page: Page, target: string): Promise<void> {
  const panel = page.locator('#event-inspector')
  await enterRun(page, target)
  assert(await destination(page).evaluate(el => el.scrollWidth <= el.clientWidth))
  assert(await panel.evaluate(el => el.scrollWidth <= el.clientWidth))
  await page.keyboard.press('Escape')
  assert(await panel.isVisible())
  assert(await openById(page).evaluate(el => el === document.activeElement))
}

const returnEvent = (page: Page) => page.getByRole('button', { name: /Return to inspected event/u })
const latestEvents = (page: Page) => page.getByRole('button', { name: 'Latest events', exact: true })

async function checkAttempt(
  page: Page, attempt: string, items: Document[], first: boolean, more: boolean,
): Promise<void> {
  const panel = page.getByRole('dialog', { name: 'Attempt history' })
  const matches = items.filter(item => item.run_id === run && item.attempt_id === attempt)
  await panel.waitFor()
  assert.equal(await panel.locator('.inspected-id').textContent(), attempt)
  const status = panel.getByRole('status')
  assert.equal(await panel.locator('h2').getAttribute('aria-describedby'), 'attempt-status')
  assert.equal(await status.getAttribute('id'), 'attempt-status')
  assert.equal(await status.locator('strong').textContent(), first ? 'Latest page' : 'Earlier page')
  assert.deepEqual(await status.locator('span').allTextContents(), [
    matches.length === 0 ? 'No events for this attempt on this page.'
      : `${String(matches.length)} ${matches.length === 1 ? 'match' : 'matches'} on this page`,
    more ? 'Earlier events available.' : 'End of run history.',
  ])
  assert.equal(await earlier(page).count(), more ? 1 : 0)
  assert(await latestEvents(page).isVisible() && await returnEvent(page).isVisible())
  assert.equal(await panel.locator('.source-marker').count(), 0)
  const entries = panel.locator('li')
  assert.equal(await entries.count(), matches.length)
  for (const [index, event] of matches.entries()) {
    const entry = entries.nth(index)
    const actor = object(event.actor)
    const timestamp = string(event.at)
    assert.deepEqual(await entry.locator(':scope > code').allTextContents(), eventCodes(event))
    assert.equal(await entry.locator('strong').textContent(), event.kind)
    await assertTime(entry.locator('time'), timestamp, observationLabel(Date.parse(timestamp), 'UTC'))
    assert.equal(await entry.locator('.event-actor').textContent(), actor.kind === 'system'
      ? `${string(actor.component)} (system)` : `${string(actor.owner)} (${string(actor.kind)})${string(actor.token_id)}`)
  }
  assert.equal(await rows(page).count(), items.length)
  assert.equal(page.url(), origin + timeline)
}

async function followAttempt(
  page: Page, attempt: string, items: Document[], first: boolean, more: boolean,
): Promise<void> {
  const count = evidence.routes.event?.length
  await page.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
  await checkAttempt(page, attempt, items, first, more)
  assert(await page.locator('#inspector-heading').evaluate(el => el === document.activeElement))
  assert.equal(evidence.routes.event?.length, count)
  assert.equal(pendingReads.get(page)?.size, 0)
}

async function attemptPage(
  page: Page, read: ReadPage, control: Locator, expected: Document, cursor: string | null,
  held?: () => Promise<void>,
): Promise<void> {
  const count = evidence.routes.event?.length ?? 0
  await read(async (observed, began) => {
    await control.press('Enter')
    const { response, body } = await observed
    await assertPageResponse(response, cursor)
    assert.equal(body.next_cursor, expected.next_cursor)
    await assertRenderedPage(page, body, pageItems(expected), began)
    assert.equal(evidence.routes.event?.length, count + 1)
    return response
  }, undefined, held)
}

async function chooseAttempt(page: Page, event: Document, attempt: string): Promise<void> {
  await page.getByRole('button', { name: `Inspect step for ${string(event.id)}` }).press('Enter')
  const node = page.getByRole('dialog', { name: 'Node instance', exact: true })
  await node.locator('button.relation').filter({ hasText: attempt }).press('Enter')
  const selected = page.getByRole('dialog', { name: 'Attempt', exact: true })
  await selected.waitFor()
  assert.equal(await selected.locator('.inspected-id').textContent(), attempt)
}

async function attemptAppearance(page: Page): Promise<void> {
  const panel = page.locator('#event-inspector')
  await page.evaluate(async () => { await document.fonts.ready })
  for (const theme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme: theme })
    for (const width of [1280, 768, 375]) {
      await page.setViewportSize({ width, height: 660 })
      await page.locator(width < 1280 ? 'dialog:modal' : 'dialog[open]:not(:modal)').waitFor()
      assert(await panel.evaluate(el => el.scrollWidth <= el.clientWidth
        && el.getBoundingClientRect().width === Math.min(innerWidth, 400)))
      assert.equal(await panel.evaluate(el => getComputedStyle(el).backgroundColor),
        theme === 'light' ? 'rgb(255, 255, 255)' : 'rgb(21, 27, 37)')
      await panel.locator('h2').focus()
      for (const button of [panel.getByRole('button', { name: 'Close details' }), returnEvent(page),
        earlier(page), latestEvents(page)]) {
        await page.keyboard.press('Tab')
        assert(await button.evaluate(el => el === document.activeElement && el.getBoundingClientRect().right <= innerWidth))
      }
      await captureHistory(page, theme, width)
    }
  }
  await checkNestedEditor(page, 'run_00000000000000000000000000')
  evidence.checks.push('attempt-widths-themes-keyboard')
}

async function cancelAttemptReturn(page: Page, refocus = false): Promise<void> {
  stage(refocus ? 'attempt-superseded' : 'attempt-cancel')
  const nextRequest = () => page.waitForRequest(request => isPageRead(request, eventPath))
  const cancellation = (request: Request, phase: string) => {
    assert.equal(new URL(request.url()).searchParams.get('cursor'), canonicalCursor)
    expectedRequests.set(request, phase + ':event')
    const aborted = page.waitForEvent('requestfailed', { predicate: pending => pending === request })
    void aborted.catch(() => undefined)
    return aborted
  }
  const started = nextRequest()
  void started.catch(() => undefined)
  await withHeldRead(page, page.context(), () => returnEvent(page).press('Enter'), evidence.stage, async (_, devtools) => {
    let aborted = cancellation(await started, evidence.stage)
    if (refocus) {
      const next = nextRequest()
      void next.catch(() => undefined)
      const replacement = new Promise<Pause>(resolve => { devtools.once('Fetch.requestPaused', resolve) })
      await revalidate(page)
      await aborted
      stage('attempt-refocus')
      const request = await next
      const pause = await Promise.race([replacement, once(AbortSignal.timeout(browserTimeoutMs), 'abort').then(() => {
        throw new Error('Missing replacement response')
      })])
      assert.equal(pause.responseStatusCode, 200)
      assert.equal(pause.request.url, request.url())
      aborted = cancellation(request, evidence.stage)
    }
    await page.keyboard.press('Escape')
    await aborted
    assert.equal(await page.locator('dialog, .selected').count(), 0)
    if (refocus) await checkBar(page)
  })
  assert.equal(pendingReads.get(page)?.size, 0)
  await assertPageRows(page, canonicalRows, 'UTC')
  evidence.checks.push(refocus ? 'attempt-refocus-aborted' : 'attempt-return-aborted')
}

async function traceAttempts(page: Page): Promise<void> {
  const latest = object(bootstrap.page)
  const middle = object(bootstrap.earlier_page)
  const end = object(bootstrap.end_page)
  const first = string(canonicalRows[0]?.attempt_id)
  const second = string(canonicalEarlierRows[0]?.attempt_id)
  const lastCursor = string(middle.next_cursor)
  const source = object(canonicalRows[1])
  assert.equal(source.attempt_id, second)
  assert.notEqual(first, second)
  assert([...canonicalRows, ...canonicalEarlierRows, ...pageItems(end)]
    .every(event => event.run_id === run && event.node_instance_id === source.node_instance_id))
  await page.setViewportSize({ width: 1280, height: 660 })
  await chooseAttempt(page, source, first)
  await page.evaluate(() => { window.scrollTo(0, 112) })
  await followAttempt(page, first, canonicalRows, true, true)
  await attemptAppearance(page)
  await checkReadTimers(page, async () => {
    await interruptPage(page)
    await withPageReads(page, eventPath, async read => {
      stage('attempt-gap')
      await attemptPage(page, read, retryPage(page), middle, canonicalCursor)
      await checkAttempt(page, first, canonicalEarlierRows, false, true)
      assert(await page.locator('#inspector-heading').evaluate(el => el === document.activeElement))
      stage('attempt-end')
      await attemptPage(page, read, earlier(page), end, lastCursor)
      await checkAttempt(page, first, pageItems(end), false, false)
    })
  })
  evidence.checks.push('attempt-gap-retry-end')
  await withPageReads(page, eventPath, async read => {
    stage('attempt-origin')
    await attemptPage(page, read, returnEvent(page), latest, null)
    assert.equal(await page.locator('.inspected-id').textContent(), first)
    assert.equal(await inspectStep(page.locator('.selected'), string(source.id)).getAttribute('id'), source.id)
    assert.deepEqual(await page.locator('#event-inspector > div > code').allTextContents(), [first, ...eventCodes(source)])
    assert(await page.locator('#inspector-heading').evaluate(el => el === document.activeElement))
    assert.equal(await page.evaluate(() => scrollY), 112)
    await page.keyboard.press('Escape')
    assert.equal(await page.locator('.inspect-event:focus').getAttribute('id'), source.id)
    evidence.checks.push('indirect-attempt-origin')
    stage('attempt-earlier')
    await attemptPage(page, read, earlier(page), middle, canonicalCursor)
    const previous = object(canonicalEarlierRows[0])
    await chooseAttempt(page, previous, second)
    await page.evaluate(() => { window.scrollTo(0, 147) })
    await followAttempt(page, second, canonicalEarlierRows, false, true)
    await attemptPage(page, read, earlier(page), end, lastCursor)
    await checkAttempt(page, second, pageItems(end), false, false)
    stage('attempt-earlier-return')
    await page.setViewportSize({ width: 1280, height: 660 })
    await page.locator('#event-inspector[open]:not(:modal)').waitFor()
    await page.evaluate(() => { window.scrollTo(0, 0) })
    const account = page.getByRole('dialog', { name: 'Account and access' })
    await attemptPage(page, read, returnEvent(page), middle, canonicalCursor, async () => {
      await page.getByRole('button', { name: 'Account and access' }).press('Enter')
      await account.waitFor()
    })
    assert(await account.evaluate(el => el.contains(document.activeElement)))
    await page.keyboard.press('Escape')
    await account.waitFor({ state: 'detached' })
    assert.equal(await page.locator('.inspected-id').textContent(), second)
    evidence.checks.push('attempt-return-account-focus')
    assert.equal(await inspectStep(page.locator('.selected'), string(previous.id)).getAttribute('id'), previous.id)
    assert.deepEqual(await page.locator('#event-inspector li:has(.source-marker) > code').allTextContents(),
      eventCodes(previous))
    assert.equal(await page.evaluate(() => scrollY), 147)
    assert(await page.locator('#inspector-heading').evaluate(el => el === document.activeElement))
    evidence.checks.push('earlier-attempt-origin-empty-end')
    await followAttempt(page, second, canonicalEarlierRows, false, true)
    stage('attempt-latest')
    await attemptPage(page, read, latestEvents(page), latest, null)
    await checkAttempt(page, second, canonicalRows, true, true)
  })
  await cancelAttemptReturn(page)
  await withPageReads(page, eventPath, async read => {
    stage('attempt-repeat-origin')
    await attemptPage(page, read, earlier(page), middle, canonicalCursor)
    await chooseAttempt(page, object(canonicalEarlierRows[0]), second)
    await followAttempt(page, second, canonicalEarlierRows, false, true)
    await attemptPage(page, read, latestEvents(page), latest, null)
  })
  await cancelAttemptReturn(page, true)
  await withPageReads(page, eventPath, async read => {
    stage('attempt-current-after-cancel')
    await read(async (observed, began) => {
      await revalidate(page)
      const { response, body } = await observed
      await assertPageResponse(response, null)
      await assertRenderedPage(page, body, canonicalRows, began)
      assert.equal(await page.locator('dialog, .selected').count(), 0)
      await checkBar(page)
      return response
    })
    stage('attempt-displaced')
    const last = object(canonicalRows.at(-1))
    await chooseAttempt(page, last, first)
    stage('attempt-displaced-follow')
    await followAttempt(page, first, canonicalRows, true, true)
    stage('attempt-displaced-append')
    send({ type: 'append-event' })
    const changed = await receive()
    const current = object(changed.page)
    const previous = object(changed.previous)
    assert(pageItems(current).every(event => event.id !== last.id))
    assert(pageItems(current).some(event => event.attempt_id === first))
    stage('attempt-displaced-return')
    await attemptPage(page, read, returnEvent(page), current, null)
    await page.locator('.history-notice').getByText('The inspected event or its attempt is no longer on this page.').waitFor()
    assert(await page.locator('.timeline-observed h2').evaluate(el => el === document.activeElement))
    assert.equal(await page.locator('dialog, .selected').count(), 0)
    evidence.checks.push('displaced-attempt-origin')
    await attemptPage(page, read, earlier(page), previous, string(current.next_cursor))
    await chooseAttempt(page, last, first)
    await followAttempt(page, first, pageItems(previous), false, true)
    await attemptPage(page, read, latestEvents(page), current, null)
  })
  stage('attempt-denied')
  send({ type: 'remove' })
  assert.equal((await receive()).removed, true)
  const denied = waitEventPage(page)
  void denied.catch(() => undefined)
  await returnEvent(page).press('Enter')
  await assertGrantRevoked(page, denied, page.locator('.history-failure h2'))
  assert.equal(await page.locator('.attempt-status').count(), 0)
  assert(await page.evaluate(() => history.state === null && sessionStorage.length === 0 && localStorage.length === 0))
  evidence.checks.push('attempt-return-denied')
}

async function attemptJourney(): Promise<void> {
  const owner = await profile('attempt-chromium', true)
  try {
    const browser = await owner.startBrowser()
    const context = await historyContext(browser, 'UTC')
    try {
      stage('attempt-sign-in')
      const page = await context.newPage()
      watchSafeDiagnostics(page)
      await signIn(page, context, string(bootstrap.url), 'UTC')
      await traceAttempts(page)
      await page.getByRole('dialog').getByRole('button', { name: 'Sign out' }).click()
      await page.getByText('Sign in to view this run’s events.').waitFor()
      assert.deepEqual(evidence.routes.signIn, [303])
      assert.deepEqual(evidence.routes.signOut, [204])
      assert.deepEqual(evidence.routes.event, [...Array<number>(14).fill(200), 403])
      assert.equal(pendingReads.get(page)?.size, 0)
    } finally {
      await context.close()
    }
    checkDiagnostics()
  } finally {
    checkCleanup(await owner.close())
  }
  send({ type: 'finish' })
}

async function navigationJourney(): Promise<void> {
  stage('navigation-sign-in')
  const owner = await profile('navigation-chromium', true)
  try {
    const browser = await owner.startBrowser()
    const context = await historyContext(browser, 'UTC')
    try {
      const page = await context.newPage()
      watchSafeDiagnostics(page)
      await signIn(page, context, string(bootstrap.url), 'UTC')
      const otherRows = pageItems(object(bootstrap.other_page))
      const waiting = otherRows.find(item => item.kind === 'node.waiting')
      const queued = canonicalRows.find(item => item.kind === 'node.queued')
      assert(waiting && queued && waiting.attempt_id === null)
      assert.equal(waiting.reason, 'concurrency_limit')
      const other = string(waiting.run_id)
      assert(other !== run && waiting.node_instance_id !== queued.node_instance_id)
      await page.evaluate(async () => { await document.fonts.ready })
      await checkDestination(page, other)
      await page.setViewportSize({ width: 375, height: 660 })
      await page.getByRole('button', { name: 'Account and access' }).press('Enter')
      await page.getByRole('radio', { name: 'Light' }).check()
      await page.keyboard.press('Escape')
      stage('scheduled-attempt')
      await page.getByRole('button', { name: `Inspect step for ${string(queued.id)}` }).press('Enter')
      await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
      await followAttempt(page, string(queued.attempt_id), canonicalRows, true, false)
      assert.equal(await page.locator('#event-inspector li').count(), 1)
      await withPageReads(page, eventPath, async read => {
        await attemptPage(page, read, returnEvent(page), object(bootstrap.page), null)
      })
      assert.deepEqual(await page.locator('#event-inspector li:has(.source-marker) code').allTextContents(),
        eventCodes(queued))
      assert(await page.locator('#inspector-heading').evaluate(el => el === document.activeElement))
      evidence.checks.push('scheduled-attempt-return')
      await page.keyboard.press('Escape')
      stage('inspect-first-run')
      await page.getByRole('button', { name: `Inspect step for ${string(queued.id)}` }).press('Enter')
      await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
      await checkNestedEditor(page, other)
      assert(await page.getByRole('dialog', { name: 'Attempt' }).isVisible())
      await page.evaluate(() => { window.scrollTo(0, 112) })
      await enterRun(page, other)
      await checkReadTimers(page, async () => {
        stage('open-second-run')
        await navigationRead(page, () => page.keyboard.press('Enter'), other, otherRows)
        assert.equal(await page.locator('#event-inspector').count(), 0)
        assert(await page.locator('h1').evaluate(el => el === document.activeElement))
        assert.equal(await page.locator('main').getAttribute('data-theme'), 'light')
        await page.evaluate(() => { window.scrollTo(0, 112) })
        await page.getByRole('button', { name: `Inspect step for ${string(waiting.id)}` }).press('Enter')
        const panel = page.locator('#event-inspector')
        await panel.waitFor()
        const offset = await page.evaluate(() => scrollY)
        assert(offset > 0)
        stage('return-to-attempt')
        await navigationRead(page, () => page.evaluate(() => { history.back() }), string(run), canonicalRows)
        assert.equal(await panel.locator('.inspected-id').textContent(), queued.attempt_id)
        assert(await panel.locator('h2').evaluate(el => el === document.activeElement))
        stage('forward-to-wait')
        await navigationRead(page, () => page.evaluate(() => { history.forward() }), other, otherRows)
        assert.equal(await panel.locator('.inspected-id').textContent(), waiting.node_instance_id)
        const selected = panel.locator('li:has(.source-marker)')
        assert.deepEqual(await selected.locator('code').allTextContents(),
          [string(waiting.node_path), 'concurrency_limit', string(waiting.id)])
        assert.equal(await selected.locator('.event-reason').innerText(), 'Recorded when the wait started · concurrency_limit')
        assert.equal(await page.evaluate(() => scrollY), offset)
      })
      let back = true
      for (const theme of ['light', 'dark'] as const) {
        if (theme === 'dark') {
          stage('switch-navigation-theme')
          await page.locator('#event-inspector[open]:not(:modal)').waitFor()
          await page.getByRole('button', { name: 'Account and access' }).press('Enter')
          await page.getByRole('radio', { name: 'Dark' }).check()
          await page.keyboard.press('Escape')
        }
        for (const width of [375, 768, 1280]) {
          stage(`return-${theme}-${String(width)}`)
          await page.setViewportSize({ width, height: 540 })
          await page.evaluate(() => { window.scrollTo(0, 112) })
          await navigationRead(page, () => page.evaluate(reverse => {
            if (reverse) history.back()
            else history.forward()
          }, back), back ? string(run) : other, back ? canonicalRows : otherRows)
          const panel = page.locator('#event-inspector')
          assert.equal(await panel.locator('.inspected-id').textContent(),
            back ? queued.attempt_id : waiting.node_instance_id)
          assert(await panel.locator('h2').evaluate(el => el === document.activeElement))
          assert.equal(await page.evaluate(() => scrollY), 112)
          assert.equal(await page.locator('main').getAttribute('data-theme'), theme)
          stage(`nested-${theme}-${String(width)}`)
          await checkNestedEditor(page, back ? other : string(run))
          back = !back
        }
      }
      stage('fresh-same-address')
      await enterRun(page, string(run))
      stage('fresh-read')
      await navigationRead(page, () => page.keyboard.press('Enter'), string(run), canonicalRows)
      stage('fresh-inspect')
      assert.equal(await page.locator('#event-inspector').count(), 0)
      await chooseAttempt(page, queued, string(queued.attempt_id))
      stage('fresh-follow')
      await followAttempt(page, string(queued.attempt_id), canonicalRows, true, false)
      stage('fresh-back-to-other')
      await navigationRead(page, () => page.evaluate(() => { history.back() }), other, otherRows)
      stage('fresh-restored-other')
      assert.equal(await page.locator('.inspected-id').textContent(), waiting.node_instance_id)
      stage('fresh-back-to-run')
      await navigationRead(page, () => page.evaluate(() => { history.back() }), string(run), canonicalRows)
      assert.equal(await page.locator('#event-inspector').count(), 0)
      stage('navigation-reload')
      await inspectFirstRow(page)
      await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
      await followAttempt(page, string(queued.attempt_id), canonicalRows, true, false)
      await reload(page)
      assert.equal(await page.locator('#event-inspector').count(), 0)
      assert.equal(context.pages().length, 1)
      assert.deepEqual(evidence.routes.signIn, [303])
      await chooseAttempt(page, queued, string(queued.attempt_id))
      await followAttempt(page, string(queued.attempt_id), canonicalRows, true, false)
      await signOut(page).click()
      await page.getByText('Sign in to view this run’s events.').waitFor()
      assert.equal(await page.locator('dialog, .history-list').count(), 0)
      assert.deepEqual(evidence.routes.signOut, [204])
    } finally {
      await context.close()
    }
    await bookmarkJourney(browser)
    assert.deepEqual(evidence.routes.signIn, [303, 303])
    assert.deepEqual(evidence.routes.signOut, [204, 204])
    checkDiagnostics()
  } finally {
    checkCleanup(await owner.close())
  }
  send({ type: 'finish' })
}

async function retryJourney(): Promise<void> {
  const owner = await profile('retry-chromium', true)
  try {
    const browser = await owner.startBrowser()
    const context = await historyContext(browser, 'UTC')
    try {
      stage('retry-sign-in')
      const page = await context.newPage()
      watchSafeDiagnostics(page)
      await signIn(page, context, string(bootstrap.url), 'UTC')
      assert.deepEqual(await receive(), { authorized: true })
      await checkReadTimers(page, () => retryEarlier(page))
      assert.deepEqual(evidence.routes.event, [200, 200, 200])
      await interruptDestination(page)
      await returnToEarlierPage(page)
      stage('retry-sign-out')
      const logout = page.waitForResponse(response => response.url() === origin + '/api/v1/auth/session'
        && response.request().method() === 'DELETE')
      await withHeldRead(page, context, () => signOut(page).click(), 'logout-traversal', async release => {
        await page.getByText('Signing out…').waitFor()
        await page.evaluate(() => { history.forward() })
        await page.waitForURL(`${origin}/console/runs/${string(namespace)}/${string(bootstrap.empty_run)}`)
        await page.getByText('Signing out…').waitFor()
        assert.equal(await page.locator('.history-list, [data-personal], dialog').count(), 0)
        await release()
      }, undefined, '/api/v1/auth/session', 204)
      const response = await logout
      assert.equal(response.status(), 204)
      assert.equal(await response.request().headerValue('origin'), origin)
      assert.match(string(await response.request().headerValue('x-csrf-token')), /^[0-9a-f]{64}$/u)
      await page.getByRole('status').filter({ hasText: 'Sign in to view this run’s events.' }).waitFor()
      assert.equal(await rows(page).count(), 0)
      assert.equal(await retryPage(page).count(), 0)
      assert.equal(await refresh(page).count(), 0)
      assert(!(await context.cookies(origin)).some(cookie => cookie.name.startsWith('__Host-kora_')))
      assert.deepEqual(evidence.routes.signIn, [303])
      assert.deepEqual(evidence.routes.event, [200, 200, 200, 200, 200, 200, 200, 200, 200, 200])
      assert.deepEqual(evidence.routes.signOut, [204])
    } finally {
      await context.close()
    }
    checkDiagnostics()
  } finally {
    checkCleanup(await owner.close())
  }
  send({ type: 'finish' })
}

async function trustedJourney(): Promise<void> {
  const owner = await profile('trusted-chromium', true)
  try {
    const browser = await owner.startBrowser()
    const context = await historyContext(browser, 'UTC')
    try {
      const outside = await context.newPage()
      await checkSecondAuthority(outside, owner)
      await outside.close()
      stage('native-sign-in')
      signInStep('open-page')
      const page = await context.newPage()
      watchSafeDiagnostics(page)
      const signInUrl = string(bootstrap.url)
      await withPageReads(page, eventPath, async readPage => {
        await signIn(page, context, signInUrl, 'UTC', readPage)
        evidence.checks.push('utc-timestamps')
        signInStep('open-replay')
        const replay = await context.newPage()
        try {
          watchSafeDiagnostics(replay)
          signInStep('replay-navigation')
          const refused = await replay.goto(signInUrl, { waitUntil: 'domcontentloaded' })
          signInStep('replay-response')
          assert.equal(refused?.status(), 401)
          const body: unknown = await refused.json()
          assert.equal(object(object(body).error).code, 'API009')
          signInStep('close-replay')
        } finally {
          await replay.close()
        }
        signInStep('canonical-cookie')
        const cookieOnly = await page.evaluate(async path => {
          const response = await fetch(path)
          const body: unknown = await response.json()
          return { status: response.status, body }
        }, eventPath.replace('/console', ''))
        assert.equal(cookieOnly.status, 401)
        assert.equal(object(object(cookieOnly.body).error).code, 'API009')
        signInStep('complete')
        stage('responsive-appearance')
        await appearance(page)
        await longIdentity(page, context, readPage)
        stage('pagination')
        await paginate(page, readPage)
      })
      stage('reload')
      await reload(page)
      stage('obsolete-read')
      await page.setViewportSize({ width: 1280, height: 900 })
      await inspectFirstRow(page)
      await checkObsoleteRead(page, context)
      assert.equal(await page.locator('#event-inspector').count(), 0)
      stage('denied-and-missing')
      await openCurrentRun(page)
      await inspectFirstRow(page)
      await checkRefusal(page, 'installed_browser_denied', string(denied), 403, 'You don’t have access')
      await checkRefusal(page, string(namespace), 'run_00000000000000000000000000', 404, 'Run not found.')
      stage('sign-out')
      await openCurrentRun(page)
      await reload(page)
      await inspectFirstRow(page)
      const background = await context.newPage()
      try {
        watchSafeDiagnostics(background)
        await background.bringToFront()
        const oldResponse = waitEventPage(background)
        void oldResponse.catch(() => undefined)
        await withHeldRead(
          background, context, () => background.goto(origin + timeline, { waitUntil: 'domcontentloaded' }),
          'shared-session', async release => {
            assert.equal(await rows(background).count(), 0)
            await checkBar(background)
            await page.bringToFront()
            await refresh(page).and(page.locator('[aria-disabled=false]')).waitFor()
            await page.getByRole('dialog', { name: 'Node instance' }).waitFor()
            await cancelHeldRead(page, context, async () => {
              assert.equal(await rows(page).count(), canonicalRows.length)
              const logout = page.waitForResponse(response => routeClass(response.url()) === 'signOut'
                && response.request().method() === 'DELETE')
              await signOut(page).click()
              assert.equal(await page.locator('#event-inspector').count(), 0)
              const signedOut = await logout
              assert.equal(signedOut.status(), 204)
              assert.equal(await signedOut.request().headerValue('origin'), origin)
              assert.match(string(await signedOut.request().headerValue('x-csrf-token')), /^[0-9a-f]{64}$/u)
              await page.getByRole('status').filter({ hasText: 'Sign in to view this run’s events.' }).waitFor()
            }, 'logout')
            assert(!(await context.cookies(origin)).some(cookie => cookie.name.startsWith('__Host-kora_')))
            await release()
            const response = await oldResponse
            assert.equal(response.status(), 200)
            evidence.sharedSession.staleCheckReached = true
            await background.getByRole('status').filter({ hasText: 'Sign in to view this run’s events.' }).waitFor()
            assert.equal(await rows(background).count(), 0)
            validatedReads.add(response.request())
            evidence.checks.push('shared-session-obsolete-response-refused')
          },
          evidence.sharedSession,
        )
      } finally {
        await background.close()
      }
      stage('expired-authority')
      await page.close()
      const localContext = await historyContext(browser, 'Europe/Moscow')
      try {
        const relogin = await localContext.newPage()
        watchSafeDiagnostics(relogin)
        send({ type: 'relogin' })
        await signIn(relogin, localContext, string((await receive()).url), 'Europe/Moscow')
        evidence.checks.push('moscow-timestamps')
        await inspectFirstRow(relogin)
        send({ type: 'expire' })
        const successor = string((await receive()).url)
        await loseAuthority(relogin)
        stage('revoked-authority')
        const another = await localContext.newPage()
        await relogin.close()
        watchSafeDiagnostics(another)
        await signIn(another, localContext, successor, 'Europe/Moscow')
        await inspectFirstRow(another)
        send({ type: 'revoke' })
        assert.equal((await receive()).revoked, true)
        await loseAuthority(another)
      } finally {
        await localContext.close()
      }
      checkDiagnostics()
      send({ type: 'finish' })
    } catch (error) {
      if (evidence.stage === 'native-sign-in') evidence.nativeSignIn.failedStep = evidence.nativeSignIn.step
      if (evidence.stage === 'pagination') evidence.pagination.failedStep = evidence.pagination.step
      throw error
    } finally {
      await context.close()
      evidence.pagination.contextSettled = true
    }
  } finally {
    checkCleanup(await owner.close())
    evidence.pagination.ownerSettled = true
  }
}

try {
  if (accessOnly) {
    await accessJourney()
  } else if (attemptHistory) {
    await attemptJourney()
  } else if (navigating) {
    await navigationJourney()
  } else if (scheduled) {
    await scheduledJourney()
  } else if (retryOnly) {
    await retryJourney()
  } else {
    await checkUntrustedCertificate()
    stage('proxy-destination')
    await trustedJourney()
  }
  stage('complete')
  evidence.status = 'passed'
} catch (error) {
  const failure = error instanceof assert.AssertionError ? 'assertion-refused'
    : error instanceof Error && error.name === 'TimeoutError' ? 'operation-timed-out' : 'operation-refused'
  evidence.checks.push(failure)
  process.exitCode = 1
} finally {
  input.close()
  process.stdin.pause()
  await closeOwners()
  limits.close()
  if (cancellation.signal.aborted || limits.failed) {
    evidence.status = 'failed'
    process.exitCode = 1
  }
  await writeFile(join(output, navigating ? 'navigation-report.json' : retryOnly ? 'retry-report.json' : 'report.json'), JSON.stringify(evidence, null, 2))
  process.removeListener('SIGTERM', stop)
  process.removeListener('SIGINT', stop)
}

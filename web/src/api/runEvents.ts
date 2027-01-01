import { listRunEvents } from './generated/run-events'
import type { AdmissionWaitReason, ApiError, ListRunEventsResponse, RunEvent } from './generated/run-events'
import { detachRunEventsBody, RunEventsFailure } from './runEventsBody'

const deadlineMs = 15_000
const loopbackHttpPattern = /^http:\/\/127\.0\.0\.1:([1-9][0-9]{0,4})$/u
const loopbackHttpsPattern = /^https:\/\/127\.0\.0\.1(?::([1-9][0-9]{0,4}))?$/u
const hostLabelPattern = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/u
const namespacePattern = /^[a-z][a-z0-9_]{0,63}$/u
const ulidPattern = /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/u
const cursorPattern = /^[A-Za-z0-9_-]{1,8192}$/u
const requestIdPattern = /^(?:req_[a-zA-Z0-9_-]{1,252}|[0-9a-f]{32})$/u
const serverCodePattern = /^(?:API|IR|DSL|RT|POL)[0-9]{3}$/u
const pageKeys = ['graph', 'graph_version_id', 'graph_version_number', 'items', 'observed_at', 'next_cursor'] satisfies (keyof ListRunEventsResponse)[]
const rowKeys = ['id', 'kind', 'at', 'actor', 'run_id', 'node_instance_id', 'attempt_id'] satisfies (keyof RunEvent)[]
const detailKeys = ['node_path', 'selected_targets', 'reason'] satisfies (keyof RunEvent)[]
const failureReasons = new Set<string>(Object.keys({
  harness_error: true, command_failed: true, timeout: true, events_exhausted: true, budget_exhausted: true,
  artifact_invalid: true, attempt_failed: true, approval_rejected: true, approval_expired: true,
  candidate_moved: true, wait_expired: true, stalled: true, provider_limited: true, protected_path_modified: true,
  secret_leak: true, integrity_error: true, infrastructure: true, cel_bound_exceeded: true, cancelled: true,
  config_error: true, worker_shutdown: true, workspace_unavailable: true, nonzero_exit: true, invalid_topic: true,
  unknown_message_id: true, duplicate_message_id: true, missing_message_id: true, unknown_candidate_id: true,
  duplicate_candidate_id: true, manual_source_verification: true,
} satisfies Record<Exclude<NonNullable<RunEvent['reason']>, AdmissionWaitReason>, true>))
const systemActorKeys = ['kind', 'component']
const tokenActorKeys = ['kind', 'owner', 'token_id']

type RunEventsRequest = {
  origin: string
  authorization: string
  namespace: string
  run: string
  limit?: number
  cursor?: string | null
  signal?: AbortSignal
  fetch: typeof fetch
}

type BrowserSelection = Omit<RunEventsRequest, 'origin' | 'authorization' | 'fetch'>
type BrowserRequest = Omit<RunEventsRequest, 'authorization'> & { authorization?: never }
type RequestInput = RunEventsRequest | BrowserRequest

type ErrorEnvelope = {
  error: Pick<ApiError, 'message' | 'retryable' | 'request_id'> & {
    code: string
    location: null
    details: Record<string, unknown>
  }
}

type FailureCode = NonNullable<RunEventsFailure['code']>
type FailureReason = Exclude<RunEventsFailure['reason'], 'cancelled'>

type RunEventsResult = { kind: 'page'; page: ListRunEventsResponse; requestId: string | null } | ReadFailure

export type ReadFailure =
  | {
    kind: 'api-error'
    status: number
    error: ErrorEnvelope
    responseText: string
    requestId: string | null
    errorRequestId: string | null
  }
  | { kind: 'client-error'; code: FailureCode; reason: FailureReason; requestId: string | null }
  | { kind: 'cancelled'; requestId: string | null }

type Destination = { url: URL; token: string | undefined }
type ErrorPolicy = { status: number; message?: string; mayRetry?: boolean }

const knownErrors: Partial<Record<string, ErrorPolicy>> = {
  API001: { status: 404 },
  API002: { status: 409, mayRetry: true },
  API003: { status: 422 },
  API004: { status: 409 },
  API005: { status: 403 },
  API006: { status: 409 },
  API007: { status: 401 },
  API008: { status: 409 },
  API009: { status: 401, message: 'Authentication is required.' },
  API010: { status: 500, message: 'Internal operation failure.', mayRetry: true },
  API011: { status: 503, message: 'Required service is unavailable.', mayRetry: true },
  API012: { status: 405, message: 'Request method is not allowed.' },
  API013: { status: 501, message: 'Request method is not implemented.' },
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function hasExactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  return Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key))
}

function exactMatch(pattern: RegExp, value: string): boolean {
  return pattern.exec(value)?.[0] === value
}

function validUnicode(value: string): boolean {
  for (let index = 0; index < value.length; index++) {
    const code = value.charCodeAt(index)
    if (code < 0xd800 || code > 0xdfff) continue
    if (code >= 0xdc00 || index + 1 === value.length) return false
    const low = value.charCodeAt(++index)
    if (low < 0xdc00 || low > 0xdfff) return false
  }
  return true
}

function validJsonUnicode(value: unknown): boolean {
  if (typeof value === 'string') return validUnicode(value)
  if (Array.isArray(value)) return value.every(validJsonUnicode)
  if (isRecord(value)) {
    return Object.entries(value).every(([name, item]) => validUnicode(name) && validJsonUnicode(item))
  }
  return true
}

function boundedText(value: unknown, limit: number): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 2 * limit
    && Array.from(value).length <= limit
}

export function prefixedId(value: unknown, prefix = ''): value is string {
  return typeof value === 'string' && value.length === prefix.length + 26
    && value.startsWith(prefix) && ulidPattern.test(value.slice(prefix.length))
}

function instant(value: unknown): value is string {
  if (typeof value !== 'string' || !exactMatch(/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$/u, value)
    || value.startsWith('0000')) return false

  const milliseconds = value.slice(0, 23) + 'Z'
  const date = new Date(milliseconds)
  return Number.isFinite(date.getTime()) && date.toISOString() === milliseconds
}

function identifier(value: unknown): value is string {
  if (typeof value !== 'string' || value.length === 0 || value.length > 256) return false
  for (let index = 0; index < value.length; index++) {
    const code = value.charCodeAt(index)
    if (code < 33 || code > 126) return false
  }
  return true
}

function eventActor(value: unknown): value is RunEvent['actor'] {
  if (!isRecord(value)) return false
  const { kind, component, owner, token_id } = value
  return (kind === 'system' && component === 'scheduler' && hasExactKeys(value, systemActorKeys))
    || ((kind === 'user' || kind === 'service') && identifier(owner) && identifier(token_id)
      && hasExactKeys(value, tokenActorKeys))
}

export function nodePath(value: unknown): value is string {
  return typeof value === 'string'
    && exactMatch(/^[a-z][a-z0-9_]{0,63}(?:@[1-9][0-9]{0,2}\.[a-z][a-z0-9_]{0,63})?$/u, value)
}

export function subgraphStop(event: RunEvent) {
  if (!event.node_instance_id || event.attempt_id !== null || !event.node_path || event.node_path.includes('@')) return
  const { kind } = event
  if (kind === 'subgraph.exhausted' || kind === 'subgraph.retry_denied' || kind === 'subgraph.sibling_failed') return kind
}

export function isAdmissionWaitReason(reason: unknown): reason is AdmissionWaitReason {
  return reason === 'concurrency_limit' || reason === 'execution_recovery'
}

function eventRow(value: unknown, run: string): value is RunEvent {
  if (!isRecord(value) || !hasExactKeys(value, [...rowKeys, ...detailKeys.filter(key => Object.hasOwn(value, key))])) return false
  const { id, kind, at, actor, run_id, node_instance_id, attempt_id, node_path, selected_targets, reason } = value
  if (!eventActor(actor) || (node_path != null && !nodePath(node_path))) return false
  if (reason != null) {
    if (kind === 'node.waiting') {
      if (!isAdmissionWaitReason(reason) || node_instance_id === null || attempt_id !== null || actor.kind !== 'system') return false
    } else if (typeof reason !== 'string' || !failureReasons.has(reason)) return false
  }
  if (selected_targets != null && (kind !== 'branch.selected' || !Array.isArray(selected_targets)
    || selected_targets.length > 64 || !selected_targets.every((target: unknown) => target === '$fail_attempt'
      || (typeof target === 'string' && exactMatch(namespacePattern, target))))) return false
  return prefixedId(id, 'event_') && run_id === run && boundedText(kind, 255) && !kind.includes('\0')
    && instant(at)
    && (node_instance_id === null || prefixedId(node_instance_id, 'node_'))
    && (attempt_id === null || prefixedId(attempt_id, 'att_'))
}

function cursor(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(cursorPattern, value)
}

function eventPage(value: unknown, run: string, limit: number): value is ListRunEventsResponse {
  if (!isRecord(value) || !hasExactKeys(value, pageKeys)) return false
  const { items, observed_at, next_cursor, graph, graph_version_id, graph_version_number } = value
  if (typeof graph !== 'string' || !exactMatch(namespacePattern, graph)
    || typeof graph_version_id !== 'string' || !exactMatch(/^gv_[0-9A-HJKMNP-TV-Z]{26}$/u, graph_version_id)
    || typeof graph_version_number !== 'number' || !Number.isInteger(graph_version_number)
    || graph_version_number < 1 || graph_version_number > 2147483647) return false
  if (!Array.isArray(items) || items.length > limit || !instant(observed_at)
    || (next_cursor !== null && !cursor(next_cursor))) return false

  let previous: string | undefined
  for (const item of items as readonly unknown[]) {
    if (!eventRow(item, run) || (previous !== undefined && item.id >= previous)) return false
    previous = item.id
  }
  return true
}

function safeCorrelation(value: string | null, token: string | undefined): string | null {
  return value !== null && (token === undefined || !value.includes(token))
    && (exactMatch(requestIdPattern, value) || exactMatch(ulidPattern, value)) ? value : null
}

function errorEnvelope(value: unknown, status: number): value is ErrorEnvelope {
  if (!isRecord(value) || !isRecord(value.error)) return false
  const { code, message, location, retryable, details, request_id } = value.error
  if (typeof code !== 'string' || !exactMatch(serverCodePattern, code) || !boundedText(message, 1024)
    || location !== null || typeof retryable !== 'boolean' || !isRecord(details)
    || !boundedText(request_id, 256)) return false

  const known = knownErrors[code]
  return known === undefined || (known.status === status
    && (known.message === undefined || known.message === message)
    && (!retryable || known.mayRetry === true))
}

function bearerCharacter(code: number): boolean {
  return (code >= 48 && code <= 57) || (code >= 65 && code <= 90) || (code >= 97 && code <= 122)
    || code === 43 || code === 45 || code === 46 || code === 47 || code === 95 || code === 126
}

function bearerToken(authorization: string): string | null {
  if (authorization.slice(0, 6).toLowerCase() !== 'bearer' || authorization.charCodeAt(6) !== 32) return null

  let start = 7
  while (authorization.charCodeAt(start) === 32) start++
  const length = authorization.length - start
  if (length === 0 || length > 4096) return null

  let index = start
  while (bearerCharacter(authorization.charCodeAt(index))) index++
  if (index === start) return null
  while (authorization.charCodeAt(index) === 61) index++
  return index === authorization.length ? authorization.slice(start) : null
}

export function validRunEventsScope(namespace: string, run: string): boolean {
  return exactMatch(namespacePattern, namespace) && prefixedId(run, 'run_')
}

function allowedLoopbackOrigin(pattern: RegExp, origin: string): boolean {
  const match = pattern.exec(origin)
  return match !== null && match[0] === origin && (match[1] === undefined || Number(match[1]) <= 65_535)
}

export function allowedBrowserOrigin(origin: string): boolean {
  if (typeof document === 'undefined'
    || document.querySelector('meta[name="kora-auth-mode"]')?.getAttribute('content') !== 'oidc') {
    return allowedLoopbackOrigin(loopbackHttpsPattern, origin)
      || (typeof window !== 'undefined' && origin === window.location.origin
        && allowedLoopbackOrigin(loopbackHttpPattern, origin))
  }
  if (origin !== window.location.origin) return false
  const url = URL.parse(origin)
  return url !== null && url.protocol === 'https:' && url.origin === origin && url.port !== '0'
    && url.hostname.length <= 253 && url.hostname.split('.').every(label => exactMatch(hostLabelPattern, label))
}

function destination(input: RequestInput, browser: boolean): Destination {
  const token = browser ? undefined : bearerToken(input.authorization ?? '') ?? undefined
  const allowed = browser ? allowedBrowserOrigin(input.origin)
    : allowedLoopbackOrigin(loopbackHttpPattern, input.origin) && token !== undefined
  const { namespace, run, limit, cursor: position } = input
  if (!allowed || !validRunEventsScope(namespace, run)
    || (limit !== undefined && (!Number.isInteger(limit) || limit < 1 || limit > 100))
    || (position != null && !cursor(position))) throw new RunEventsFailure('destination_policy')

  const url = new URL('/api/v1/namespaces/' + namespace + '/runs/' + run + '/events', input.origin)
  if (limit !== undefined) url.searchParams.set('limit', String(limit))
  if (position != null) url.searchParams.set('cursor', position)
  return { url, token }
}

function localFailure(error: unknown, requestId: string | null): ReadFailure {
  const failure = error instanceof RunEventsFailure ? error : new RunEventsFailure('schema')
  const { code, reason } = failure
  if (reason === 'cancelled') return { kind: 'cancelled', requestId }
  if (code === null) throw new Error('The run events failure classification was invalid.')
  return { kind: 'client-error', code, reason, requestId }
}

export type BrowserSession = { marker: string; expire: () => void; onAccessLost?: () => void }
export type Exchange = { requestId: string | null; errorText: string | null; status?: number; session?: BrowserSession & { signal?: AbortSignal } }

export function apiFailure(
  status: number, error: unknown, exchange: Exchange, token?: string,
): ReadFailure {
  const { requestId, errorText } = exchange
  if (errorText === null || !errorEnvelope(error, status) || !validJsonUnicode(error)) {
    throw new RunEventsFailure('status_envelope')
  }
  const errorRequestId = safeCorrelation(error.error.request_id, token ?? exchange.session?.marker)
  return { kind: 'api-error', status, error, responseText: errorText, requestId, errorRequestId }
}

export async function readResponse(
  fetchPage: () => Promise<Response>, check: () => void, exchange: Exchange, token?: string,
  allowCreated = false, bodyLimit?: number,
): Promise<Response> {
  const response = await fetchPage().catch(() => { throw new RunEventsFailure('connection') })
  const { session } = exchange
  exchange.status = response.status
  exchange.requestId = safeCorrelation(response.headers.get('x-request-id'), token ?? session?.marker)
  try {
    if (response.status === 401 && session && !session.signal?.aborted) session.onAccessLost?.()
    const detached = await detachRunEventsBody(response, check, allowCreated, bodyLimit)
    exchange.errorText = detached.errorText
    return detached.response
  } finally {
    if (response.status === 401 && session && !session.signal?.aborted) session.expire()
  }
}

function runBudget(caller: AbortSignal | undefined, duration = deadlineMs) {
  const timeout = new AbortController()
  const expires = performance.now() + duration
  const signal = caller === undefined ? timeout.signal : AbortSignal.any([caller, timeout.signal])
  const timer = globalThis.setTimeout(() => { timeout.abort() }, duration)
  const check = () => {
    if (caller?.aborted) throw new RunEventsFailure('cancelled')
    if (timeout.signal.aborted || performance.now() >= expires) {
      timeout.abort()
      throw new RunEventsFailure('deadline')
    }
  }
  return { signal, check, release: () => { globalThis.clearTimeout(timer) } }
}

async function readPage(input: RequestInput, browser: boolean, session?: BrowserSession): Promise<RunEventsResult> {
  const budget = runBudget(input.signal)
  const exchange: Exchange = {
    requestId: null,
    errorText: null,
    session: session && { ...session, signal: input.signal },
  }
  try {
    budget.check()
    const { url, token } = destination(input, browser)
    const credentials = browser ? 'same-origin' : 'omit'
    const authorization = input.authorization ?? null
    const fetchPage: typeof fetch = async (request, init) => {
      if (!(request instanceof Request) || init !== undefined || request.url !== url.href
        || request.method !== 'GET' || request.body !== null || request.redirect !== 'error'
        || request.credentials !== credentials || request.headers.get('authorization') !== authorization) {
        throw new RunEventsFailure('destination_policy')
      }
      budget.check()
      const requestFetch = input.fetch
      const wire = browser
        ? new Request(new URL(`/console${url.pathname}${url.search}`, url), request)
        : request
      return readResponse(() => requestFetch(wire), budget.check, exchange, token)
    }
    const result = await listRunEvents({
      baseUrl: input.origin,
      path: { ns: input.namespace, run: input.run },
      query: { limit: input.limit, cursor: input.cursor },
      headers: { Accept: 'application/json', Authorization: authorization },
      signal: budget.signal,
      redirect: 'error',
      credentials,
      mode: browser ? 'same-origin' : 'cors',
      cache: 'no-store',
      fetch: fetchPage,
      parseAs: 'json',
      responseStyle: 'fields',
      throwOnError: false,
    })
    budget.check()
    const status = result.response?.status
    const { requestId } = exchange
    if (status === undefined) return localFailure(result.error, requestId)
    if (status !== 200) {
      const failure = apiFailure(status, result.error, exchange, token)
      budget.check()
      return failure
    }
    if (result.error !== undefined) throw new RunEventsFailure('json')
    if (!eventPage(result.data, input.run, input.limit ?? 100) || !validJsonUnicode(result.data)) {
      throw new RunEventsFailure('schema')
    }
    budget.check()
    return { kind: 'page', page: result.data, requestId }
  } catch (error) {
    try {
      budget.check()
    } catch (expired) {
      return localFailure(expired, exchange.requestId)
    }
    return localFailure(error, exchange.requestId)
  } finally {
    budget.release()
  }
}

export function readRunEvents(input: RunEventsRequest): Promise<RunEventsResult> {
  return readPage(input, false)
}

export async function readBrowserRunEvents(input: BrowserSelection, session?: BrowserSession & {
  onDenied?: (requestId: string | null) => void
}) {
  let status: number | undefined
  const result = await readPage({ ...input, authorization: undefined, origin: window.location.origin,
    fetch: async request => {
      const response = await window.fetch(request)
      status = response.status
      if (status === 403 && !input.signal?.aborted) {
        session?.onDenied?.(safeCorrelation(response.headers.get('x-request-id'), session.marker))
      }
      return response
    },
  }, true, session)
  if (status === 403 && !input.signal?.aborted && !(result.kind === 'api-error' && result.error.error.code === 'API005')) {
    return { kind: 'denied' as const, requestId: result.requestId }
  }
  return result
}

export { cursor, exactMatch, hasExactKeys, instant, isRecord, localFailure, namespacePattern, runBudget, validJsonUnicode }

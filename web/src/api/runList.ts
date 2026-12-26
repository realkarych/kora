import { csrfToken, sessionRequest } from './currentSession'
import { allowedBrowserOrigin, apiFailure, cursor, exactMatch, hasExactKeys, instant, isRecord, localFailure,
  namespacePattern, prefixedId, readResponse, runBudget, validJsonUnicode, validRunEventsScope } from './runEvents'
import { RunEventsFailure } from './runEventsBody'
import { localMessages } from '../historyFailure'

export const runStatuses = ['pending', 'running', 'succeeded', 'failed', 'cancelled']
export type RunFilters = { graph: string; target: string; status: string; since: string; until: string }
export type RunQuery = { filters: RunFilters; cursor: string | null }
export type RunRow = {
  run_id: string; graph: string; graph_version_id: string; status: string; target_key: string | null
  initiator: { kind: 'user' | 'service'; owner: string } | null
  graph_account_id: string | null; graph_account_revision: number | null
  created_at: string; started_at: string | null; finished_at: string | null
}
export type RunPage = { kind: 'page'; items: RunRow[]; observed_at: string; next_cursor: string | null }
export type Problem = { kind: 'problem'; status: number; code: string; message: string; ids: string[] }

export function key(value: unknown): value is string {
  return prefixedId(value)
}

export function version(value: unknown): value is string {
  return prefixedId(value, 'gv_')
}

function target(value: unknown): value is string {
  return typeof value === 'string' && value.length <= 256
    && exactMatch(/^[A-Za-z0-9][A-Za-z0-9._-]*(?:[:/][A-Za-z0-9][A-Za-z0-9._-]*)*$/u, value)
}

function validInitiator(initiator: unknown) {
  return initiator === null || (isRecord(initiator) && hasExactKeys(initiator, ['kind', 'owner'])
    && (initiator.kind === 'user' || initiator.kind === 'service')
    && typeof initiator.owner === 'string' && exactMatch(/^[!-~]{1,256}$/u, initiator.owner))
}

function graphAccount(account: unknown, revision: unknown) {
  if (account === null) return revision === null
  return key(account) && typeof revision === 'number' && Number.isInteger(revision) && revision >= 1 && revision <= 2147483647
}

function validRow(ns: string, row: unknown): row is RunRow {
  if (!isRecord(row) || !hasExactKeys(row, ['run_id', 'graph', 'graph_version_id', 'status', 'target_key',
    'initiator', 'graph_account_id', 'graph_account_revision', 'created_at', 'started_at', 'finished_at'])) return false
  return typeof row.run_id === 'string' && validRunEventsScope(ns, row.run_id)
    && typeof row.graph === 'string' && exactMatch(namespacePattern, row.graph) && version(row.graph_version_id)
    && typeof row.status === 'string' && runStatuses.includes(row.status)
    && (row.target_key === null || target(row.target_key))
    && validInitiator(row.initiator) && graphAccount(row.graph_account_id, row.graph_account_revision)
    && instant(row.created_at) && (row.started_at === null || instant(row.started_at))
    && (row.finished_at === null || instant(row.finished_at))
}

function utc(value: string) {
  return value.length === 16 ? value + ':00.000000Z' : value + '.000000Z'
}

export function filterError({ graph, target: name, status, since, until }: RunFilters):
  { field: keyof RunFilters; message: string } | undefined {
  if (graph && !exactMatch(namespacePattern, graph)) return {
    field: 'graph', message: 'Start with a lowercase letter. Use lowercase letters, digits and underscores.',
  }
  if (name && !target(name)) return {
    field: 'target', message: 'Start each part with a letter or digit. Use letters, digits, dots, underscores or hyphens. Separate parts with a slash or colon.',
  }
  if (status && !runStatuses.includes(status)) return { field: 'status', message: 'Choose a run status.' }
  if (since && !instant(utc(since))) return { field: 'since', message: 'Enter a valid UTC date and time.' }
  if (until && !instant(utc(until))) return { field: 'until', message: 'Enter a valid UTC date and time.' }
  if (since && until && utc(since) >= utc(until)) {
    return { field: 'until', message: 'The end time must be later than the start time.' }
  }
}

const runListBytes = 1024 * 1024
const boundInboxBytes = 2 * 1024 * 1024

type RequestSpec = { path: string; body?: string }
export async function consoleRequest<T>(ns: string, marker: string, signal: AbortSignal,
  prepare: () => RequestSpec, decode: (data: unknown, text: string) => T): Promise<T | Problem> {
  const budget = runBudget(signal)
  const exchange: Parameters<typeof readResponse>[2] = { requestId: null, errorText: null }
  let status = 0
  try {
    budget.check()
    if (!allowedBrowserOrigin(window.location.origin) || !exactMatch(namespacePattern, ns)
      || csrfToken() !== marker || !exactMatch(/^[0-9a-f]{64}$/u, marker)) throw new RunEventsFailure('destination_policy')
    const { path, body } = prepare()
    const headers = new Headers({ Accept: 'application/json' })
    if (body !== undefined) {
      headers.set('Content-Type', 'application/json')
      headers.set('X-CSRF-Token', marker)
    }
    const response = await readResponse(async () => {
      const wire = await window.fetch('/console/api/v1/namespaces/' + ns + '/' + path, {
        ...sessionRequest(body === undefined ? 'GET' : 'POST'), body, headers, signal: budget.signal,
      })
      status = wire.status
      if (status === 401 || status === 403) {
        void wire.body?.cancel()
        return new Response(null, { status, headers: wire.headers })
      }
      return wire
    }, budget.check, exchange, marker, false, path.startsWith('runs') ? runListBytes : boundInboxBytes)
    const text = await response.text()
    const data: unknown = JSON.parse(text)
    budget.check()
    if (status !== 200) {
      const failure = apiFailure(status, data, exchange, marker)
      if (failure.kind === 'api-error') {
        const ids = [failure.requestId, failure.errorRequestId].filter((id): id is string => !!id)
        return { kind: 'problem', code: failure.error.error.code, status, ids: [...new Set(ids)],
          message: status >= 500 ? 'Service unavailable. Try again later.' : 'The request was refused.' }
      }
      throw new RunEventsFailure('status_envelope')
    }
    if (!validJsonUnicode(data)) throw new RunEventsFailure('schema')
    const result = decode(data, text)
    budget.check()
    return result
  } catch (error) {
    let cause = error
    try { budget.check() } catch (expired) { cause = expired }
    const failure = localFailure(cause, exchange.requestId)
    if (status === 401 || status === 403) return {
      kind: 'problem', status, code: 'HTTP ' + String(status), ids: exchange.requestId ? [exchange.requestId] : [],
      message: status === 401 ? 'Sign in again.' : 'Access denied.',
    }
    const code = failure.kind === 'client-error' ? failure.code : 'CLT004'
    return { kind: 'problem', code, status, ids: exchange.requestId ? [exchange.requestId] : [],
      message: status >= 500 ? 'Service unavailable. Try again later.' : localMessages[code] }
  } finally {
    budget.release()
  }
}

export function readRuns(ns: string, { filters, cursor: position }: RunQuery, marker: string, signal: AbortSignal) {
  return consoleRequest<RunPage>(ns, marker, signal, () => {
    if (filterError(filters) || (position !== null && !cursor(position))) throw new RunEventsFailure('destination_policy')
    const params = new URLSearchParams({ limit: '50' })
    for (const [field, value] of Object.entries(filters)) {
      if (value) params.set(field, field === 'since' || field === 'until' ? utc(value) : value)
    }
    if (position) params.set('cursor', position)
    return { path: 'runs?' + params.toString() }
  }, data => {
    if (!isRecord(data) || !hasExactKeys(data, ['items', 'observed_at', 'next_cursor'])
      || !instant(data.observed_at) || !Array.isArray(data.items) || data.items.length > 50
      || !(data.next_cursor === null || (cursor(data.next_cursor) && data.next_cursor !== position && data.items.length))
      || !data.items.every((row: unknown): row is RunRow => validRow(ns, row))) throw new RunEventsFailure('schema')
    const { graph, status, target, since, until } = filters
    const ids = new Set<string>()
    let previous = ''
    for (const row of data.items) {
      const order = row.created_at + row.run_id
      if ((previous && order >= previous) || ids.has(row.run_id) || (graph && graph !== row.graph)
        || (status && status !== row.status) || (target && target !== row.target_key)
        || (since && row.created_at < utc(since)) || (until && row.created_at >= utc(until))) {
        throw new RunEventsFailure('schema')
      }
      previous = order
      ids.add(row.run_id)
    }
    return { kind: 'page', items: data.items, observed_at: data.observed_at, next_cursor: data.next_cursor }
  })
}

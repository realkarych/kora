import { csrfToken, sessionRequest } from './currentSession'
import type { LaunchableGraph, LaunchableGraphDetails, LaunchableGraphs } from './generated/run-events'
import {
  apiFailure, allowedBrowserOrigin, cursor, exactMatch, hasExactKeys, isRecord, localFailure,
  namespacePattern, prefixedId, readResponse, runBudget, validJsonUnicode, validRunEventsScope, type ReadFailure,
} from './runEvents'
import { RunEventsFailure } from './runEventsBody'

export type Browse = { kind: 'default'; graph: string } | { kind: 'list'; position: string | null } | { kind: 'details'; selected: LaunchableGraph; pinned?: boolean }
export type Submission = { kind: 'start'; selected: LaunchableGraph; key: string; body: string }
type StartAccess = 'request' | 'denied' | 'unavailable'
export type GraphView =
  | { kind: 'page'; page: LaunchableGraphs }
  | { kind: 'release'; evaluations?: boolean; experiments?: boolean; details: LaunchableGraphDetails; schema: string; full: boolean; access: StartAccess; currentDefault?: LaunchableGraph }
  | { kind: 'changed'; currentDefault: LaunchableGraph }
  | { kind: 'accepted'; run: string }
  | { kind: 'skipped' }
  | { kind: 'access-error'; status: 401 | 403; requestId: string | null }
  | (ReadFailure & { validation?: { field?: string; message: string } })

const releaseKeys = ['graph', 'graph_version_id', 'number'] satisfies (keyof LaunchableGraph)[]

function release(value: unknown): value is LaunchableGraph {
  return isRecord(value) && typeof value.graph === 'string' && exactMatch(namespacePattern, value.graph)
    && prefixedId(value.graph_version_id, 'gv_')
    && typeof value.number === 'number' && Number.isSafeInteger(value.number) && value.number > 0
}

function page(value: unknown, position: string | null): value is LaunchableGraphs {
  if (!isRecord(value) || !hasExactKeys(value, ['items', 'next_cursor'])) return false
  const { items, next_cursor } = value
  if (!Array.isArray(items) || items.length > 100
    || (next_cursor !== null && (!cursor(next_cursor) || next_cursor === position))) return false
  let previous = ''
  const versionIds = new Set<string>()
  for (const item of items as unknown[]) {
    if (!release(item) || !hasExactKeys(item, releaseKeys) || item.graph <= previous
      || versionIds.has(item.graph_version_id)) return false
    versionIds.add(item.graph_version_id)
    previous = item.graph
  }
  return true
}

export function exactInteger(_: string, value: unknown, context?: { source?: string }): unknown {
  if (typeof value === 'number' && !Number.isSafeInteger(value) && context?.source && /^-?[0-9]+$/u.test(context.source)) {
    return BigInt(context.source)
  }
  return value
}

function parseResponse(namespace: string, action: Browse | Submission, status: number,
  value: unknown, original: string | null, access: string | null): GraphView {
  if (action.kind === 'list') {
    if (!page(value, action.position)) throw new RunEventsFailure('schema')
    return { kind: 'page', page: value }
  }
  if (action.kind === 'details' || action.kind === 'default') {
    const selected = action.kind === 'details' ? action.selected : null
    if (!release(value) || !hasExactKeys(value, [...releaseKeys, 'params_schema'])
      || value.graph !== (action.kind === 'default' ? action.graph : action.selected.graph)
      || !('params_schema' in value) || !isRecord(value.params_schema)
      || !validJsonUnicode(value.params_schema)) throw new RunEventsFailure('schema')
    if (selected && (value.graph_version_id !== selected.graph_version_id || value.number !== selected.number)) {
      if (action.kind === 'details' && action.pinned) throw new RunEventsFailure('schema')
      const { graph, number, graph_version_id } = value
      return { kind: 'changed', currentDefault: { graph, number, graph_version_id } }
    }
    const details = { ...value, params_schema: value.params_schema }
    const schema = original ?? JSON.stringify(details.params_schema, null, 2)
    return { kind: 'release', details, schema, full: original !== null, access: access === 'request'
      || access === 'denied' ? access : 'unavailable' }
  }
  const { selected } = action
  if (isRecord(value)) {
    if (value.outcome === 'accepted' && value.status === 'pending' && value.graph_version_id === selected.graph_version_id
      && typeof value.run_id === 'string' && validRunEventsScope(namespace, value.run_id)) {
      return { kind: 'accepted', run: value.run_id }
    }
    if (value.outcome === 'skipped' && value.reason === 'overlap' && value.run_id === null && status === 200) {
      return { kind: 'skipped' }
    }
  }
  throw new RunEventsFailure('schema')
}

export async function graphRequest(namespace: string, action: Browse | Submission,
  marker: string, signal: AbortSignal): Promise<GraphView> {
  const origin = window.location.origin
  const budget = runBudget(signal, action.kind === 'start' ? 15000 : 5000)
  const exchange: Parameters<typeof readResponse>[2] = { requestId: null, errorText: null }
  let status: number | undefined
  try {
    if (!allowedBrowserOrigin(origin) || !exactMatch(namespacePattern, namespace)
      || marker !== csrfToken() || (action.kind === 'default' ? !exactMatch(namespacePattern, action.graph)
        : action.kind !== 'list' && !release(action.selected))) {
      throw new RunEventsFailure('destination_policy')
    }
    const root = `/console/api/v1/namespaces/${namespace}`
    const path = action.kind === 'start' ? `graphs/${action.selected.graph}/runs`
      : action.kind === 'default' ? `launchable-graphs/${action.graph}`
        : action.kind === 'details' ? `launchable-graphs/${action.selected.graph}` : 'launchable-graphs'
    const url = new URL(`${root}/${path}`, origin)
    const headers = new Headers({ Accept: 'application/json' })
    if (action.kind === 'details' && action.pinned) {
      url.searchParams.set('graph_version', action.selected.graph_version_id)
    } else if (action.kind === 'list') {
      url.searchParams.set('limit', '100')
      if (action.position !== null) {
        if (!cursor(action.position)) throw new RunEventsFailure('destination_policy')
        url.searchParams.set('cursor', action.position)
      }
    } else if (action.kind === 'start') {
      headers.set('Content-Type', 'application/json')
      headers.set('X-CSRF-Token', marker)
      headers.set('Idempotency-Key', action.key)
    }
    budget.check()
    let evaluations = false
    let experiments = false
    let access: string | null = null
    const response = await readResponse(async () => {
      const wire = await window.fetch(url, {
        ...sessionRequest(action.kind === 'start' ? 'POST' : 'GET'), headers, signal: budget.signal,
        body: action.kind === 'start' ? action.body : undefined,
      })
      status = wire.status
      evaluations = wire.headers.get('X-Kora-Evaluations') === 'recorded'
      experiments = wire.headers.get('X-Kora-Experiments') === 'recorded'
      access = wire.headers.get('X-Kora-Start')
      return wire
    }, budget.check, exchange, marker, action.kind === 'start')
    const text = await response.text()
    let full = text.length > 65536
    const releaseBody = response.ok && (action.kind === 'details' || action.kind === 'default')
    const value: unknown = JSON.parse(text, (key, item: unknown, context?: { source?: string }): unknown => {
      if (typeof item === 'number' && !Number.isSafeInteger(item)) full = true
      return releaseBody ? exactInteger(key, item, context) : item
    })
    const result = response.ok ? parseResponse(namespace, action, response.status, value, full ? text : null, access)
      : apiFailure(response.status, value, exchange, marker)
    budget.check()
    if (action.kind === 'start' && result.kind === 'api-error' && result.status === 422 && result.error.error.code === 'API003') {
      const { field_path: path, rule, expected } = result.error.error.details
      const safe = (text: unknown, limit: number): text is string => typeof text === 'string'
        && text.length <= limit && exactMatch(/^[ -~]+$/u, text) && !text.includes(marker)
      if (safe(path, 256) && safe(rule, 64)) {
        const field = /^params\.([A-Za-z_][A-Za-z0-9_]{0,63})$/u.exec(path)?.[1]
        const hint = safe(expected, 128) && expected !== rule ? ' (' + expected + ')' : ''
        return { ...result, validation: { field, message: path + ' — ' + rule + hint } }
      }
    }
    return result.kind === 'release' ? { ...result, evaluations, experiments } : result
  } catch (error) {
    if (!signal.aborted && (status === 401 || status === 403)) return { kind: 'access-error', status, requestId: exchange.requestId }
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

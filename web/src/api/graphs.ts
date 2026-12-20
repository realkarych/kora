import { csrfToken } from './currentSession'
import type { LaunchableGraph, LaunchableGraphDetails, LaunchableGraphs } from './generated/run-events'
import {
  apiFailure, browserOriginPattern, cursor, exactMatch, hasExactKeys, isRecord, localFailure,
  namespacePattern, readResponse, runBudget, validJsonUnicode, validRunEventsScope, type ReadFailure,
} from './runEvents'
import { RunEventsFailure } from './runEventsBody'

export type Browse = { kind: 'list'; position: string | null } | { kind: 'details'; selected: LaunchableGraph }
export type Submission = { kind: 'start'; selected: LaunchableGraph; key: string; body: string }
type StartAccess = 'request' | 'denied' | 'unavailable'
export type GraphView =
  | { kind: 'page'; page: LaunchableGraphs }
  | { kind: 'release'; details: LaunchableGraphDetails; schema: string; full: boolean; access: StartAccess }
  | { kind: 'changed' }
  | { kind: 'accepted'; run: string }
  | { kind: 'skipped' }
  | ReadFailure

const releaseKeys = ['graph', 'graph_version_id', 'number'] satisfies (keyof LaunchableGraph)[]
const versionPattern = /^gv_[0-7][0-9A-HJKMNP-TV-Z]{25}$/u

function release(value: unknown): value is LaunchableGraph {
  return isRecord(value) && typeof value.graph === 'string' && exactMatch(namespacePattern, value.graph)
    && typeof value.graph_version_id === 'string' && exactMatch(versionPattern, value.graph_version_id)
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

function parseResponse(namespace: string, action: Browse | Submission, status: number,
  value: unknown, original: string | null, access: string | null): GraphView {
  if (action.kind === 'list') {
    if (!page(value, action.position)) throw new RunEventsFailure('schema')
    return { kind: 'page', page: value }
  }
  const { selected } = action
  if (action.kind === 'details') {
    if (!release(value) || !hasExactKeys(value, [...releaseKeys, 'params_schema'])
      || value.graph !== selected.graph || !('params_schema' in value) || !isRecord(value.params_schema)
      || !validJsonUnicode(value.params_schema)) throw new RunEventsFailure('schema')
    if (value.graph_version_id !== selected.graph_version_id || value.number !== selected.number) {
      return { kind: 'changed' }
    }
    const details = { ...selected, params_schema: value.params_schema }
    const schema = original ?? JSON.stringify(details.params_schema, null, 2)
    return { kind: 'release', details, schema, full: original !== null, access: access === 'request'
      || access === 'denied' ? access : 'unavailable' }
  }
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
  const exchange = { requestId: null, errorText: null }
  try {
    if (!exactMatch(browserOriginPattern, origin) || !exactMatch(namespacePattern, namespace)
      || marker !== csrfToken() || (action.kind !== 'list' && !release(action.selected))) {
      throw new RunEventsFailure('destination_policy')
    }
    const root = `/console/api/v1/namespaces/${namespace}`
    const path = action.kind === 'start' ? `graphs/${action.selected.graph}/runs`
      : action.kind === 'details' ? `launchable-graphs/${action.selected.graph}` : 'launchable-graphs'
    const url = new URL(`${root}/${path}`, origin)
    const headers = new Headers({ Accept: 'application/json' })
    if (action.kind === 'list') {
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
    let access: string | null = null
    const response = await readResponse(async () => {
      const wire = await window.fetch(url, {
        headers, credentials: 'same-origin', mode: 'same-origin', redirect: 'error', cache: 'no-store',
        signal: budget.signal, method: action.kind === 'start' ? 'POST' : 'GET',
        body: action.kind === 'start' ? action.body : undefined,
      })
      access = wire.headers.get('X-Kora-Start')
      return wire
    }, budget.check, exchange, undefined, action.kind === 'start')
    const text = await response.text()
    let full = text.length > 65536
    const value: unknown = JSON.parse(text, (_, item: unknown): unknown => {
      if (typeof item === 'number' && !Number.isSafeInteger(item)) full = true
      return item
    })
    const result = response.ok ? parseResponse(namespace, action, response.status, value, full ? text : null, access)
      : apiFailure(response.status, value, exchange)
    budget.check()
    return result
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

import { csrfToken, sessionRequest } from './currentSession'
import {
  allowedBrowserOrigin, apiFailure, cursor, exactMatch, hasExactKeys, instant, isRecord, localFailure,
  nodePath, prefixedId, readResponse, runBudget, validJsonUnicode, validRunEventsScope, type ReadFailure,
} from './runEvents'
import { RunEventsFailure } from './runEventsBody'

export type RunScope = {
  namespace: string
  run: string
  marker: string
  expire: () => void
  onNotFound?: () => void
  onAccessLost?: (status: 401 | 403) => void
}
export type InspectionFailure = {
  kind: 'failed'
  status?: number
  reason?: 'trace_expired' | 'trace_unavailable'
  code: string
  requestId: string | null
  errorRequestId: string | null
}
export type Inspection<T> = InspectionFailure | { kind: 'ready'; value: T }
export type Task<T> = (signal: AbortSignal) => Promise<Inspection<T>>

function failure(error: ReadFailure, status?: number): InspectionFailure {
  const code = error.kind === 'api-error' ? error.error.error.code
    : error.kind === 'client-error' ? error.code : 'CLT004'
  const reason = error.kind === 'api-error' && code === 'API001' && error.error.error.details.reason
  return { kind: 'failed', status, code, requestId: error.requestId,
    reason: reason === 'trace_expired' || reason === 'trace_unavailable' ? reason : undefined,
    errorRequestId: error.kind === 'api-error' ? error.errorRequestId : null }
}

class JsonNumber {
  readonly source: string

  constructor(source: string) {
    this.source = source
  }
}

function preserveNumbers(_: string, value: unknown, context?: { source?: string }): unknown {
  if (typeof value !== 'number') return value
  if (Number.isSafeInteger(value) && (!context?.source || String(value) === context.source)) return value
  if (!context?.source) throw new RunEventsFailure('schema')
  return new JsonNumber(context.source)
}

export function requestInspection<T>(
  scope: RunScope, path: string, decode: (value: unknown) => T | null, revision?: string,
): Task<T> {
  return async signal => {
    const { namespace, run, marker } = scope
    const budget = runBudget(signal, 5000)
    const exchange: Parameters<typeof readResponse>[2] = { requestId: null, errorText: null }
    let status: number | undefined
    try {
      budget.check()
      if (!allowedBrowserOrigin(window.location.origin) || !validRunEventsScope(namespace, run)
        || marker !== csrfToken() || (revision !== undefined && (!digest(revision) || !digest(marker)
          || path !== 'runs/' + run + '/cancel'))) throw new RunEventsFailure('destination_policy')
      const headers = new Headers({ Accept: 'application/json' })
      if (revision !== undefined) {
        headers.set('Content-Type', 'application/json')
        headers.set('X-CSRF-Token', marker)
      }
      const response = await readResponse(() => window.fetch('/console/api/v1/namespaces/' + namespace + '/' + path, {
        ...sessionRequest(revision === undefined ? 'GET' : 'POST'), headers, signal: budget.signal,
        body: revision === undefined ? undefined : JSON.stringify({ revision }),
      }).then(wire => {
        status = wire.status
        if ((status === 401 || status === 403) && !signal.aborted) scope.onAccessLost?.(status)
        if (status === 404 && !signal.aborted) scope.onNotFound?.()
        return wire
      }), budget.check, exchange, marker)
      const data: unknown = JSON.parse(await response.text(), preserveNumbers)
      budget.check()
      if (status !== 200) return failure(apiFailure(response.status, data, exchange, marker), status)
      const value = validJsonUnicode(data) ? decode(data) : null
      if (value === null) throw new RunEventsFailure('schema')
      budget.check()
      return { kind: 'ready', value }
    } catch (error) {
      let cause = error
      try { budget.check() } catch (expired) { cause = expired }
      return failure(localFailure(cause, exchange.requestId), status)
    } finally {
      budget.release()
    }
  }
}

export { prefixedId as identity }

export function digest(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(/^[0-9a-f]{64}$/u, value)
}

export function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function name(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && !value.includes('\0') && Array.from(value).length <= 255
}

export type Position = { limit: number; cursors: string[] }
export type Page<T> = { items: T[]; next_cursor: string | null; observed_at: string }

export function query({ limit, cursors }: Position) {
  const after = cursors.at(-1)
  return 'limit=' + String(limit) + (after ? '&cursor=' + encodeURIComponent(after) : '')
}

export function pageFields(row: Record<string, unknown>, position: Position): row is Record<string, unknown> & Page<unknown> {
  return Number.isInteger(position.limit) && position.limit >= 1 && position.limit <= 100
    && instant(row.observed_at) && Array.isArray(row.items) && row.items.length <= position.limit
    && (row.next_cursor === null || (cursor(row.next_cursor) && !position.cursors.includes(row.next_cursor)))
}

export type Producer = { id: string; run_id: string; node_instance_id: string; attempt_id: string | null }
export type Artifact = Producer & {
  node_path?: string | null
  output_name: string
  type_name: string
  contract_digest: string
  digest: string
  payload_digest: string
  size: number
  status: 'published'
  payload_state: string
  worker_id: string | null
  image_digest: string | null
  created_at: string
  updated_at: string
}
export type Detail = Artifact & {
  validation_result: string
  digest_selection: string
  preview: string
  preview_source: 'inline' | 'derived_payload' | null
  preview_truncated: boolean
  preview_redacted: boolean
}
export type Direction = 'upstream' | 'downstream'
export type Edge = { artifact: Artifact; relation: string; input_name: string; created_at: string }
const summaryKeys = ['id', 'run_id', 'node_instance_id', 'attempt_id', 'output_name', 'type_name', 'contract_digest',
  'digest', 'payload_digest', 'size', 'status', 'payload_state', 'worker_id', 'image_digest', 'created_at', 'updated_at']
const detailKeys = [...summaryKeys, 'validation_result', 'digest_selection', 'preview', 'preview_source',
  'preview_redacted', 'preview_truncated']
const pageKeys = ['items', 'observed_at', 'next_cursor']

function producer(row: Record<string, unknown>) {
  return (row.node_path == null || nodePath(row.node_path))
    && prefixedId(row.id, 'art_') && prefixedId(row.run_id, 'run_')
    && prefixedId(row.node_instance_id, 'node_') && (row.attempt_id === null || prefixedId(row.attempt_id, 'att_'))
}

function artifact(row: unknown, keys = summaryKeys): row is Artifact & Record<string, unknown> {
  if (!isRecord(row) || !hasExactKeys(row, Object.hasOwn(row, 'node_path') ? [...keys, 'node_path'] : keys)) return false
  return producer(row)
    && name(row.output_name) && name(row.type_name) && name(row.payload_state) && count(row.size)
    && digest(row.contract_digest) && digest(row.digest) && digest(row.payload_digest) && row.status === 'published'
    && (row.worker_id === null || name(row.worker_id)) && (row.image_digest === null || name(row.image_digest))
    && instant(row.created_at) && instant(row.updated_at)
}

export function readArtifacts(scope: RunScope, position: Position, after = ''): Task<Page<Artifact>> {
  return requestInspection(scope, 'runs/' + scope.run + '/artifacts?' + query(position), row => {
    if (!isRecord(row) || !hasExactKeys(row, pageKeys) || !pageFields(row, position)) return null
    let previous = after
    const items: Artifact[] = []
    for (const item of row.items) {
      if (!artifact(item) || item.run_id !== scope.run || item.id <= previous) return null
      previous = item.id
      items.push(item)
    }
    return { ...row, items }
  })
}

export function jsonText(value: unknown, depth = 1, pretty = false): string {
  if (value instanceof JsonNumber) return value.source
  if (!isRecord(value) && !Array.isArray(value)) return JSON.stringify(value)
  if (depth >= 32) throw new RunEventsFailure('schema')
  const array = Array.isArray(value)
  const nested = (item: unknown) => jsonText(item, depth + 1, pretty)
  const rows = array ? value.map(nested)
    : Object.entries(value).map(([key, item]) => JSON.stringify(key) + (pretty ? ': ' : ':') + nested(item))
  const line = pretty && rows.length ? '\n' + '  '.repeat(depth) : ''
  const indent = line && line + '  '
  return (array ? '[' : '{') + indent + rows.join(',' + indent) + line + (array ? ']' : '}')
}

export function objectText(value: unknown, pretty = false) {
  if (!isRecord(value) || value instanceof JsonNumber) return null
  return jsonText(value, 0, pretty)
}

function boundedJson(value: unknown) {
  const text = jsonText(value)
  if (new TextEncoder().encode(text).length > 16384) throw new RunEventsFailure('schema')
  return text
}

export function readArtifact(scope: RunScope, expected: Producer): Task<Detail> {
  return requestInspection(scope, 'artifacts/' + encodeURIComponent(expected.id), row => {
    if (!artifact(row, detailKeys) || row.id !== expected.id || row.run_id !== expected.run_id
      || row.node_instance_id !== expected.node_instance_id || row.attempt_id !== expected.attempt_id) return null
    const { preview_source, preview_truncated, preview_redacted, preview } = row
    if (typeof preview_redacted !== 'boolean' || typeof preview_truncated !== 'boolean'
      || (preview_source !== null && preview_source !== 'inline' && preview_source !== 'derived_payload')
      || (preview_redacted && preview_source !== null) || (preview_truncated && preview_source === null)
      || ((preview_source === null || preview_truncated) && preview !== null)) return null
    return { ...row, preview_source, preview_redacted, preview_truncated, preview: boundedJson(preview),
      validation_result: boundedJson(row.validation_result), digest_selection: boundedJson(row.digest_selection) }
  })
}

function follows(edge: Edge, previous: Edge) {
  if (edge.input_name === previous.input_name) return edge.artifact.id > previous.artifact.id
  const left = Array.from(edge.input_name)
  const right = Array.from(previous.input_name)
  const index = left.findIndex((letter, i) => letter !== right[i])
  return index >= 0 && (left[index]?.codePointAt(0) ?? -1) > (right[index]?.codePointAt(0) ?? -1)
}

export function readLineage(scope: RunScope, id: string, direction: Direction, position: Position, after?: Edge): Task<Page<Edge>> {
  const path = 'artifacts/' + encodeURIComponent(id) + '/lineage?direction=' + direction + '&' + query(position)
  return requestInspection(scope, path, row => {
    if (!isRecord(row) || !hasExactKeys(row, [...pageKeys, 'artifact_id', 'direction']) || row.artifact_id !== id
      || row.direction !== direction || !pageFields(row, position)) return null
    const items: Edge[] = []
    let previous = after
    for (const item of row.items) {
      if (!isRecord(item) || !hasExactKeys(item, ['artifact_version_id', 'consumed_artifact_version_id',
        'artifact', 'input_name', 'relation', 'created_at']) || !artifact(item.artifact)
        || !name(item.input_name) || !name(item.relation) || !instant(item.created_at)
        || item.artifact_version_id !== (direction === 'upstream' ? id : item.artifact.id)
        || item.consumed_artifact_version_id !== (direction === 'upstream' ? item.artifact.id : id)) return null
      const edge = { artifact: item.artifact, input_name: item.input_name, relation: item.relation, created_at: item.created_at }
      if (previous && !follows(edge, previous)) return null
      previous = edge
      items.push(edge)
    }
    return { ...row, items }
  })
}

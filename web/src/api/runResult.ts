import {
  apiFailure, allowedBrowserOrigin, exactMatch, hasExactKeys, instant, isRecord, localFailure,
  readResponse, runBudget, validJsonUnicode, validRunEventsScope, type BrowserSession, type Exchange, type ReadFailure,
} from './runEvents'
import { RunEventsFailure } from './runEventsBody'

export const tokenLabels = {
  input_tokens: 'Fresh input',
  cached_input_tokens: 'Cached input',
  cache_creation_tokens: 'Cache writes',
  output_tokens: 'Output',
  reasoning_tokens: 'Of which reasoning',
}
type TokenField = keyof typeof tokenLabels
type Coverage = 'complete' | 'partial' | 'unavailable'
type Usage = Record<TokenField, number> & {
  model: string
  billing_class: string
  completeness: Coverage
  known_token_fields: TokenField[]
}

export type RunResult = {
  node_path: string
  graph_version_id: string
  attempt_id: string
  status: 'succeeded'
  run_id: string
  output: Record<string, unknown>
  usage: Usage[]
  usage_coverage: { completeness: Coverage; observation_gap: boolean; attribution_gap: boolean }
}

const fields = ['run_id', 'graph_version_id', 'node_path', 'attempt_id', 'status', 'output',
  'usage', 'usage_coverage'] satisfies (keyof RunResult)[]
const counts = Object.keys(tokenLabels)
const observationFields = ['observation_id', 'observation_sequence', 'observed_at', 'completeness']
const coverageFields = [...observationFields, 'version', 'observation_gap', 'attribution_gap']
const usageFields = [...observationFields, ...counts, 'model', 'billing_class', 'known_token_fields',
  'cache_creation_by_ttl', 'reported_usd', 'basis', 'delta_of_session_totals', 'source']

function identifier(value: unknown) {
  return typeof value === 'string' && value.length > 0 && Array.from(value).length <= 256
    && !/[\p{C}\p{Zl}\p{Zp}]/u.test(value)
}

function observation(value: Record<string, unknown>) {
  const { observation_id, observation_sequence, observed_at, completeness } = value
  return (completeness === 'complete' || completeness === 'partial' || completeness === 'unavailable')
    && identifier(observation_id) && typeof observation_sequence === 'number'
    && Number.isSafeInteger(observation_sequence) && observation_sequence >= 0
    && (observed_at === null || (typeof observed_at === 'string' && instant(
      observed_at.length === 20 ? observed_at.replace(/Z$/u, '.000000Z') : observed_at)))
}

function coverage(value: unknown) {
  if (!isRecord(value) || !hasExactKeys(value, coverageFields) || value.version !== 1) return false
  const { attribution_gap, observation_gap, completeness, observation_id } = value
  if (typeof attribution_gap !== 'boolean' || typeof observation_gap !== 'boolean') return false
  if (observation_id === null) return completeness === 'unavailable' && !attribution_gap && !observation_gap
    && value.observation_sequence === null && value.observed_at === null
  return observation(value) && (completeness !== 'complete' || (!attribution_gap && !observation_gap))
}

function tokens(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 && value <= 2147483647
}

function tokenCounts(row: Record<string, unknown>) {
  return counts.every(key => tokens(row[key]))
    && tokens(row.reasoning_tokens) && tokens(row.output_tokens) && row.reasoning_tokens <= row.output_tokens
}

function knownFields(known: unknown): known is TokenField[] {
  return Array.isArray(known) && known.length <= counts.length && new Set(known).size === known.length
    && known.every((key: unknown) => typeof key === 'string' && counts.includes(key))
}

function billing(row: Record<string, unknown>) {
  const { basis, billing_class, reported_usd } = row
  return typeof basis === 'string' && ['price_table', 'gateway', 'harness_list', 'harness_managed'].includes(basis)
    && typeof billing_class === 'string' && ['subscription', 'api_key', 'managed', 'gateway'].includes(billing_class)
    && typeof row.delta_of_session_totals === 'boolean'
    && (reported_usd === null || (typeof reported_usd === 'string'
      && exactMatch(/^(?:0|[1-9]\d{0,13})(?:\.\d{0,9}[1-9])?$/u, reported_usd)))
}

function cacheCreation(ttl: unknown, known: TokenField[], total: unknown) {
  return ttl === null || (isRecord(ttl) && hasExactKeys(ttl, ['5m', '1h']) && known.includes('cache_creation_tokens')
    && tokens(ttl['5m']) && tokens(ttl['1h']) && ttl['5m'] + ttl['1h'] === total)
}

function usage(row: unknown) {
  if (!isRecord(row) || !hasExactKeys(row, usageFields) || row.observed_at === null || !observation(row)) return false
  const { model, source, known_token_fields: known } = row
  return identifier(model) && isRecord(source) && Object.keys(source).length === 0
    && tokenCounts(row) && knownFields(known) && billing(row)
    && cacheCreation(row.cache_creation_by_ttl, known, row.cache_creation_tokens)
}

export function validResult(value: unknown, run: string, graphVersion: string): value is RunResult {
  if (!isRecord(value) || !hasExactKeys(value, fields)) return false
  const { graph_version_id, attempt_id, node_path } = value
  return value.run_id === run && value.status === 'succeeded'
    && graph_version_id === graphVersion && exactMatch(/^gv_[0-9A-HJKMNP-TV-Z]{26}$/u, graphVersion)
    && typeof attempt_id === 'string' && exactMatch(/^att_[0-7][0-9A-HJKMNP-TV-Z]{25}$/u, attempt_id)
    && typeof node_path === 'string' && exactMatch(/^[!-~]{1,1024}$/u, node_path)
    && isRecord(value.output) && withinOutputDepth(value.output)
    && Array.isArray(value.usage) && value.usage.length <= 64
    && value.usage.every(usage) && coverage(value.usage_coverage) && validJsonUnicode(value)
}

function withinOutputDepth(value: unknown, depth = 1): boolean {
  if (value === null || typeof value !== 'object') return true
  if (depth > 16) return false
  const children: unknown[] = Array.isArray(value) ? value : Object.values(value)
  return children.every(child => withinOutputDepth(child, depth + 1))
}

export type ResultRead = ReadFailure | { kind: 'ready'; result: RunResult; json: string; full: boolean }

export async function readRunResult(
  namespace: string, run: string, graphVersion: string, signal: AbortSignal, onForbidden: () => void,
  session: BrowserSession,
): Promise<ResultRead> {
  const origin = window.location.origin
  if (!allowedBrowserOrigin(origin) || !validRunEventsScope(namespace, run)) {
    return localFailure(new RunEventsFailure('destination_policy'), null)
  }
  const budget = runBudget(signal, 5000)
  const exchange: Exchange = { requestId: null, errorText: null, session: { ...session, signal } }
  try {
    budget.check()
    const response = await readResponse(async () => {
      const wire = await window.fetch(`/console/api/v1/namespaces/${namespace}/runs/${run}/result`, {
        headers: { Accept: 'application/json' }, credentials: 'same-origin', mode: 'same-origin',
        redirect: 'error', cache: 'no-store', signal: budget.signal,
      })
      if (wire.status === 403 && !signal.aborted) onForbidden()
      return wire
    }, budget.check, exchange)
    const text = await response.text()
    budget.check()
    let full = text.length > 65536
    const value: unknown = JSON.parse(text, (_, item: unknown): unknown => {
      if (typeof item === 'number' && !Number.isSafeInteger(item)) full = true
      return item
    })
    if (response.status !== 200) {
      const failure = apiFailure(response.status, value, exchange)
      budget.check()
      return failure
    }
    if (!validResult(value, run, graphVersion)) throw new RunEventsFailure('schema')
    const json = full ? text : JSON.stringify(value.output, null, 2)
    budget.check()
    return { kind: 'ready', result: value, json, full }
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

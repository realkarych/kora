import {
  apiFailure, allowedBrowserOrigin, exactMatch, hasExactKeys, instant, isRecord, localFailure,
  readResponse, runBudget, validJsonUnicode, validRunEventsScope, type ReadFailure,
} from './runEvents'
import { RunEventsFailure } from './runEventsBody'
import { tokenLabels } from './runResult'

type Token = keyof typeof tokenLabels
export type Counts = Record<Token, number> & { unknown_token_fields: Token[] }
export type Price = {
  completeness: 'complete' | 'partial' | 'unavailable'
  pricing_status: 'estimated' | 'partially_priced' | 'not_billable' | 'unpriced'
  usd_estimate: string | null
  known_usd_estimate: string | null
}
type Model = Counts & Price & { model: string; billing_classes: string[]; bases: string[] }
export type Cost = Price & {
  version: 1
  as_of: string
  observed_at: string | null
  missing_report_attempts: number
  attribution_gap_attempts: number
  observation_gap_attempts: number
  models: Model[]
}
type Attempt = {
  attempt_id: string
  node_instance_id: string
  node_path: string
  number: number
  status: string
  cancel_cause: string | null
  unsettled: boolean
  cost: Cost
}
export type CostTree = {
  run_id: string
  cost: Cost
  token_totals: Counts
  nodes: { node_path: string; cost: Cost; attempts: Attempt[] }[]
}

const tokens = Object.keys(tokenLabels)
const countKeys = [...tokens, 'unknown_token_fields']
const prices = ['completeness', 'pricing_status', 'usd_estimate', 'known_usd_estimate']
const gaps = ['missing_report_attempts', 'attribution_gap_attempts', 'observation_gap_attempts']
const attemptKeys = ['attempt_id', 'node_instance_id', 'node_path', 'number', 'status', 'cancel_cause', 'unsettled', 'cost']
const states = ['created', 'claimed', 'submitted', 'running', 'finishing', 'succeeded', 'failed', 'lost', 'cancelled']

function selection(value: unknown, allowed: string[], minimum = 1) {
  return Array.isArray(value) && value.length >= minimum && value.length <= allowed.length
    && value.every((key: unknown) => typeof key === 'string' && allowed.includes(key))
    && new Set(value).size === value.length
}

function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function counts(row: Record<string, unknown>) {
  return tokens.every(key => count(row[key])) && selection(row.unknown_token_fields, tokens, 0)
    && count(row.reasoning_tokens) && count(row.output_tokens) && row.reasoning_tokens <= row.output_tokens
}

function price(row: Record<string, unknown>) {
  const { usd_estimate: total, known_usd_estimate: known, pricing_status: status, completeness } = row
  if (completeness !== 'complete' && completeness !== 'partial' && completeness !== 'unavailable') return false
  if (known === null) return total === null && (status === 'unpriced' || status === 'not_billable')
  return typeof known === 'string' && exactMatch(/^(?:0|[1-9]\d{0,13})(?:\.\d{0,9}[1-9])?$/u, known)
    && ((status === 'estimated' && total === known) || (status === 'partially_priced' && total === null))
}

function model(row: unknown) {
  return isRecord(row) && hasExactKeys(row, [...countKeys, ...prices, 'model', 'billing_classes', 'bases'])
    && typeof row.model === 'string' && Array.from(row.model).length <= 256 && row.model.length > 0
    && !/[\p{C}\p{Zl}\p{Zp}]/u.test(row.model)
    && selection(row.billing_classes, ['api_key', 'gateway', 'managed', 'subscription'])
    && selection(row.bases, ['price_table', 'gateway', 'harness_list', 'harness_managed'])
    && price(row) && counts(row)
}

function time(value: unknown) {
  return typeof value === 'string' && instant(value.length === 20 ? value.replace(/Z$/u, '.000000Z') : value)
}

function cost(row: unknown, at: unknown) {
  return isRecord(row) && hasExactKeys(row, [...prices, ...gaps, 'version', 'as_of', 'observed_at', 'models'])
    && row.version === 1 && row.as_of === at && time(at) && (row.observed_at === null || time(row.observed_at))
    && gaps.every(key => count(row[key])) && price(row) && Array.isArray(row.models)
    && row.models.length <= 1024 && row.models.every(model)
}

function path(value: unknown) {
  return typeof value === 'string' && exactMatch(/^[!-~]{1,2048}$/u, value)
}

function validTree(value: unknown, run: string): value is CostTree {
  if (!isRecord(value) || !hasExactKeys(value, ['run_id', 'cost', 'token_totals', 'nodes'])
    || value.run_id !== run || !isRecord(value.cost) || !cost(value.cost, value.cost.as_of)
    || !isRecord(value.token_totals) || !hasExactKeys(value.token_totals, countKeys)
    || !counts(value.token_totals) || !validJsonUnicode(value)) return false
  const at = value.cost.as_of
  const seen = new Set<string>()
  return Array.isArray(value.nodes) && value.nodes.every((node: unknown) => isRecord(node)
    && hasExactKeys(node, ['node_path', 'cost', 'attempts']) && path(node.node_path) && cost(node.cost, at)
    && Array.isArray(node.attempts) && node.attempts.length > 0 && node.attempts.every((item: unknown) => {
      if (!isRecord(item) || !hasExactKeys(item, attemptKeys) || !path(item.node_path)
        || typeof item.attempt_id !== 'string' || !exactMatch(/^att_[0-7][0-9A-HJKMNP-TV-Z]{25}$/u, item.attempt_id)
        || seen.has(item.attempt_id) || seen.size >= 2048) return false
      seen.add(item.attempt_id)
      return typeof item.node_instance_id === 'string' && exactMatch(/^node_[0-7][0-9A-HJKMNP-TV-Z]{25}$/u, item.node_instance_id)
        && count(item.number) && item.number > 0 && typeof item.status === 'string' && states.includes(item.status)
        && typeof item.unsettled === 'boolean' && cost(item.cost, at)
        && (item.cancel_cause === null || (typeof item.cancel_cause === 'string'
          && ['cancel', 'clear', 'supersede', 'timeout', 'stop'].includes(item.cancel_cause)))
    }))
}

export type CostRead = (ReadFailure & { status?: number }) | { kind: 'ready'; tree: CostTree }

export async function readRunCost(namespace: string, run: string, marker: string, signal: AbortSignal,
  onAccessLost: (status: 401 | 403) => void): Promise<CostRead> {
  if (!allowedBrowserOrigin(window.location.origin) || !validRunEventsScope(namespace, run)) {
    return localFailure(new RunEventsFailure('destination_policy'), null)
  }
  const budget = runBudget(signal, 5000)
  const exchange: Parameters<typeof readResponse>[2] = { requestId: null, errorText: null }
  let status: number | undefined
  try {
    budget.check()
    const response = await readResponse(() => window.fetch(`/console/api/v1/namespaces/${namespace}/runs/${run}/cost`, {
      headers: { Accept: 'application/json' }, credentials: 'same-origin', mode: 'same-origin',
      redirect: 'error', cache: 'no-store', signal: budget.signal,
    }).then(wire => {
      status = wire.status
      if ((status === 401 || status === 403) && !signal.aborted) onAccessLost(status)
      return wire
    }), budget.check, exchange, marker)
    const value: unknown = await response.json()
    budget.check()
    if (response.status !== 200) return apiFailure(response.status, value, exchange, marker)
    if (!validTree(value, run)) throw new RunEventsFailure('schema')
    budget.check()
    return { kind: 'ready', tree: value }
  } catch (error) {
    let cause = error
    try {
      budget.check()
    } catch (expired) {
      cause = expired
    }
    const failure = localFailure(cause, exchange.requestId)
    return failure.kind === 'client-error' && (status === 401 || status === 403) ? { ...failure, status } : failure
  } finally {
    budget.release()
  }
}

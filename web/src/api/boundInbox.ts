import { exactMatch, hasExactKeys, instant, isRecord, namespacePattern, validJsonUnicode, validRunEventsScope } from './runEvents'
import { RunEventsFailure } from './runEventsBody'
import { consoleRequest, key, version } from './runList'
import { tokenLabels } from './runResult'
import type { Cost } from './runCost'

export const statuses = ['pending', 'approved', 'rejected', 'expired', 'invalidated'] as const
export type Status = typeof statuses[number]
export type Filter = Status | 'all'
type Principal = { provider_instance: string; stable_id: string; kind: string; display_name: string }
export type Target = {
  repo: string; branch: string; commit: string; base_commit: string; diff_stat: string; changed_paths: string[]
  pushed_by: Principal; opened_by?: Principal; url?: string; commit_url?: string; compare_url?: string
}
export type BoundItem = {
  version: 2; id: string; run_id: string; graph_version_id: string; step: string; channel: string; status: Status
  deadline: string | null; context_artifact_version_id: string | null; bound_commit_sha: string
  bound_digests: Record<string, string>; observed_head_sha: string | null; target_ref: Target | null
  form: Record<string, unknown>; cost_digest: string | null; error: { error_class: string; reason: string } | null
}
export type Review = { kind: 'review'; item: BoundItem; revision: string; cost: Cost | null; raw: string | null }
export type Page = { kind: 'page'; items: BoundItem[]; next: string | null }
export type Decision = 'approve' | 'reject'
export type Selection = { kind: 'list'; status: Filter; cursor?: string }
  | { kind: 'read'; id: string; run: string; graphVersion: string; commit: string }
type Submit = { kind: 'submit'; review: Review; decision: Decision; comments: string }
type Receipt = { kind: 'receipt'; status: 'approved' | 'rejected' }

export function boundEnabled() {
  return document.head.querySelector('meta[name="kora-bound-inbox"]')?.getAttribute('content') === 'enabled'
}

function matches(value: unknown, pattern: RegExp): value is string {
  return typeof value === 'string' && exactMatch(pattern, value)
}

function digest(value: unknown) {
  return matches(value, /^[0-9a-f]{64}$/u)
}

export function commit(value: unknown) {
  return matches(value, /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/u)
}

function text(value: unknown): value is string {
  return typeof value === 'string' && !!value && !Array.from(value).some(c => c.charCodeAt(0) < 32 || c.charCodeAt(0) === 127)
}

function identity(value: unknown) {
  return text(value) && Array.from(value).length <= 255
}

function principal(value: unknown) {
  return isRecord(value) && hasExactKeys(value, ['provider_instance', 'stable_id', 'kind', 'display_name'])
    && identity(value.provider_instance) && identity(value.stable_id) && identity(value.display_name)
    && typeof value.kind === 'string' && ['app', 'bot_user', 'service_user', 'user', 'local_service'].includes(value.kind)
}

function bytes(value: unknown) {
  return new TextEncoder().encode(JSON.stringify(value)).length
}

function url(value: unknown) {
  if (!text(value) || !/^https?:\/\/[^/?#@]+(?:[/?#]|$)/u.test(value)
    || /[\s\\]|%(?![0-9a-f]{2})/iu.test(value)) return false
  const parsed = URL.parse(value)
  return parsed && !parsed.username && !parsed.password
}

const maxChangedPaths = 10_000
const maxPathBytes = 512 * 1024
const maxTargetBytes = 1024 * 1024

function changedPaths(paths: unknown) {
  return Array.isArray(paths) && paths.length <= maxChangedPaths && new Set(paths).size === paths.length
    && paths.every((path: unknown): path is string => text(path) && !path.includes('\\')
      && path.split('/').every(part => part && part !== '.' && part !== '..'))
    && new TextEncoder().encode(paths.join('')).length <= maxPathBytes
}

function target(value: unknown, sha: string) {
  const urls = ['url', 'commit_url', 'compare_url']
  if (!isRecord(value) || !hasExactKeys(value, ['repo', 'branch', 'commit', 'base_commit', 'diff_stat', 'changed_paths',
    'pushed_by', ...[...urls, 'opened_by'].filter(field => Object.hasOwn(value, field))])) return false
  return text(value.repo) && text(value.branch) && value.commit === sha && identity(value.base_commit)
    && typeof value.diff_stat === 'string' && !value.diff_stat.includes('\0') && principal(value.pushed_by)
    && ('url' in value ? principal(value.opened_by) : !('opened_by' in value))
    && urls.every(field => !(field in value) || url(value[field]))
    && changedPaths(value.changed_paths) && bytes(value) <= maxTargetBytes
}

const errorClasses = ['harness_error', 'command_failed', 'timeout', 'events_exhausted', 'budget_exhausted',
  'artifact_invalid', 'attempt_failed', 'approval_rejected', 'approval_expired', 'candidate_moved', 'wait_expired',
  'stalled', 'provider_limited', 'protected_path_modified', 'secret_leak', 'integrity_error', 'infrastructure',
  'cancelled', 'config_error']

const maxFormDepth = 16
const maxFormBytes = 16 * 1024
const maxGates = 32
const maxGateBytes = 4096

function formValue(value: unknown, depth = 0): boolean {
  if (Array.isArray(value)) return depth < maxFormDepth && value.every((v: unknown) => formValue(v, depth + 1))
  if (isRecord(value)) return depth < maxFormDepth && Object.entries(value).every(([k, v]) => !k.includes('\0') && formValue(v, depth + 1))
  return typeof value !== 'string' || !value.includes('\0')
}

function itemScope(ns: string, value: Record<string, unknown>) {
  return value.version === 2 && key(value.id) && typeof value.run_id === 'string' && validRunEventsScope(ns, value.run_id)
    && version(value.graph_version_id) && matches(value.step, namespacePattern) && matches(value.channel, /^[a-z][a-z0-9_.-]{0,63}$/u)
    && statuses.some(status => value.status === status) && (value.deadline === null || instant(value.deadline))
    && (value.context_artifact_version_id === null || key(value.context_artifact_version_id))
}

function gateDigests(gates: unknown) {
  return isRecord(gates) && Object.keys(gates).length <= maxGates && bytes(gates) <= maxGateBytes
    && Object.entries(gates).every(([gate, hash]) => matches(gate, /^[a-z][a-z0-9_.:-]{0,63}$/u) && digest(hash))
}

function commitBinding(value: Record<string, unknown>) {
  const sha = value.bound_commit_sha
  return commit(sha) && gateDigests(value.bound_digests)
    && (value.observed_head_sha === null || commit(value.observed_head_sha))
    && (value.target_ref === null || target(value.target_ref, sha))
}

function itemError(error: unknown) {
  return isRecord(error) && hasExactKeys(error, ['error_class', 'reason'])
    && typeof error.error_class === 'string' && errorClasses.includes(error.error_class) && matches(error.reason, namespacePattern)
}

function item(ns: string, value: unknown): value is BoundItem {
  if (!isRecord(value) || !hasExactKeys(value, ['version', 'id', 'run_id', 'graph_version_id', 'step', 'channel',
    'status', 'deadline', 'context_artifact_version_id', 'bound_commit_sha', 'bound_digests', 'observed_head_sha',
    'target_ref', 'form', 'cost_digest', 'error'] satisfies (keyof BoundItem)[])) return false
  return itemScope(ns, value) && commitBinding(value)
    && isRecord(value.form) && formValue(value.form) && bytes(value.form) <= maxFormBytes
    && (value.cost_digest === null || digest(value.cost_digest))
    && (value.error === null || itemError(value.error))
}

const priceKeys = ['completeness', 'pricing_status', 'usd_estimate', 'known_usd_estimate']
const gaps = ['missing_report_attempts', 'attribution_gap_attempts', 'observation_gap_attempts']
const tokens = Object.keys(tokenLabels)

function price(value: Record<string, unknown>) {
  const { usd_estimate: total, known_usd_estimate: known, pricing_status: status, completeness } = value
  if (completeness !== 'complete' && completeness !== 'partial' && completeness !== 'unavailable') return false
  return known === null ? total === null && (status === 'not_billable' || status === 'unpriced')
    : matches(known, /^(?:0|[1-9]\d{0,13})(?:\.\d{0,9}[1-9])?$/u)
      && (status === 'estimated' ? total === known : status === 'partially_priced' && total === null)
}

function count(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function choices(value: unknown, options: string[], minimum = 1) {
  return Array.isArray(value) && value.length >= minimum && value.length <= options.length
    && value.every((v: unknown) => typeof v === 'string' && options.includes(v)) && new Set(value).size === value.length
}

function model(value: unknown) {
  return isRecord(value) && hasExactKeys(value, [...priceKeys, ...tokens, 'model', 'unknown_token_fields', 'billing_classes', 'bases'])
    && text(value.model) && Array.from(value.model).length <= 256 && price(value)
    && tokens.every(field => count(value[field])) && count(value.reasoning_tokens) && count(value.output_tokens)
    && value.reasoning_tokens <= value.output_tokens && choices(value.unknown_token_fields, tokens, 0)
    && choices(value.billing_classes, ['subscription', 'gateway', 'api_key', 'managed'])
    && choices(value.bases, ['price_table', 'gateway', 'harness_list', 'harness_managed'])
}

function time(value: unknown) {
  return typeof value === 'string' && instant(value.length === 20 ? value.replace(/Z$/u, '.000000Z') : value)
}

function cost(value: unknown): value is Cost {
  return isRecord(value) && hasExactKeys(value, ['version', 'as_of', 'observed_at', 'models', ...priceKeys, ...gaps])
    && value.version === 1 && time(value.as_of) && (value.observed_at === null || time(value.observed_at))
    && price(value) && gaps.every(field => count(value[field])) && Array.isArray(value.models)
    && value.models.length <= 1024 && value.models.every(model) && bytes(value) <= 1048576
}

function githubId(value: unknown): value is string {
  return matches(value, /^[1-9][0-9]{0,18}$/u) && BigInt(value) <= 9223372036854775807n
}

function repairLabel(value: unknown) {
  if (!isRecord(value) || !hasExactKeys(value, ['binding_id', 'owner_id', 'repository_id', 'issue_id',
    'issue_number', 'sender_id', 'run_id', 'attempt'])) return
  const { binding_id, owner_id, repository_id, issue_id, issue_number, sender_id, run_id, attempt } = value
  if (key(binding_id) && key(owner_id) && githubId(repository_id) && githubId(issue_id)
    && githubId(issue_number) && githubId(sender_id) && githubId(run_id) && githubId(attempt)) {
    return { binding_id, owner_id, repository_id, issue_id, issue_number, sender_id, run_id, attempt }
  }
}

function publication(value: unknown) {
  if (!isRecord(value) || !hasExactKeys(value, ['mode', 'owner', 'repository', 'base_branch',
    'repository_id', 'app_id', 'installation_id', 'bot_account_id'])) return
  const { mode, owner, repository, base_branch, repository_id, app_id, installation_id, bot_account_id } = value
  if ((mode === 'simulation' || mode === 'github') && matches(owner, /^[a-zA-Z0-9_-]{1,100}$/u)
    && matches(repository, /^[a-zA-Z0-9_.-]{1,100}$/u) && text(base_branch)
    && githubId(repository_id) && githubId(app_id) && githubId(installation_id) && githubId(bot_account_id)) {
    return { mode, owner, repository, base_branch, repository_id, app_id, installation_id, bot_account_id }
  }
}

export function localRepair({ form, target_ref: target }: BoundItem) {
  const keys = ['kind', 'question', 'diff', 'baseline', 'verification']
  const publish = Object.hasOwn(form, 'destination')
  const labelled = Object.hasOwn(form, 'request')
  if (publish) keys.push('destination')
  if (labelled) keys.push('request')
  if (target?.pushed_by.kind !== 'local_service' || form.kind !== 'local_repair'
    || target.pushed_by.provider_instance !== 'kora-local'
    || target.pushed_by.stable_id !== 'kora-local-candidate'
    || !hasExactKeys(form, keys)) return
  const { question, diff, baseline, verification } = form
  const destination = publish ? publication(form.destination) : null
  const request = labelled ? repairLabel(form.request) : null
  if (request && destination && request.repository_id !== destination.repository_id) return
  if (typeof question === 'string' && typeof diff === 'string' && destination !== undefined && request !== undefined
    && typeof baseline === 'string' && typeof verification === 'string') {
    return { question, diff, baseline, verification, destination, request }
  }
}

export function actionable({ item }: Review, now: number) {
  return item.status === 'pending' && item.target_ref !== null && item.error === null
    && (item.observed_head_sha === null || item.observed_head_sha === item.bound_commit_sha)
    && (item.form.kind !== 'local_repair' || !!localRepair(item))
    && (item.deadline === null || Date.parse(item.deadline) > now)
}

export function requestBound(ns: string, action: Selection | Submit, marker: string, signal: AbortSignal) {
  return consoleRequest<Page | Review | Receipt>(ns, marker, signal, () => {
    const root = 'inbox/bound'
    if (!boundEnabled()) throw new RunEventsFailure('destination_policy')
    if (action.kind === 'list') {
      if ((action.cursor !== undefined && !key(action.cursor))
        || (action.status !== 'all' && !statuses.includes(action.status))) throw new RunEventsFailure('destination_policy')
      return { path: root + '?status=' + action.status + (action.cursor ? '&cursor=' + action.cursor : '') }
    }
    const id = action.kind === 'read' ? action.id : action.review.item.id
    if (!key(id)) throw new RunEventsFailure('destination_policy')
    const path = root + '/' + id
    if (action.kind === 'read') return { path }
    const { review, comments, decision } = action
    if (!actionable(review, Date.now()) || !digest(review.revision) || !validJsonUnicode(comments)
      || comments.includes('\0') || Array.from(comments).length > 2048) throw new RunEventsFailure('destination_policy')
    return { path: path + '/respond', body: JSON.stringify({ revision: review.revision, comments, decision }) }
  }, (data, text) => {
    if (!isRecord(data)) throw new RunEventsFailure('schema')
    if (action.kind === 'list' && hasExactKeys(data, ['items', 'next_cursor']) && Array.isArray(data.items)
      && data.items.length <= 25 && data.items.every((row: unknown): row is BoundItem => item(ns, row)
        && (action.status === 'all' || row.status === action.status))
      && data.items.every((row, index, rows) => row.id > (rows[index - 1]?.id ?? action.cursor ?? ''))
      && (data.next_cursor === null || (key(data.next_cursor) && data.next_cursor === data.items.at(-1)?.id))) {
      return { kind: 'page', items: data.items, next: data.next_cursor }
    }
    if (action.kind === 'read' && hasExactKeys(data, ['item', 'revision', 'cost']) && item(ns, data.item)
      && data.item.id === action.id && data.item.run_id === action.run
      && data.item.graph_version_id === action.graphVersion && data.item.bound_commit_sha === action.commit && digest(data.revision)
      && (data.cost === null || cost(data.cost)) && (data.cost === null) === (data.item.cost_digest === null)) {
      let raw: string | null = null
      JSON.parse(text, (_, value: unknown): unknown => {
        if (typeof value === 'number' && !Number.isSafeInteger(value)) raw = text
        return value
      })
      return { kind: 'review', item: data.item, revision: data.revision, cost: data.cost, raw }
    }
    if (action.kind === 'submit' && hasExactKeys(data, ['id', 'decision', 'status', 'node_status', 'bound_commit_sha', 'observed_head_sha'])
      && data.id === action.review.item.id && data.decision === action.decision
      && data.bound_commit_sha === action.review.item.bound_commit_sha && data.observed_head_sha === data.bound_commit_sha) {
      const approved = action.decision === 'approve'
      const status = approved ? 'approved' : 'rejected'
      if (data.status === status && data.node_status === (approved ? 'succeeded' : 'failed')) return { kind: 'receipt', status }
    }
    throw new RunEventsFailure('schema')
  })
}

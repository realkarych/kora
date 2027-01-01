import { isRecord, prefixedId } from './runEvents'

function text(value: unknown) {
  if (typeof value !== 'string' || !value.length || value.length > 128) throw new Error()
  return value
}

function number(value: unknown) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) throw new Error()
  return value
}

function flag(value: unknown) {
  if (typeof value !== 'boolean') throw new Error()
  return value
}

function list(value: unknown): unknown[] {
  if (!Array.isArray(value) || value.length > 36) throw new Error()
  return value
}

function money(value: unknown) {
  if (value === null) return null
  const amount = text(value)
  if (!/^(?:0|[1-9]\d{0,13})(?:\.\d{1,10})?$/u.test(amount)) throw new Error()
  return amount
}

export function profile(value: unknown) {
  if (!isRecord(value)) throw new Error()
  const name = text(value.name)
  const label = [name, text(value.harness), text(value.model), value.effort && text(value.effort),
    value.instructions && text(value.instructions), ...list(value.skills).map(text), value.subscription === true && 'Subscription'].filter(Boolean).join(' · ')
  return { name, label }
}

export type Profile = ReturnType<typeof profile>

export function plainLabel(checker: string) {
  if (/^[a-f0-9]{64}$/u.test(checker)) return 'Constant baseline'
  return checker === 'ci_decision.v1' || checker === 'checkout.v1' ? 'Plain code' : 'Plain baseline'
}

export function effort(values: FormDataEntryValue[], slots: number) {
  if (!values.length) return {}
  if (values.length !== slots) throw new Error()
  return { human_minutes: values.map(value => {
    if (typeof value !== 'string' || !/^\d{1,5}$/u.test(value) || Number(value) > 10080) throw new Error()
    return Number(value)
  }) }
}

export function matrixLimits(live: boolean, parallel: number) {
  return { max_trials: 36, max_events: 400, max_attempts: live ? 4 : 64, timeout_seconds: 10, max_parallel: parallel }
}

export function recordingLimit(limits = matrixLimits(false, 1)) {
  return `${String(limits.max_attempts)} attempts and ${String(limits.max_events)} events`
}

function issueHint(issue: string, limits: ReturnType<typeof matrixLimits>) {
  switch (issue) {
    case 'unsupported_graph': return 'Check the version and review rule. Live trials need one isolated structured agent with all parameters. Try recordings for other graphs.'
    case 'profile_unavailable': return 'Refresh review and select an available profile.'
    case 'input_mismatch': return 'Check the graph input schema against the reviewed parameters.'
    case 'recording_limit': return `Choose a recording with at most ${recordingLimit(limits)}.`
    case 'recording_mismatch': return 'Choose a recording with matching inputs, rule and version.'
    default: return 'Check the reviewed case and version.'
  }
}

type PreviewRequest = {
  mode: string; repeats: number; plain: boolean; soft_usd: FormDataEntryValue | null
  variants: { variant_id: FormDataEntryValue | null }[]
  limits: ReturnType<typeof matrixLimits>
}

export function previewMatrix(value: unknown, request: PreviewRequest, caseIds: string[]) {
  if (!isRecord(value) || value.state !== 'preview' || !['within', 'unset', 'unknown', 'over'].includes(text(value.budget))
    || value.external_writes !== false || value.production_triggers !== false || value.publication !== false || value.inbox_waits !== 0
    || !isRecord(value.limits) || !/^[a-f0-9]{64}$/u.test(text(value.plan_digest))) throw new Error()
  const limits = value.limits
  const columns = request.variants.map(column => column.variant_id)
  const slots = caseIds.length * request.repeats
  const cells = list(value.preflight)
  const cost = money(value.usd_estimate)
  if (value.mode !== request.mode || value.baseline !== columns[0] || value.repeats !== request.repeats
    || value.soft_usd !== request.soft_usd || (cost === null) !== (value.budget === 'unknown')
    || Object.entries(request.limits).some(([key, limit]) => limits[key] !== limit)
    || value.with_model !== columns.length * slots || value.without_model !== (request.plain ? slots : 0)
    || cells.length !== value.trials || cells.length !== value.with_model + value.without_model || !cells.length) throw new Error()
  if (request.plain) columns.unshift('code')
  const issues = new Set<string>()
  const hints = new Set<string>()
  cells.forEach((cell, index) => {
    const slot = Math.floor(index / columns.length)
    if (!isRecord(cell) || cell.case_id !== caseIds[Math.floor(slot / request.repeats)]
      || cell.repeat !== slot % request.repeats + 1 || cell.variant_id !== columns[index % columns.length]) throw new Error()
    if (cell.issue !== null) {
      const issue = text(cell.issue)
      issues.add(text(cell.case_id) + ' · Round ' + String(cell.repeat) + ' · ' + text(cell.variant_id) + ' · ' + issue.replaceAll('_', ' '))
      hints.add(issueHint(issue, request.limits))
    }
  })
  return {
    digest: text(value.plan_digest), mode: text(value.mode), trials: cells.length, checker: text(value.checker),
    models: value.with_model, plain: value.without_model, cost, known: money(value.known_usd), budget: text(value.budget),
    issues: [...issues], hints: [...hints],
  }
}

function score(value: unknown) {
  if (!isRecord(value) || (value.version_id !== null && !prefixedId(value.version_id, 'gv_'))) throw new Error()
  return {
    id: text(value.variant_id), version: value.version_id, profile: value.profile ? profile(value.profile).label : null,
    quality: number(value.pass_rate), first: number(value.first_round_pass), stable: number(value.all_round_stability),
    incomplete: number(value.incomplete), masked: flag(value.defect_masked), pareto: flag(value.pareto),
    cost: money(value.usd_estimate), known: money(value.known_usd), minutes: value.human_minutes === null ? null : text(value.human_minutes),
    tokens: value.tokens === null ? null : number(value.tokens), latency: value.latency_ms === null ? null : number(value.latency_ms),
  }
}

const matrixStates = ['running', 'finished', 'cancelled', 'failed', 'timeout'] as const
export type MatrixState = typeof matrixStates[number]

export function matrix(value: unknown, key: unknown, at?: string) {
  if (!isRecord(value) || (value.mode !== 'recorded' && value.mode !== 'live')) throw new Error()
  const state = matrixStates.find(item => value.state === item)
  if (!state) throw new Error()
  const scores = list(value.scores).map(score)
  const baseline = text(value.baseline)
  if (scores.length < 2 || new Set(scores.map(item => item.id)).size !== scores.length
    || !scores.some(item => item.id === baseline && item.version !== null)
    || scores.some(item => item.quality > 1 || item.first > 1 || item.stable > 1
      || (item.id === 'code') !== (item.version === null)
      || (item.profile !== null && (value.mode !== 'live' || item.id === 'code')))) throw new Error()
  const rows = list(value.rows).map(row => {
    if (!isRecord(row) || !['pass', 'fail', 'incomplete'].includes(text(row.outcome))
      || !['fixed', 'regressed', 'still_passing', 'still_failing', 'unpaired'].includes(text(row.change))) throw new Error()
    return { id: text(row.variant_id), name: text(row.case_id), repeat: number(row.repeat),
      outcome: text(row.outcome), change: text(row.change), masked: flag(row.defect_masked) }
  })
  return { key: text(key), ...(typeof at === 'string' ? { at } : {}), checker: text(value.checker), baseline, scores, rows,
    state, mode: value.mode, completed: number(value.completed), trials: number(value.trials) }
}

export type Matrix = ReturnType<typeof matrix>

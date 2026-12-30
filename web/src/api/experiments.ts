import { hash, integer } from './candidates'
import { csrfToken, sessionRequest } from './currentSession'
import { validCritical, validOutcomes, type CriticalPair } from './reviewOutcomes'
import { stagingRoot } from './evaluations'
import { allowedBrowserOrigin, hasExactKeys, instant, isRecord, prefixedId, readResponse, runBudget } from './runEvents'

type Source = { item: string; source: { message: string }; revision: number; deadline: string }
export type Queue = { instructions: string; outcomes?: string[]; items: Source[] }
type Interval = [number, number] | null
type Arm = {
  assigned: number; correct: number; incorrect: number; unknown: number; labeled: number
  cancelled: number; failed: number; late: number; unverified: number; rate_bounds: Interval
  mean_response_seconds: number | null; usd_per_correct: number | null
  cost: { completeness: string; usd_estimate: string | null }
}
export type Report = {
  planned: number; unassigned: number; baseline: Arm; trial: Arm; difference: number | null
  difference_bounds: Interval; interval95: Interval; imbalance_p: number | null
  recommend_b: boolean; release_allowed: boolean; blockers: string[]
}
type Series = ({ critical: 'billing_as_other'; outcomes?: never } | { critical: CriticalPair[]; outcomes: string[] }) & {
  hypothesis: string; role: string; intake_until: string; cutoff: string; expires_at: string
  baseline: { number: number }; trial: { number: number }
}
export type Intake = {
  plan_id: string | null; digest: string | null; state: string | null; planned: number | null
  assigned: number | null; series: Series | null; actions: string[]; report: Report | null; history: unknown[] | null
}

export function queue(value: unknown): value is Queue {
  if (!isRecord(value)) return false
  const validChoices = 'outcomes' in value
    ? hasExactKeys(value, ['instructions', 'outcomes', 'items']) && validOutcomes(value.outcomes)
    : hasExactKeys(value, ['instructions', 'items'])
  return validChoices && typeof value.instructions === 'string'
    && value.instructions.length <= 512 && Array.isArray(value.items) && value.items.length <= 48
    && value.items.every((row: unknown) => isRecord(row) && hasExactKeys(row, ['item', 'source', 'revision', 'deadline'])
      && prefixedId(row.item) && instant(row.deadline)
      && integer(row.revision, 0) && row.revision < 3 && isRecord(row.source) && hasExactKeys(row.source, ['message'])
      && typeof row.source.message === 'string' && row.source.message.length <= 1024)
}

function number(value: unknown) {
  return value === null || (typeof value === 'number' && Number.isFinite(value))
}
function interval(value: unknown) {
  return value === null || (Array.isArray(value) && value.length === 2 && value.every(x => Number.isFinite(x)))
}
function arm(value: unknown) {
  return isRecord(value) && interval(value.rate_bounds) && isRecord(value.cost) && typeof value.cost.completeness === 'string'
    && (value.cost.usd_estimate === null || typeof value.cost.usd_estimate === 'string')
    && number(value.mean_response_seconds) && number(value.usd_per_correct)
    && [value.assigned, value.correct, value.incorrect, value.unknown, value.unverified, value.labeled, value.failed, value.late, value.cancelled]
      .every(n => integer(n, 0) && n <= 48)
}

export function intake(value: unknown): value is Intake {
  if (!isRecord(value) || !Array.isArray(value.actions)
    || !value.actions.every((a: unknown) => typeof a === 'string' && ['deliver', 'pause', 'resume', 'stop', 'finalize'].includes(a))) return false
  const { series, report } = value
  if (value.plan_id === null) return series === null && report === null && !value.actions.length
  if (!prefixedId(value.plan_id, 'ev_')
    || !hash(value.digest) || !integer(value.planned, 2) || value.planned > 48 || !integer(value.assigned, 0)
    || value.assigned > value.planned || typeof value.state !== 'string') return false
  if (series !== null && (!isRecord(series)
    || ('outcomes' in series ? !validOutcomes(series.outcomes) || !validCritical(series.critical, series.outcomes)
      : series.critical !== 'billing_as_other')
    || series.plan_id !== value.plan_id || series.environment !== 'recorded_staging'
    || !instant(series.cutoff) || !instant(series.expires_at) || !instant(series.intake_until)
    || !isRecord(series.baseline) || !integer(series.baseline.number) || !isRecord(series.trial) || !integer(series.trial.number)
    || typeof series.hypothesis !== 'string' || (series.role !== 'descriptive' && series.role !== 'required'))) return false
  return report === null || (series !== null && isRecord(report) && report.planned === value.planned && integer(report.unassigned, 0)
    && typeof report.recommend_b === 'boolean' && typeof report.release_allowed === 'boolean' && arm(report.baseline) && arm(report.trial)
    && Array.isArray(report.blockers) && report.blockers.every(item => typeof item === 'string')
    && number(report.difference) && interval(report.interval95) && interval(report.difference_bounds) && number(report.imbalance_p))
}

export function confirms(value: unknown, request: unknown) {
  if (!isRecord(value) || !isRecord(request) || value.action !== request.action) return false
  if (request.action === 'label') return hasExactKeys(value, ['item', 'action', 'at', 'revision']) && instant(value.at)
    && value.item === request.item && integer(request.revision, 0) && value.revision === request.revision + 1
  return value.plan_id === request.plan_id && hash(value.digest)
    && (request.action === 'authorize' || value.digest === request.digest)
}

export type Session = { namespace: string; graph: string; marker: string; expire: () => void }
export async function exchange({ namespace, graph, marker, expire }: Session, signal: AbortSignal,
  path: 'experiments' | 'experiments?queue=labels', body?: string) {
  if (!allowedBrowserOrigin(location.origin) || csrfToken() !== marker) {
    expire()
    throw new Error()
  }
  const root = stagingRoot(namespace, graph)
  const budget = runBudget(signal, 30000)
  try {
    const headers = new Headers({ Accept: 'application/json' })
    if (body) {
      headers.set('Content-Type', 'application/json')
      headers.set('X-CSRF-Token', marker)
    }
    const response = await readResponse(() => window.fetch(root + path,
      { ...sessionRequest(body ? 'POST' : 'GET'), signal: budget.signal, headers, body }), budget.check,
    { requestId: null, errorText: null, session: { marker, expire, signal } }, marker, false, 262144)
    if (!response.ok) throw new Error(String(response.status))
    const data: unknown = await response.json()
    budget.check()
    if (csrfToken() !== marker || JSON.stringify(data).includes(marker)) throw new Error()
    return data
  } finally {
    budget.release()
  }
}

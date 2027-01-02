import { plainLabel } from './api/benchmark'
import { isRecord } from './api/runEvents'
import { earliestExpiry, ReviewRefusal, type ReviewFailureKind, type ReviewScope } from './api/runReview'
import { savedEvidence, type Evidence } from './reviewEvidence'

export function reviewCommand(operation: object) {
  const action = isRecord(operation) && typeof operation.action === 'string' ? operation.action : ''
  const slot = (action === 'confirm' || action === 'reject') && isRecord(operation) && typeof operation.cause_id === 'string'
    ? 'decision:' + operation.cause_id : action
  return { action, slot, operation }
}

export type Command = ReturnType<typeof reviewCommand>

export type Receipt =
  | { kind: 'draft'; draft: string }
  | { kind: 'preview'; plan: Plan }
  | { kind: 'judge_settings' | 'entry'; evidence: Evidence }

export class PendingCommands {
  private readonly keys = new Map<string, { payload: string; key: string }>()

  prepare({ slot, operation }: Command) {
    const payload = JSON.stringify(operation)
    const pending = this.keys.get(slot)
    if (pending?.payload === payload) return { key: pending.key, operation }
    const key = crypto.randomUUID()
    this.keys.set(slot, { payload, key })
    return { key, operation }
  }

  accept(scope: ReviewScope, previous: Evidence, { action, slot, operation }: Command, response: Record<string, unknown>): Receipt {
    const { draft, entry } = response
    if (action !== 'judge_settings') {
      if (isRecord(draft) && draft.run_id === scope.run && draft.version_id === scope.version) {
        this.keys.delete(slot)
        return { kind: 'draft', draft: JSON.stringify(draft, null, 2) }
      }
      if (!isRecord(entry)) throw new Error()
      if (action === 'preview') {
        const plan = comparisonPlan(operation, entry)
        this.keys.delete(slot)
        return { kind: 'preview', plan: { ...plan, expires: earliestExpiry(null, entry) } }
      }
    }
    const evidence = savedEvidence(scope, previous, action, operation, response)
    this.keys.delete(slot)
    return { kind: action === 'judge_settings' ? 'judge_settings' : 'entry', evidence }
  }

  confirm(entryKeys: string[]) {
    const confirmed = new Set<string>()
    for (const [slot, { key }] of this.keys) {
      if (!entryKeys.includes(key)) continue
      confirmed.add(slot)
      this.keys.delete(slot)
    }
    return confirmed
  }

  clear() {
    this.keys.clear()
  }

  refuse({ slot }: Command) {
    this.keys.delete(slot)
  }
}

export const previewExpired = 'Comparison preview expired. Refresh review and preview again.'

function comparisonPlan(operation: object, entry: Record<string, unknown>) {
  const report = entry.comparison
  if (!isRecord(report) || report.state !== 'preview' || typeof report.plan_digest !== 'string'
    || !/^[a-f0-9]{64}$/u.test(report.plan_digest) || report.live_calls !== 0 || report.mode !== 'recorded'
    || typeof report.checker !== 'string' || !['unknown', 'over', 'within', 'unset'].includes(String(report.budget))
    || !isRecord(operation) || !Array.isArray(operation.cases)) throw new Error()
  const cases: unknown[] = operation.cases
  return {
    cases,
    soft_usd: typeof operation.soft_usd === 'string' ? operation.soft_usd : null,
    plan_digest: report.plan_digest,
    warning: report.budget === 'unknown' || report.budget === 'over',
    summary: String(report.trials) + ' checks · ' + String(report.without_model) + ' ' + plainLabel(report.checker).toLowerCase()
      + ' · No live calls · Model unverified · '
      + (typeof report.usd_estimate === 'string' ? 'Recorded cost USD ' + report.usd_estimate : 'Price unknown')
      + (report.budget === 'over' ? ' · Over the requested threshold' : ''),
  }
}

export type Plan = ReturnType<typeof comparisonPlan> & { expires: number | null }
export type Saved = 'judge_settings' | 'entry' | null
export const unavailable = 'Review unavailable. Check your access and retry.'

export function reviewFailure(error: unknown, kind: ReviewFailureKind, post: Command | null, saved: Saved, keepView: boolean) {
  if (saved && kind === 'transient') {
    return saved === 'judge_settings'
      ? 'AI judge settings saved, but refreshing the review failed. Choose Refresh review to sync the latest run evidence.'
      : 'Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.'
  }
  if (error instanceof ReviewRefusal && (!post || kind === 'definitive' || error.reason === 'read_budget_exceeded'
    || post.action === 'preview' || post.action === 'draft')) return error.message
  if (!post) return keepView ? 'Refresh failed. Your form entries were kept. Choose Refresh review to check current evidence.' : unavailable
  switch (post.action) {
    case 'preview': return 'Comparison preview unavailable. Check case pins, matching inputs and the two versions.'
    case 'draft': return 'Case draft unavailable. Refresh review and retry.'
    case 'judge_settings': return 'AI judge settings outcome unknown. Refresh review to check the current settings before retrying.'
    case 'stop': return 'Stop unconfirmed. Refresh review to check progress.'
    default: return 'Action outcome unknown. The server may have saved an entry. Choose Refresh review before retrying.'
  }
}

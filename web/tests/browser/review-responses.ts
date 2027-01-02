import type { Route } from 'playwright'
import { saved } from './run-result.ts'

const run = saved.run_id
const version = { run_id: run, version_id: saved.graph_version_id }
const recorded = '2026-12-29T10:00:00.000000Z'

export const budgetExceeded = { status: 409, json: {
  error: { code: 'API002', message: 'limit', retryable: false, details: { reason: 'read_budget_exceeded' } },
} }
export const cancelled = { status: 409, json: { error: { code: 'API002', message: 'cancelled', retryable: false } } }
export const unexpected = { status: 400, json: { error: { code: 'API003', message: 'unexpected', retryable: false } } }

export type ReviewEntry = { key: string; [field: string]: unknown }
export type ReviewOperation = Record<string, unknown>

export function reviewPost(route: Route) {
  return route.request().postDataJSON() as { key: string; operation: ReviewOperation }
}

export function reviewEntry(key: string, action: unknown, fields: Record<string, unknown>) {
  return { ...version, at: recorded, action, key, ...fields }
}

export function receipt(entry: ReviewEntry, key = entry.key) {
  return { json: { run_id: run, key, entry } }
}

export function matrixPreview(key: string, limits: unknown, digest: string, at = recorded) {
  const matrix = {
    mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
    checker: 'ci_decision.v1', state: 'preview', plan_digest: digest.repeat(64),
    publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
    trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
    limits, variants: [{ variant_id: 'baseline' }],
    preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
      { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
  }
  return receipt(reviewEntry(key, 'matrix_preview', { at, matrix }))
}

export function recordedMatrix(baselineLatency = 10) {
  const scores = ['code', 'baseline'].map((variant_id, index) => ({
    variant_id, version_id: index ? version.version_id : null, profile: null,
    pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
    defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
    human_minutes: null, tokens: index ? 10 : 0, latency_ms: index ? baselineLatency : 10,
  }))
  return { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
    state: 'running', completed: 0, trials: 2, scores, rows: [] }
}

export function comparisonPreview(digest: string) {
  return {
    checker: 'ci_decision.v1', plan_digest: digest.repeat(64), trials: 1, without_model: 1, live_calls: 0,
    mode: 'recorded', usd_estimate: '0', budget: 'within', state: 'preview', scores: [], cases: [],
  }
}

export function caseDraft(key: string, operation: ReviewOperation) {
  const draft = { ...version, case_id: operation.case_id, task_id: operation.task_id,
    revision: operation.revision, source: operation.source, reproducible: false }
  return { json: { run_id: run, key, draft } }
}

export function assessment(key: string, operation: ReviewOperation, at = recorded) {
  return reviewEntry(key, 'assess', {
    at,
    assessment: { task_id: operation.task_id, step: 'triage', checker: 'ci_decision.v1', rubric: 'ci_quote.v1',
      check: 'pass', reason: null, judge: operation.judge ? 'supports' : 'not_selected', citation: null,
      judge_microusd: null, model: operation.judge ? 'test-judge' : null, needs_human_review: false },
  })
}

export function reviewEnvelope(entries: Record<string, unknown>[], expiresAt: string | null = null) {
  return {
    ...version, graph: 'ci_decision', sample: [run],
    elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
    known_usd: null, evidence_expires_at: expiresAt, steps: [], pending: [], intervals: [],
    entries, causes: [], can_review: true, judge_enabled: false,
  }
}

function signal() {
  let resolve!: () => void
  const promise = new Promise<void>(done => { resolve = done })
  return { promise, resolve }
}

export function heldResponse() {
  const arrived = signal()
  const released = signal()
  return {
    started: arrived.promise,
    release: released.resolve,
    wait() {
      arrived.resolve()
      return released.promise
    },
  }
}

type HeldAction = 'matrix_run' | 'stop' | 'draft' | 'preview'

export class ReviewPosts {
  private readonly pending = new Map<HeldAction, ReturnType<typeof heldResponse>>()

  hold(action: HeldAction) {
    const response = heldResponse()
    this.pending.set(action, response)
    return response
  }

  pause(action: HeldAction) {
    const response = this.pending.get(action)
    this.pending.delete(action)
    return response?.wait()
  }
}

const readErrors = {
  409: budgetExceeded.json.error,
  500: { code: 'API010', message: 'internal', retryable: false },
  503: { code: 'API011', message: 'busy', retryable: true },
  403: { code: 'API005', message: 'denied', retryable: false },
}

type ReadStatus = 200 | keyof typeof readErrors

export class ReviewReads {
  entries: ReviewEntry[] = []
  private snapshot?: { entries: ReviewEntry[]; response: ReturnType<typeof heldResponse> }
  private replies: { status: ReadStatus; settled?: () => void }[] = []

  holdSnapshot(entries = this.entries) {
    const response = heldResponse()
    this.snapshot = { entries: [...entries], response }
    return response
  }

  queue(...statuses: ReadStatus[]) {
    this.replies = statuses.map(status => ({ status }))
  }

  failBackgroundReads() {
    const stop = signal()
    const run = signal()
    this.replies = [{ status: 503, settled: stop.resolve }, { status: 503, settled: run.resolve }]
    return { stopRead: stop.promise, runRead: run.promise }
  }

  get remaining() {
    return this.replies.length
  }

  async reply(route: Route, options: { judge_enabled?: boolean; causes?: Record<string, unknown>[] } = {}) {
    const held = this.snapshot
    this.snapshot = undefined
    const next = held ? undefined : this.replies.shift()
    if (held) await held.response.wait()
    if (next && next.status !== 200) {
      await route.fulfill({ status: next.status, json: { error: readErrors[next.status] } })
    } else {
      await route.fulfill({ json: { ...reviewEnvelope(held?.entries ?? this.entries), ...options } })
    }
    next?.settled?.()
  }
}

export class ConcurrentReview {
  readonly reads = new ReviewReads()
  readonly posts = new ReviewPosts()
  readonly stopKeys: string[] = []
  readonly assessKeys: string[] = []
  private readonly stopped = new Set<string>()
  private readonly running = recordedMatrix(20)
  nextRun: 'invalid' | 'conflict' | undefined
  nextStop: 'budget' | 'conflict' | undefined
  nextAssessment: 'invalid' | 'lost' | 'lost_saved' | undefined

  async reply(route: Route) {
    if (route.request().method() === 'GET') return this.reads.reply(route, { judge_enabled: true })
    const { key, operation } = reviewPost(route)
    switch (operation.action) {
      case 'matrix_preview':
        return route.fulfill(matrixPreview(key, operation.limits, 'b'))
      case 'matrix_run':
        return this.runMatrix(route, key)
      case 'stop':
        return this.stop(route, key, String(operation.benchmark_key))
      case 'draft':
        await this.posts.pause('draft')
        return route.fulfill(caseDraft(key, operation))
      case 'preview':
        await this.posts.pause('preview')
        return route.fulfill(receipt(reviewEntry(key, 'preview', { comparison: {
          state: 'preview', plan_digest: 'c'.repeat(64), live_calls: 0, mode: 'recorded',
          checker: 'ci_decision.v1', budget: 'within', trials: 2, without_model: 1, usd_estimate: '0',
        } })))
      default:
        return this.assess(route, key, operation)
    }
  }

  private async runMatrix(route: Route, key: string) {
    const failure = this.nextRun
    this.nextRun = undefined
    if (failure === 'invalid') {
      return route.fulfill({ status: 422, json: { error: { code: 'API003', message: 'expired source', retryable: false } } })
    }
    if (failure === 'conflict') {
      return route.fulfill({ status: 409, json: { error: { code: 'API004', message: 'conflict', retryable: false } } })
    }
    this.reads.entries.unshift(reviewEntry(key, 'matrix_run', { matrix: this.running }))
    await this.posts.pause('matrix_run')
    if (this.stopped.has(key)) return route.fulfill(cancelled)
    const matrix = { ...this.running, state: 'finished', completed: 2 }
    this.reads.entries = this.reads.entries.map(item => item.key === key ? { ...item, matrix } : item)
    return route.fulfill(receipt(reviewEntry(key, 'matrix_run', { matrix })))
  }

  private async stop(route: Route, key: string, target: string) {
    this.stopKeys.push(key)
    const failure = this.nextStop
    this.nextStop = undefined
    if (failure === 'budget') return route.fulfill(budgetExceeded)
    const matrix = { ...this.running, state: 'cancelled' }
    if (failure !== 'conflict') {
      this.stopped.add(target)
      this.reads.entries = this.reads.entries.map(item => item.key === target ? { ...item, matrix } : item)
    }
    await this.posts.pause('stop')
    if (failure === 'conflict') {
      return route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'already finished', retryable: false } } })
    }
    return route.fulfill(receipt(reviewEntry(key, 'stop', { benchmark_key: target, matrix })))
  }

  private async assess(route: Route, key: string, operation: ReviewOperation) {
    this.assessKeys.push(key)
    const failure = this.nextAssessment
    this.nextAssessment = undefined
    if (failure === 'invalid') {
      return route.fulfill({ status: 422, json: { error: { code: 'API003', message: 'invalid', retryable: false } } })
    }
    if (failure === 'lost') return route.abort('failed')
    const entry = assessment(key, operation)
    this.reads.entries.unshift(entry)
    if (failure === 'lost_saved') return route.abort('failed')
    return route.fulfill(receipt(entry))
  }
}

import { matrix, profile, type Matrix, type Profile } from './benchmark'
import { csrfToken, sessionRequest } from './currentSession'
import { allowedBrowserOrigin, instant, isRecord, prefixedId, readResponse, runBudget, validJsonUnicode,
  validRunEventsScope } from './runEvents'
import type { AssessmentView, ComparisonView, Price, ProcessTimingView, RecurringCauseView, TaskWaitView } from '../workflowViews'

export type ReviewScope = {
  namespace: string; run: string; version: string; marker: string
  expire: () => void; onAccessLost: () => void
}
export type Review = {
  timing: ProcessTimingView
  waits: TaskWaitView[]
  sample: string[]
  steps: string[]
  assessments: AssessmentView[]
  comparisons: ComparisonView[]
  matrices: Matrix[]
  profiles: Profile[]
  causes: (RecurringCauseView & { id: string; examples: string[] })[]
  operator: boolean
  judge: boolean
  graph: string
  outcomes: string[] | null
  running: string[]
  finished: { key: string; digest: string }[]
  handoffs: string[]
  expires: number | null
  spend: string
}

function text(value: unknown) {
  if (typeof value !== 'string' || value.length > 2048) throw new Error()
  return value
}
function nullable(value: unknown) {
  return value === null ? null : text(value)
}
function count(value: unknown) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) throw new Error()
  return value
}
function rows(value: unknown): unknown[] {
  if (!Array.isArray(value)) throw new Error()
  return value
}
function runs(value: unknown) {
  return rows(value).map(id => {
    if (!prefixedId(id, 'run_')) throw new Error()
    return id
  })
}
function minutes(value: unknown) {
  return value === null ? null : Math.round(count(value) / 0.6) / 100
}
function waitKind(kind: unknown) {
  if (kind === 'worker') return 'queue'
  if (kind === 'review' || kind === 'ci') return kind
  if (kind === 'next_action') return 'next_step'
  return 'unknown'
}
function member<T extends string>(value: unknown, choices: readonly T[]): T {
  const item = choices.find(choice => value === choice)
  if (!item) throw new Error()
  return item
}
function assessment(run: string, value: unknown): AssessmentView {
  if (!isRecord(value)) throw new Error()
  const check = member(value.check, ['pass', 'fail', 'incomplete', 'error'])
  const judgment = value.judge === 'deterministic_failure' || value.judge === 'checker_error'
    ? 'not_applicable' : member(value.judge, ['supports', 'does_not_support', 'insufficient_evidence', 'not_selected', 'unavailable', 'error'])
  const selected = Number(judgment !== 'not_selected')
  const scored = Number(['supports', 'does_not_support', 'insufficient_evidence'].includes(judgment))
  const price: Price = value.judge_microusd === null ? { totalUsd: null, knownUsd: null }
    : { totalUsd: String(count(value.judge_microusd) / 1_000_000) }
  const common = { run, question: 'Does the quote explain the cause or only a consequence?', checker: text(value.checker),
    check, finding: nullable(value.reason)?.replaceAll('_', ' ') ?? 'No mandatory violation observed.',
    rubric: text(value.rubric), model: nullable(value.model), required: false, needs_human_review: value.needs_human_review === true,
    price, sample: 'This assessment', coverage: { eligible: 1, selected, scored, unknown: selected - scored, notSelected: 1 - selected } }
  if (judgment === 'supports' || judgment === 'does_not_support' || judgment === 'insufficient_evidence') {
    return { ...common, judgment, explanation: null, source: nullable(value.citation) }
  }
  return { ...common, judgment, explanation: null, source: null }
}
function comparison(value: Record<string, unknown>, key: string): ComparisonView {
  const score = (arm: string) => {
    const row = rows(value.scores).find(item => isRecord(item) && item.variant === arm)
    if (!isRecord(row)) throw new Error()
    return { version: text(row.version), passed: count(row.passed),
      price: { totalUsd: nullable(row.usd_estimate), knownUsd: nullable(row.known_usd) } }
  }
  const outcome = (item: unknown) => member(item, ['pass', 'fail', 'incomplete'])
  return { suite: 'Recorded outputs · ' + key, criterion: text(value.checker), total: rows(value.cases).length,
    decision: 'Manual release · ' + text(value.state) + ' · ' + text(value.reason).replaceAll('_', ' ')
      + (value.recommendation ? ' · Review ' + text(value.recommendation) : ''),
    variants: { code: score('code'), graph: score('graph'), candidate: score('candidate') },
    cases: rows(value.cases).map(item => {
      if (!isRecord(item)) throw new Error()
      return { id: text(item.case_id) + ' · ' + String(count(item.repeat)), evidence: 'Recording ' + String(count(item.repeat)), code: outcome(item.code), graph: outcome(item.graph),
        candidate: outcome(item.candidate), change: member(item.change, ['fixed', 'regressed', 'still_passing', 'still_failing', 'unpaired']) }
    }) }
}

export function parseReview(scope: ReviewScope, value: unknown): Review {
  if (!isRecord(value) || value.run_id !== scope.run || value.version_id !== scope.version || !validJsonUnicode(value)) throw new Error()
  if (value.evidence_expires_at !== null && !instant(value.evidence_expires_at)) throw new Error()
  const expires = value.evidence_expires_at === null ? null : Date.parse(value.evidence_expires_at)
  if (expires !== null && expires <= Date.now()) throw new Error()
  const sample = runs(value.sample)
  if (!sample.includes(scope.run)) throw new Error()
  const assessments: AssessmentView[] = []
  const comparisons: ComparisonView[] = []
  const matrices: Matrix[] = []
  const running: string[] = []
  const finished: { key: string; digest: string }[] = []
  const handoffs: string[] = []
  for (const entry of rows(value.entries)) {
    if (!isRecord(entry) || entry.run_id !== scope.run || entry.version_id !== scope.version || !instant(entry.at)) throw new Error()
    if (entry.action === 'handoff') handoffs.push(text(entry.benchmark_key) + ' · ' + text(entry.reason).replaceAll('_', ' '))
    if (entry.action === 'matrix_run') {
      const report = matrix(entry.matrix, entry.key)
      matrices.push(report)
      if (report.state === 'running') running.push(report.key)
    }
    if (entry.assessment) assessments.push(assessment(scope.run, entry.assessment))
    if (isRecord(entry.comparison) && entry.action === 'benchmark') {
      if (entry.comparison.state === 'finished') finished.push({ key: text(entry.key), digest: text(entry.comparison.plan_digest) })
      if (entry.comparison.state === 'running') running.push(text(entry.key))
      if (rows(entry.comparison.scores).length) comparisons.push(comparison(entry.comparison, text(entry.key)))
    }
  }
  return {
    outcomes: value.outcomes === undefined ? null : rows(value.outcomes).map(text),
    graph: text(value.graph), operator: value.can_review === true, judge: value.judge_enabled === true,
    profiles: rows(value.matrix_profiles ?? []).map(profile), matrices, assessments, comparisons, running, finished, handoffs, sample, expires,
    spend: value.usd_estimate === null ? 'Total unknown · Known USD ' + (nullable(value.known_usd) ?? 'unknown')
      : 'Estimated USD ' + text(value.usd_estimate),
    steps: rows(value.steps).map(step => {
      if (!isRecord(step)) throw new Error()
      return text(step.path) + ' · ' + String(count(step.attempts)) + ' attempts · ' + String(count(step.retries)) + ' retries'
    }),
    waits: rows(value.pending).map(wait => {
      if (!isRecord(wait)) throw new Error()
      const review = wait.kind === 'review'
      return { task: text(value.graph) + ' · ' + scope.run, step: text(wait.path), reason: waitKind(wait.kind),
        waitingMinutes: null, cause: review ? 'A review request is open.' : 'The queued attempt has no recorded claim.',
        evidence: [{ source: 'Run events', observation: review ? 'Approval requested' : 'Node queued' }],
        limitation: 'The current wait is still open.', owner: review ? 'Assigned reviewer' : 'Operator',
        nextStep: review ? 'Inspect the request and its evidence.' : 'Check worker availability and capacity.' }
    }),
    timing: { version: scope.version, period: value.partial ? 'Partial run history' : 'Selected run', runs: 1, tasks: null,
      elapsedMinutes: minutes(value.elapsed_seconds), parallelMinutes: minutes(value.active_seconds),
      branchWorkMinutes: minutes(value.work_seconds), humanMinutes: value.human_minutes === null ? null : count(value.human_minutes),
      intervals: rows(value.intervals).map(row => {
        if (!isRecord(row)) throw new Error()
        return { path: text(row.path), kind: 'node', activity: row.activity === 'work' ? 'work' : waitKind(row.activity),
          startMinute: minutes(row.start_seconds), minutes: minutes(row.seconds) }
      }) },
    causes: rows(value.causes).map(row => {
      if (!isRecord(row)) throw new Error()
      const examples = runs(row.runs)
      if (!examples.every(run => sample.includes(run))) throw new Error()
      const pinned = row.follow_up
      const impact = isRecord(pinned) && prefixedId(pinned.pinned_version, 'gv_') ?
        'Pinned ' + pinned.pinned_version + ' · ' + text(pinned.status).replaceAll('_', ' ') + ' · Checked ' +
        String(count(pinned.checked)) + ' · Recurred ' + String(count(pinned.recurred)) + ' · Unknown ' + String(count(pinned.unknown))
        : 'No follow-up on a newly pinned version.'
      return { id: text(row.cause_id), examples, version: scope.version, period: 'Recent runs of this version',
        tasks: count(row.tasks), eligibleTasks: null, runs: examples.length, step: text(row.step), attempts: count(row.attempts),
        status: member(row.status, ['hypothesis', 'confirmed', 'rejected']), cause: text(row.reason).replaceAll('_', ' '),
        impact, gaps: 'Unreviewed runs have unknown outcomes.',
        proposedCheck: nullable(row.proposed_change)?.replaceAll('_', ' ') ?? 'Investigate with the process owner.',
        example: examples.join(', '), counterexample: null }
    }),
  }
}

export async function exchangeReview(scope: ReviewScope, signal: AbortSignal, command?: { key: string; operation: object }) {
  const { namespace, run, marker, expire } = scope
  if (!allowedBrowserOrigin(window.location.origin) || !validRunEventsScope(namespace, run)) throw new Error()
  if (marker !== csrfToken()) { expire(); throw new Error() }
  const budget = runBudget(signal, command ? 14000 : 6500)
  try {
    const response = await readResponse(() => window.fetch(`/console/api/v1/namespaces/${namespace}/runs/${run}/review`, {
      ...sessionRequest(command ? 'POST' : 'GET'),
      ...(command ? { headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': marker }, body: JSON.stringify(command) } : {}),
      signal: budget.signal,
    }), budget.check, { requestId: null, errorText: null }, marker, false, 524288)
    budget.check()
    if (response.status === 401 || marker !== csrfToken()) { expire(); throw new Error() }
    if (response.status === 403) scope.onAccessLost()
    if (response.status !== 200) throw new Error()
    const result: unknown = await response.json()
    budget.check()
    if (marker !== csrfToken()) { expire(); throw new Error() }
    if (!isRecord(result) || result.run_id !== run || (command && result.key !== command.key)) throw new Error()
    return result
  } finally {
    budget.release()
  }
}

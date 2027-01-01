import { matrix, plainLabel, profile, type Matrix, type Profile } from './benchmark'
import { validOutcomes } from './reviewOutcomes'
import { judgeSettings, type JudgeSettings } from './judgeSettings'
import { csrfToken, readAuthMode, sessionRequest } from './currentSession'
import { allowedBrowserOrigin, instant, isRecord, prefixedId, readResponse, runBudget, validJsonUnicode,
  validRunEventsScope, type Exchange } from './runEvents'
import { RunEventsFailure } from './runEventsBody'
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
  assessments: (AssessmentView & { task: string; step: string })[]
  recordedTask: string | null
  entryKeys: string[]
  causeDecisionAt: Record<string, { at: string; reject: boolean }>
  comparisons: (ComparisonView & { key: string; plain: string; effort: Record<'code' | 'graph' | 'candidate', string | null> })[]
  unscored: { key: string; checker: string; trials: number; state: 'running' | 'cancelled'; reason: 'result_unavailable' | 'stopped' | null }[]
  matrices: Matrix[]
  profiles: Profile[]
  causes: (RecurringCauseView & { id: string; examples: string[]; handoff: boolean })[]
  operator: boolean
  judge: boolean
  settings: JudgeSettings | null
  graph: string
  unavailable: string | null
  choices: { value: string; label: string }[]
  changes: string[]
  outcomes: string[] | null
  running: string[]
  finished: { key: string; digest: string; gap: string | null }[]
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
function assessment(run: string, value: unknown): Review['assessments'][number] {
  if (!isRecord(value)) throw new Error()
  const check = member(value.check, ['pass', 'fail', 'incomplete', 'error'])
  const judgment = value.judge === 'deterministic_failure' || value.judge === 'checker_error'
    ? 'not_applicable' : member(value.judge, ['supports', 'does_not_support', 'insufficient_evidence', 'not_selected', 'unavailable', 'error'])
  const checker = text(value.checker)
  const rubric = text(value.rubric)
  const quote = checker === 'ci_decision.v1' && rubric === 'ci_quote.v1'
  const selected = Number(judgment !== 'not_selected')
  const scored = Number(judgment === 'supports' || judgment === 'does_not_support')
  const price: Price = value.judge_microusd === null ? { totalUsd: null, knownUsd: null }
    : { totalUsd: String(count(value.judge_microusd) / 1_000_000) }
  const common = { run, task: text(value.task_id), step: text(value.step), question: quote ? 'Does the quote explain the cause or only a consequence?' : '', checker,
    check, finding: nullable(value.reason)?.replaceAll('_', ' ') ?? (check === 'pass' ? 'Required check passed.' : 'No reason recorded. Inspect the run evidence.'),
    rubric, model: nullable(value.model), required: false, needs_human_review: value.needs_human_review === true,
    price, sample: 'This assessment', coverage: { eligible: 1, selected, scored, unknown: selected - scored, notSelected: 1 - selected } }
  if (judgment === 'supports' || judgment === 'does_not_support' || judgment === 'insufficient_evidence') {
    return { ...common, judgment, explanation: null, source: nullable(value.citation) }
  }
  return { ...common, judgment, explanation: null, source: null }
}
export type BenchmarkKind = 'matrix' | 'comparison'

type ParsedComparison =
  | { kind: 'unscored'; state: 'running' | 'cancelled'; unscored: Review['unscored'][number] }
  | { kind: 'scored'; state: 'running' | 'finished' | 'cancelled'; comparison: Review['comparisons'][number]; finished: Review['finished'][number] | null }

function comparison(value: Record<string, unknown>, key: string): Review['comparisons'][number] {
  const state = member(value.state, ['running', 'finished', 'cancelled'] as const)
  const score = (arm: string) => {
    const row = rows(value.scores).find(item => isRecord(item) && item.variant === arm)
    if (!isRecord(row)) throw new Error()
    return { version: text(row.version), passed: count(row.passed), minutes: nullable(row.human_minutes),
      price: { totalUsd: nullable(row.usd_estimate), knownUsd: nullable(row.known_usd) } }
  }
  const outcome = (item: unknown) => member(item, ['pass', 'fail', 'incomplete'])
  const variants = { code: score('code'), graph: score('graph'), candidate: score('candidate') }
  return { key, suite: 'Recorded outputs · Model unverified · ' + key, criterion: text(value.checker), total: rows(value.cases).length,
    decision: 'Manual release · ' + state + ' · ' + text(value.reason).replaceAll('_', ' ')
      + (value.recommendation ? ' · Review ' + text(value.recommendation) : ''),
    variants, plain: plainLabel(text(value.checker)), effort: { code: variants.code.minutes, graph: variants.graph.minutes, candidate: variants.candidate.minutes },
    cases: rows(value.cases).map(item => {
      if (!isRecord(item)) throw new Error()
      return { id: text(item.case_id) + ' · ' + String(count(item.repeat)), evidence: 'Recording ' + String(count(item.repeat)), code: outcome(item.code), graph: outcome(item.graph),
        candidate: outcome(item.candidate), change: member(item.change, ['fixed', 'regressed', 'still_passing', 'still_failing', 'unpaired']) }
    }) }
}

function parseComparison(value: unknown, key: string): ParsedComparison | null {
  if (!isRecord(value)) throw new Error()
  const state = member(value.state, ['running', 'finished', 'cancelled'] as const)
  if (!rows(value.scores).length) {
    if (state !== 'running' && state !== 'cancelled') return null
    return {
      kind: 'unscored',
      state,
      unscored: {
        key,
        checker: text(value.checker),
        trials: count(value.trials),
        state,
        reason: state === 'running' ? null : member(value.reason, ['result_unavailable', 'stopped'] as const),
      },
    }
  }
  const result = comparison(value, key)
  const finished = state === 'finished' ? {
    key,
    digest: text(value.plan_digest),
    gap: Object.values(result.effort).includes(null) ? 'Graph review needs human minutes for every recording and plain check.'
      : Object.values(result.variants).some(arm => arm.price.totalUsd === null) ? 'Graph review needs complete prices.'
      : result.cases.some(row => row.change === 'unpaired' || row.code === 'incomplete') ? 'Graph review needs complete case results.'
      : null,
  } : null
  return { kind: 'scored', state, comparison: result, finished }
}

function parseStop(entry: Record<string, unknown>, expectedBenchmarkKey?: string, expectedKey?: string) {
  if (!isRecord(entry) || entry.action !== 'stop'
    || typeof entry.benchmark_key !== 'string' || !text(entry.benchmark_key)
    || (expectedBenchmarkKey !== undefined && entry.benchmark_key !== expectedBenchmarkKey)
    || typeof entry.key !== 'string' || !text(entry.key) || !instant(entry.at)
    || (expectedKey !== undefined && entry.key !== expectedKey)) {
    throw new Error()
  }
  const hasMatrix = entry.matrix != null
  const hasComparison = entry.comparison != null
  if (hasMatrix === hasComparison) throw new Error()
  if (hasMatrix) {
    if (!isRecord(entry.matrix) || entry.matrix.state !== 'cancelled') throw new Error()
    return { kind: 'matrix' as const, benchmarkKey: entry.benchmark_key, matrix: matrix(entry.matrix, entry.benchmark_key, entry.at) }
  }
  if (!isRecord(entry.comparison) || entry.comparison.state !== 'cancelled') throw new Error()
  const parsed = parseComparison(entry.comparison, entry.benchmark_key)
  if (!parsed) throw new Error()
  return { kind: 'comparison' as const, benchmarkKey: entry.benchmark_key, comparison: parsed }
}

export function benchmarkKind(view: Review, benchmarkKey: string): BenchmarkKind | null {
  if (view.matrices.some(item => item.key === benchmarkKey)) return 'matrix'
  if (view.comparisons.some(item => item.key === benchmarkKey) || view.unscored.some(item => item.key === benchmarkKey)) {
    return 'comparison'
  }
  return null
}

function isBenchmarkTerminal(view: Review, benchmarkKey: string) {
  return view.matrices.some(item => item.key === benchmarkKey && item.state !== 'running')
    || view.unscored.some(item => item.key === benchmarkKey && item.state !== 'running')
    || view.comparisons.some(item => item.key === benchmarkKey && !/^Manual release · running · /u.test(item.decision))
}

function reviewAccess(value: Record<string, unknown>) {
  const graph = text(value.graph)
  if (value.outcomes !== undefined && !validOutcomes(value.outcomes)) throw new Error()
  const outcomes = value.outcomes ?? null
  const fallback = value.checker === undefined && !outcomes
  const ci = value.checker === 'ci_decision.v1' || (fallback && graph === 'ci_decision')
  const checkout = value.checker === 'checkout.v1' || (fallback && graph === 'flaky_test')
  const choices = outcomes ? outcomes.map(label => ({ value: label, label }))
    : checkout ? [{ value: 'change', label: 'Change the wait' }]
    : ci ? [
      { value: 'inspect_test', label: 'Inspect test' }, { value: 'inspect_runner', label: 'Inspect runner' },
      { value: 'get_upstream_log', label: 'Get upstream log' },
    ] : []
  const unavailable = value.origin !== undefined && value.origin !== 'production'
    ? 'Choose a production run. This run has no confirmed production origin.'
    : value.status === 'pending' || value.status === 'running' ? 'Refresh review after this run finishes.'
    : value.can_review !== true ? 'Review unavailable. Check Operator (START) and transcript (RESULT) access, retained evidence and the pinned review rule.'
    : choices.length ? null : 'No expected outcomes supplied. Check the pinned review rule and refresh.'
  const settings = !unavailable && value.judge_settings !== undefined ? judgeSettings(value.judge_settings) : null
  const judge = !unavailable && !settings && ci && value.judge_enabled === true
  return { graph, choices, outcomes, unavailable, operator: !unavailable, judge, settings }
}

function pending(kind: unknown) {
  if (kind === 'review') return { cause: 'A review request is open.', owner: 'Assigned reviewer', nextStep: 'Inspect the request and its evidence.' }
  if (kind === 'worker') return { cause: 'The queued attempt has no recorded claim.', owner: 'Operator', nextStep: 'Check worker availability and capacity.' }
  return { cause: kind === 'dependency' ? 'Waiting for a dependency.' : 'No further cause recorded.',
    owner: null, nextStep: 'Inspect the step and its upstream events.' }
}

function changeAdvice(row: Record<string, unknown>) {
  const edits = rows(row.allowed_changes ?? []).map(edit => {
    if (!isRecord(edit)) throw new Error()
    return text(edit.rule)
  })
  if (edits.includes('append_review_instruction')) return {
    proposedCheck: 'Compare a prompt revision with independent controls. Submit an explicit proposal via CLI or MCP.', handoff: false,
  }
  if (isRecord(row.finding)) return {
    proposedCheck: text(row.finding.refusal_reason).replaceAll('_', ' ') + '. Review with the graph owner.', handoff: false,
  }
  return { proposedCheck: nullable(row.proposed_change)?.replaceAll('_', ' ')
    ?? (edits.length ? edits.map(item => item.replaceAll('_', ' ')).join(' or ') : 'Investigate with the graph owner.'),
    handoff: edits.length > 0 }
}

export function parseReview(scope: ReviewScope, value: unknown): Review {
  if (!isRecord(value) || value.run_id !== scope.run || value.version_id !== scope.version || !validJsonUnicode(value)) throw new Error()
  if (value.evidence_expires_at !== null && !instant(value.evidence_expires_at)) throw new Error()
  let expires = value.evidence_expires_at === null ? null : Date.parse(value.evidence_expires_at)
  const sample = runs(value.sample)
  if (!sample.includes(scope.run)) throw new Error()
  const assessments: Review['assessments'] = []
  const tasks = new Set<string>()
  const entryKeys: string[] = []
  const causeDecisionAt: Review['causeDecisionAt'] = {}
  const comparisons: Review['comparisons'] = []
  const unscored: Review['unscored'] = []
  const changes: string[] = []
  const matrices: Matrix[] = []
  const matrixByKey = new Map<string, { report: Matrix; fromStop: boolean }>()
  const comparisonByKey = new Map<string, { parsed: ParsedComparison; fromStop: boolean }>()
  const running: string[] = []
  const finished: Review['finished'] = []
  const handoffs: string[] = []
  for (const entry of rows(value.entries)) {
    if (!isRecord(entry) || entry.run_id !== scope.run || entry.version_id !== scope.version || !instant(entry.at)) throw new Error()
    expires = earliestExpiry(expires, entry)
    if (typeof entry.key === 'string') entryKeys.push(text(entry.key))
    if ((entry.action === 'confirm' || entry.action === 'reject') && typeof entry.cause_id === 'string') {
      const candidate = { at: entry.at, reject: entry.action === 'reject' }
      const previous = causeDecisionAt[entry.cause_id]
      if (!previous || isDecisionOlder(previous, candidate)) causeDecisionAt[entry.cause_id] = candidate
    }
    if (entry.action === 'propose' || entry.action === 'graph_draft') {
      const proposal = isRecord(entry.graph_draft) ? entry.graph_draft.proposal : entry.proposal
      if (!isRecord(proposal) || !isRecord(proposal.edit) || proposal.baseline !== scope.version
        || !prefixedId(proposal.candidate, 'gv_')) throw new Error()
      changes.push((entry.action === 'propose' ? 'Proposed change' : 'Local graph draft') + ' · ' + text(proposal.step)
        + ' · ' + text(proposal.edit.rule).replaceAll('_', ' ') + ' · ' + proposal.baseline + ' → ' + proposal.candidate
        + ' · Release remains manual.')
    }
    if (entry.action === 'handoff') handoffs.push(text(entry.benchmark_key) + ' · ' + text(entry.reason).replaceAll('_', ' '))
    if (entry.action === 'matrix_run') {
      const report = matrix(entry.matrix, entry.key, entry.at)
      if (comparisonByKey.has(report.key)) throw new Error()
      const previous = matrixByKey.get(report.key)
      if (!previous) {
        matrixByKey.set(report.key, { report, fromStop: false })
      } else if (previous.fromStop) {
        matrixByKey.set(report.key, {
          report: report.state === 'running' ? { ...previous.report, at: report.at } : report,
          fromStop: false,
        })
      } else if (previous.report.state === 'running' && report.state !== 'running') {
        matrixByKey.set(report.key, { report, fromStop: false })
      }
    }
    if (entry.assessment) {
      const parsed = assessment(scope.run, entry.assessment)
      assessments.push(parsed)
      tasks.add(parsed.task)
    }
    if (isRecord(entry.remark)) tasks.add(text(entry.remark.task_id))
    if (isRecord(entry.comparison) && entry.action === 'benchmark') {
      const key = text(entry.key)
      if (matrixByKey.has(key)) throw new Error()
      const parsed = parseComparison(entry.comparison, key)
      if (!parsed) continue
      const previous = comparisonByKey.get(key)
      if (!previous) {
        comparisonByKey.set(key, { parsed, fromStop: false })
      } else if (previous.fromStop) {
        if (parsed.state !== 'running') comparisonByKey.set(key, { parsed, fromStop: false })
      } else if (previous.parsed.state === 'running' && parsed.state !== 'running') {
        comparisonByKey.set(key, { parsed, fromStop: false })
      }
    }
    if (entry.action === 'stop') {
      const stopped = parseStop(entry)
      if (stopped.kind === 'matrix') {
        if (comparisonByKey.has(stopped.benchmarkKey)) throw new Error()
        const previous = matrixByKey.get(stopped.benchmarkKey)
        if (!previous) {
          matrixByKey.set(stopped.benchmarkKey, { report: stopped.matrix, fromStop: true })
        } else if (previous.report.state === 'running') {
          matrixByKey.set(stopped.benchmarkKey, {
            report: { ...stopped.matrix, at: previous.report.at },
            fromStop: false,
          })
        }
      } else {
        if (matrixByKey.has(stopped.benchmarkKey)) throw new Error()
        const previous = comparisonByKey.get(stopped.benchmarkKey)
        if (!previous) {
          comparisonByKey.set(stopped.benchmarkKey, { parsed: stopped.comparison, fromStop: true })
        } else if (previous.parsed.state === 'running') {
          comparisonByKey.set(stopped.benchmarkKey, { parsed: stopped.comparison, fromStop: false })
        }
      }
    }
  }
  for (const { report } of matrixByKey.values()) {
    matrices.push(report)
    if (report.state === 'running') running.push(report.key)
  }
  for (const { parsed } of comparisonByKey.values()) {
    if (parsed.kind === 'unscored') {
      unscored.push(parsed.unscored)
      if (parsed.state === 'running') running.push(parsed.unscored.key)
    } else {
      comparisons.push(parsed.comparison)
      if (parsed.state === 'running') running.push(parsed.comparison.key)
      if (parsed.finished) finished.push(parsed.finished)
    }
  }
  if (expires !== null && expires <= Date.now()) throw new Error()
  return {
    ...reviewAccess(value), changes, unscored, recordedTask: tasks.size === 1 ? ([...tasks][0] ?? null) : null, entryKeys, causeDecisionAt,
    profiles: rows(value.matrix_profiles ?? []).map(profile), matrices, assessments, comparisons, running, finished, handoffs, sample, expires,
    spend: value.usd_estimate === null ? 'Total unknown · Known USD ' + (nullable(value.known_usd) ?? 'unknown')
      : 'Estimated USD ' + text(value.usd_estimate),
    steps: rows(value.steps).map(step => {
      if (!isRecord(step)) throw new Error()
      return text(step.path) + ' · ' + String(count(step.attempts)) + ' attempts · ' + String(count(step.retries)) + ' retries'
    }),
    waits: rows(value.pending).map(wait => {
      if (!isRecord(wait)) throw new Error()
      return { task: text(value.graph) + ' · ' + scope.run, step: text(wait.path), reason: waitKind(wait.kind),
        waitingMinutes: null, ...pending(wait.kind),
        evidence: [{ source: 'Run events', observation: 'Pending · ' + text(wait.kind).replaceAll('_', ' ') }],
        limitation: 'The current wait is still open.' }
    }),
    timing: { version: scope.version, period: value.partial ? 'Incomplete timing data' : 'Selected run', runs: 1, tasks: null,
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
          + (pinned.rollback_recommended === true ? ' · Rollback recommended. Review the previous version and pinned schedules.' : '')
        : 'No follow-up on a newly pinned version.'
      return { id: text(row.cause_id), examples, version: scope.version, period: 'Recent runs of this version',
        tasks: count(row.tasks), eligibleTasks: null, runs: examples.length, step: text(row.step), attempts: count(row.attempts),
        status: member(row.status, ['hypothesis', 'confirmed', 'rejected']), cause: text(row.reason).replaceAll('_', ' '),
        impact, gaps: 'Unreviewed runs have unknown outcomes.',
        ...changeAdvice(row),
        example: examples.join(', '), counterexample: null }
    }),
  }
}

const unsavedActions = new Set(['preview', 'draft', 'matrix_preview'])
const personalJudgeDestinations = new Set(['personal_codex_v1', 'personal_claude_v1', 'personal_pi_v1'])

export function earliestExpiry(current: number | null, entry?: Record<string, unknown> | null): number | null {
  if (!isRecord(entry) || entry.expires_at === undefined || entry.expires_at === null) return current
  if (!instant(entry.expires_at)) throw new Error()
  const next = Date.parse(entry.expires_at)
  return current === null ? next : Math.min(current, next)
}

export function isExpired(expires: number | null | undefined) {
  return expires != null && expires <= Date.now()
}

function isDecisionOlder(
  candidate: { at: string; reject: boolean },
  current: { at: string; reject: boolean },
) {
  const delta = Date.parse(candidate.at) - Date.parse(current.at)
  if (delta !== 0) return delta < 0
  if (candidate.at !== current.at) return candidate.at < current.at
  return !candidate.reject && current.reject
}

export function reconcileStop(
  view: Review,
  benchmarkKey: string,
  entry: Record<string, unknown>,
  expectedKey?: string,
  expectedKind?: BenchmarkKind,
): Review {
  const stopped = parseStop(entry, benchmarkKey, expectedKey)
  const knownKind = benchmarkKind(view, benchmarkKey)
  if ((expectedKind !== undefined && stopped.kind !== expectedKind)
    || (knownKind !== null && stopped.kind !== knownKind)) {
    throw new Error()
  }
  const expires = earliestExpiry(view.expires, entry)
  const running = view.running.filter(id => id !== benchmarkKey)
  if (stopped.kind === 'matrix') {
    const existing = view.matrices.find(report => report.key === benchmarkKey)
    const nextReport = existing?.at ? { ...stopped.matrix, at: existing.at } : stopped.matrix
    const matrices = existing
      ? view.matrices.map(report => report.key === benchmarkKey ? nextReport : report)
      : [nextReport, ...view.matrices]
    return { ...view, running, matrices, expires }
  }
  if (stopped.comparison.kind === 'unscored') {
    const nextUnscored = stopped.comparison.unscored
    const had = view.unscored.some(item => item.key === benchmarkKey)
    const unscored = had
      ? view.unscored.map(item => item.key === benchmarkKey ? nextUnscored : item)
      : [nextUnscored, ...view.unscored]
    const comparisons = view.comparisons.filter(item => item.key !== benchmarkKey)
    return { ...view, running, unscored, comparisons, expires }
  }
  const nextScored = stopped.comparison.comparison
  const had = view.comparisons.some(item => item.key === benchmarkKey)
  const comparisons = had
    ? view.comparisons.map(item => item.key === benchmarkKey ? nextScored : item)
    : [nextScored, ...view.comparisons]
  const unscored = view.unscored.filter(item => item.key !== benchmarkKey)
  return { ...view, running, unscored, comparisons, expires }
}

export function reconcileMatrixRun(
  view: Review,
  benchmarkKey: string,
  entry: Record<string, unknown>,
  expectedKey?: string,
  settled = false,
): Review {
  if (!isRecord(entry) || entry.action !== 'matrix_run' || entry.key !== benchmarkKey
    || !instant(entry.at) || !isRecord(entry.matrix)
    || (expectedKey !== undefined && entry.key !== expectedKey)) {
    throw new Error()
  }
  const expires = earliestExpiry(view.expires, entry)
  const completed = matrix(entry.matrix, benchmarkKey, entry.at)
  const existing = view.matrices.find(report => report.key === benchmarkKey)
  const entryKeys = view.entryKeys.includes(benchmarkKey) ? view.entryKeys : [benchmarkKey, ...view.entryKeys]
  if (completed.state === 'running' && (settled || (existing !== undefined && existing.state !== 'running'))) {
    const running = view.running.filter(id => id !== benchmarkKey)
    return { ...view, entryKeys, expires, running }
  }
  const running = completed.state === 'running'
    ? (view.running.includes(benchmarkKey) ? view.running : [benchmarkKey, ...view.running])
    : view.running.filter(id => id !== benchmarkKey)
  const matrices = existing
    ? view.matrices.map(report => report.key === benchmarkKey ? completed : report)
    : [completed, ...view.matrices]
  return { ...view, entryKeys, expires, running, matrices }
}

export function reconcileReviewReceipt(
  scope: ReviewScope,
  view: Review | null,
  action: string,
  operation: object,
  response: Record<string, unknown>,
): Review | null {
  if (!view) return null
  if (action === 'judge_settings') {
    return { ...view, settings: judgeSettings(response.judge_settings), judge: false }
  }
  if (!isRecord(response.entry)) return view
  const expires = earliestExpiry(view.expires, response.entry)
  const expectedKey = typeof response.key === 'string' ? text(response.key) : undefined
  const key = typeof response.entry.key === 'string' ? text(response.entry.key) : null
  if (expectedKey !== undefined && key !== expectedKey) throw new Error()
  const entryAt = typeof response.entry.at === 'string' && instant(response.entry.at) ? response.entry.at : null
  const alreadyKnown = key !== null && view.entryKeys.includes(key)
  const entryKeys = key && !alreadyKnown ? [key, ...view.entryKeys] : view.entryKeys
  if (action === 'stop') {
    if (!isRecord(operation) || typeof operation.benchmark_key !== 'string') throw new Error()
    return { ...reconcileStop(view, operation.benchmark_key, response.entry, expectedKey), entryKeys }
  }
  if (action === 'matrix_run') {
    if (!key) throw new Error()
    return reconcileMatrixRun(view, key, response.entry, expectedKey)
  }
  if (action === 'assess' && response.entry.assessment) {
    const saved = assessment(scope.run, response.entry.assessment)
    const sameTask = view.recordedTask === null && view.assessments.every(row => row.task === saved.task)
    const assessments = alreadyKnown ? view.assessments : [saved, ...view.assessments]
    return { ...view, entryKeys, expires, assessments, recordedTask: sameTask ? saved.task : view.recordedTask }
  }
  if ((action === 'confirm' || action === 'reject') && isRecord(operation) && typeof operation.cause_id === 'string') {
    const candidate = entryAt ? { at: entryAt, reject: action === 'reject' } : null
    const previous = view.causeDecisionAt[operation.cause_id]
    const superseded = alreadyKnown || (candidate !== null && previous !== undefined && isDecisionOlder(candidate, previous))
    if (superseded) return { ...view, entryKeys, expires }
    const status: 'confirmed' | 'rejected' = action === 'confirm' ? 'confirmed' : 'rejected'
    const causes = view.causes.map(row => row.id === operation.cause_id ? { ...row, status } : row)
    const causeDecisionAt = candidate
      ? { ...view.causeDecisionAt, [operation.cause_id]: candidate }
      : view.causeDecisionAt
    return { ...view, entryKeys, expires, causes, causeDecisionAt }
  }
  if (action === 'benchmark' && key && isRecord(response.entry.comparison) && response.entry.comparison.state === 'running') {
    const running = isBenchmarkTerminal(view, key) || view.running.includes(key) ? view.running : [key, ...view.running]
    return { ...view, entryKeys, expires, running }
  }
  return { ...view, entryKeys, expires }
}

export class ReviewRefusal extends Error {
  readonly status: number
  readonly reason: string | null
  constructor(status: number, method: 'GET' | 'POST', reason: string | null = null, action?: string) {
    const unsaved = method === 'GET' || (action !== undefined && unsavedActions.has(action))
    super(status === 422 && method === 'GET' ? 'Review timing unavailable. Ask an operator to check the saved event order for this version.'
      : status === 422 ? 'Invalid review request. Check the case pins, rule, inputs and limits.'
      : status === 409 && reason === 'read_budget_exceeded' && unsaved
        ? 'Review timed out or exceeded the response limit. Retry in a moment.'
      : status === 409 && reason === 'read_budget_exceeded' && action === 'stop'
        ? 'Stop timed out or exceeded the response limit. Refresh review to check whether the benchmark stopped before retrying.'
      : status === 409 && reason === 'read_budget_exceeded' && action === 'judge_settings'
        ? 'AI judge settings timed out or exceeded the response limit. Refresh review to check the current settings before retrying with the same request key.'
      : status === 409 && reason === 'read_budget_exceeded'
        ? 'Review timed out or exceeded the response limit. Refresh review to check for a saved entry before retrying with the same request key.'
      : status === 409 ? 'Review conflict. Refresh to check for changes before retrying.'
      : status === 404 ? 'Evidence unavailable. Check the selected runs and retention.'
      : status === 403 ? 'Check Operator and transcript access.'
      : 'Service unavailable. Refresh review and retry.')
    this.status = status
    this.reason = reason
  }
}

export type ReviewFailureKind = 'expired' | 'denied' | 'missing' | 'definitive' | 'transient' | 'invalid'

export function classifyReviewFailure(error: unknown, marker: string, method: 'GET' | 'POST'): ReviewFailureKind {
  if (marker !== csrfToken()) return 'expired'
  if (error instanceof ReviewRefusal) {
    if (error.status === 401) return 'expired'
    if (error.status === 403) return 'denied'
    if (error.status === 404) return 'missing'
    if (method === 'GET' && (error.status === 422 || error.status < 400)) return 'invalid'
    if (error.status === 408 || error.status === 429 || (error.status >= 500 && error.status <= 599)
      || (error.status === 409 && error.reason === 'read_budget_exceeded')
      || (method === 'POST' && (error.status < 400 || error.status >= 500))) return 'transient'
    return 'definitive'
  }
  if (error instanceof RunEventsFailure) {
    if (error.reason === 'destination_policy') return 'invalid'
    if (method === 'POST') return 'transient'
    return error.reason === 'connection' || error.reason === 'deadline' || error.reason === 'stream'
      ? 'transient' : 'invalid'
  }
  return method === 'POST' ? 'transient' : 'invalid'
}

function refusalReason(status: number, errorText: string | null): string | null {
  if (status !== 409 || errorText === null) return null
  const body: unknown = JSON.parse(errorText)
  return isRecord(body) && isRecord(body.error) && body.error.code === 'API002'
    && isRecord(body.error.details) && body.error.details.reason === 'read_budget_exceeded'
    ? 'read_budget_exceeded' : null
}

export async function exchangeReview(scope: ReviewScope, signal: AbortSignal, command?: { key: string; operation: object },
  settings?: JudgeSettings | null) {
  const { namespace, run, marker, expire } = scope
  if (!allowedBrowserOrigin(window.location.origin) || !validRunEventsScope(namespace, run)) throw new Error()
  if (marker !== csrfToken()) { expire(); throw new Error() }
  const operation = command?.operation
  const action = isRecord(operation) && typeof operation.action === 'string' ? operation.action : undefined
  const mayJudge = isRecord(operation) && operation.action === 'assess' && readAuthMode() === 'local'
    && (operation.judge === true || (operation.judge !== false && settings?.enabled && operation.judge_revision === settings.revision
      && settings.destination !== null && personalJudgeDestinations.has(settings.destination)))
  const budget = runBudget(signal, mayJudge ? 40000 : command ? 17000 : 6500)
  const method = command ? 'POST' : 'GET'
  const state = { denied: false, expired: false }
  const expireOnce = () => {
    if (!state.expired && !signal.aborted) {
      state.expired = true
      expire()
    }
  }
  const exchange: Exchange = { requestId: null, errorText: null, session: { marker, expire: expireOnce, signal } }
  try {
    const response = await readResponse(async () => {
      const received = await window.fetch(`/console/api/v1/namespaces/${namespace}/runs/${run}/review`, {
        ...sessionRequest(method),
        ...(command ? { headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': marker }, body: JSON.stringify(command) } : {}),
        signal: budget.signal,
      })
      if (!signal.aborted && marker !== csrfToken()) {
        expireOnce()
        void received.body?.cancel().catch(() => undefined)
        throw new Error()
      }
      if (received.status === 401 && !signal.aborted) {
        expireOnce()
        void received.body?.cancel().catch(() => undefined)
        throw new Error()
      }
      if (received.status === 403 && !signal.aborted) {
        state.denied = true
        scope.onAccessLost()
        void received.body?.cancel().catch(() => undefined)
        throw new Error()
      }
      return received
    }, budget.check, exchange, marker, false, 524288)
    budget.check()
    if (marker !== csrfToken()) { expireOnce(); throw new Error() }
    if (response.status === 403) {
      if (!state.denied && !signal.aborted) scope.onAccessLost()
      throw new ReviewRefusal(403, method, null, action)
    }
    if (response.status !== 200) throw new ReviewRefusal(response.status, method, refusalReason(response.status, exchange.errorText), action)
    const result: unknown = await response.json()
    budget.check()
    if (marker !== csrfToken()) { expireOnce(); throw new Error() }
    if (!isRecord(result) || result.run_id !== run || (command && result.key !== command.key)) throw new Error()
    if (command && result.entry != null) {
      if (!isRecord(result.entry) || result.entry.run_id !== run || result.entry.version_id !== scope.version
        || result.entry.key !== command.key || result.entry.action !== action || !instant(result.entry.at)) {
        throw new Error()
      }
    }
    return result
  } catch (error) {
    if (signal.aborted) throw new RunEventsFailure('cancelled')
    if (!(error instanceof ReviewRefusal)) {
      if (state.expired || exchange.status === 401 || marker !== csrfToken()) {
        expireOnce()
        throw new ReviewRefusal(401, method, null, action)
      }
      if (state.denied || exchange.status === 403) {
        if (!state.denied) scope.onAccessLost()
        throw new ReviewRefusal(403, method, null, action)
      }
      if (exchange.status !== undefined && exchange.status !== 200 && exchange.status !== 409) {
        throw new ReviewRefusal(exchange.status, method, null, action)
      }
      if (error instanceof RunEventsFailure && (error.reason === 'connection' || error.reason === 'stream')) {
        budget.check()
      }
    }
    throw error
  } finally {
    budget.release()
  }
}

import { matrix, plainLabel, profile, type Matrix, type Profile } from './benchmark'
import { validOutcomes } from './reviewOutcomes'
import { judgeSettings, type JudgeSettings } from './judgeSettings'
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
  assessments: (AssessmentView & { task: string; step: string })[]
  comparisons: (ComparisonView & { plain: string; effort: Record<'code' | 'graph' | 'candidate', string | null> })[]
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
  const scored = Number(['supports', 'does_not_support', 'insufficient_evidence'].includes(judgment))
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
function comparison(value: Record<string, unknown>, key: string): Review['comparisons'][number] {
  const score = (arm: string) => {
    const row = rows(value.scores).find(item => isRecord(item) && item.variant === arm)
    if (!isRecord(row)) throw new Error()
    return { version: text(row.version), passed: count(row.passed), minutes: nullable(row.human_minutes),
      price: { totalUsd: nullable(row.usd_estimate), knownUsd: nullable(row.known_usd) } }
  }
  const outcome = (item: unknown) => member(item, ['pass', 'fail', 'incomplete'])
  const variants = { code: score('code'), graph: score('graph'), candidate: score('candidate') }
  return { suite: 'Recorded outputs · Model unverified · ' + key, criterion: text(value.checker), total: rows(value.cases).length,
    decision: 'Manual release · ' + text(value.state) + ' · ' + text(value.reason).replaceAll('_', ' ')
      + (value.recommendation ? ' · Review ' + text(value.recommendation) : ''),
    variants, plain: plainLabel(text(value.checker)), effort: { code: variants.code.minutes, graph: variants.graph.minutes, candidate: variants.candidate.minutes },
    cases: rows(value.cases).map(item => {
      if (!isRecord(item)) throw new Error()
      return { id: text(item.case_id) + ' · ' + String(count(item.repeat)), evidence: 'Recording ' + String(count(item.repeat)), code: outcome(item.code), graph: outcome(item.graph),
        candidate: outcome(item.candidate), change: member(item.change, ['fixed', 'regressed', 'still_passing', 'still_failing', 'unpaired']) }
    }) }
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
  const expires = value.evidence_expires_at === null ? null : Date.parse(value.evidence_expires_at)
  if (expires !== null && expires <= Date.now()) throw new Error()
  const sample = runs(value.sample)
  if (!sample.includes(scope.run)) throw new Error()
  const assessments: Review['assessments'] = []
  const comparisons: Review['comparisons'] = []
  const unscored: Review['unscored'] = []
  const changes: string[] = []
  const matrices: Matrix[] = []
  const running: string[] = []
  const finished: Review['finished'] = []
  const handoffs: string[] = []
  for (const entry of rows(value.entries)) {
    if (!isRecord(entry) || entry.run_id !== scope.run || entry.version_id !== scope.version || !instant(entry.at)) throw new Error()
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
      const report = matrix(entry.matrix, entry.key)
      matrices.push(report)
      if (report.state === 'running') running.push(report.key)
    }
    if (entry.assessment) assessments.push(assessment(scope.run, entry.assessment))
    if (isRecord(entry.comparison) && entry.action === 'benchmark') {
      const state = entry.comparison.state
      if (state === 'running') running.push(text(entry.key))
      if (!rows(entry.comparison.scores).length) {
        if (state === 'running' || state === 'cancelled') unscored.push({
          key: text(entry.key), checker: text(entry.comparison.checker), trials: count(entry.comparison.trials), state,
          reason: state === 'running' ? null : member(entry.comparison.reason, ['result_unavailable', 'stopped'] as const),
        })
        continue
      }
      const result = comparison(entry.comparison, text(entry.key))
      comparisons.push(result)
      if (state === 'finished') {
        const gap = Object.values(result.effort).includes(null) ? 'Graph review needs human minutes for every recording and plain check.'
          : Object.values(result.variants).some(arm => arm.price.totalUsd === null) ? 'Graph review needs complete prices.'
          : result.cases.some(row => row.change === 'unpaired' || row.code === 'incomplete') ? 'Graph review needs complete case results.'
          : null
        finished.push({ key: text(entry.key), digest: text(entry.comparison.plan_digest), gap })
      }
    }
  }
  return {
    ...reviewAccess(value), changes, unscored,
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

export class ReviewRefusal extends Error {
  constructor(status: number, method: 'GET' | 'POST') {
    super(status === 422 && method === 'GET' ? 'Review timing unavailable. Ask an operator to check the saved event order for this version.'
      : status === 422 ? 'Invalid review request. Check the case pins, rule, inputs and limits.'
      : status === 409 ? 'Review conflict. Refresh to check for changes before retrying.'
      : status === 404 ? 'Evidence unavailable. Check the selected runs and retention.'
      : status === 403 ? 'Check Operator and transcript access.'
      : 'Service unavailable. Refresh review and retry.')
  }
}

export async function exchangeReview(scope: ReviewScope, signal: AbortSignal, command?: { key: string; operation: object }) {
  const { namespace, run, marker, expire } = scope
  if (!allowedBrowserOrigin(window.location.origin) || !validRunEventsScope(namespace, run)) throw new Error()
  if (marker !== csrfToken()) { expire(); throw new Error() }
  const budget = runBudget(signal, command ? 17000 : 6500)
  const method = command ? 'POST' : 'GET'
  try {
    const response = await readResponse(() => window.fetch(`/console/api/v1/namespaces/${namespace}/runs/${run}/review`, {
      ...sessionRequest(method),
      ...(command ? { headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': marker }, body: JSON.stringify(command) } : {}),
      signal: budget.signal,
    }), budget.check, { requestId: null, errorText: null, session: { marker, expire, signal } }, marker, false, 524288)
    budget.check()
    if (marker !== csrfToken()) { expire(); throw new Error() }
    if (response.status === 403) scope.onAccessLost()
    if (response.status !== 200) throw new ReviewRefusal(response.status, method)
    const result: unknown = await response.json()
    budget.check()
    if (marker !== csrfToken()) { expire(); throw new Error() }
    if (!isRecord(result) || result.run_id !== run || (command && result.key !== command.key)) throw new Error()
    return result
  } finally {
    budget.release()
  }
}

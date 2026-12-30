import { answer, facts, type Answer, type QuoteFacts } from './quoteEvidence'
import { hash, integer } from './candidates'
import { supportTopics, validCritical, validOutcomes, type CriticalPair } from './reviewOutcomes'
import { exactMatch, hasExactKeys, instant, isRecord, namespacePattern, prefixedId } from './runEvents'

export type Action = 'propose' | 'confirm' | 'start' | 'stop' | 'reject' | 'release' | 'rollback'
type Target = { version: string; number: number; deployment_digest: string; prompt_digest: string; contract_digest: string }
type Topic = { topic: string }
type Example = { id: string; expected: Topic; params: { message: string }; rule: string }
type Cost = { completeness: string; usd_estimate: string | null; pricing_status: string }
export type Observation = {
  run_id: string | null; attempts: string[]; outcome: string; output: Topic | Answer | null; evidence?: QuoteFacts; events: number
  summary_id: string | null; session_id: string | null; evidence_digest: string | null; model: string | null; cost: Cost | null
}
type Plan = {
  id: string; candidate: { number: number; candidate_id: string }; baseline: Target; trial: Target
  namespace: string; namespace_id: string; graph_id: string; revision: number; max_runs: number; suite: { name: string; cases: Example[] }
  outcomes?: string[]; critical?: CriticalPair[]
  rules: { check: string; repeats: number; seconds: number; require_price: boolean }; expires_at: string
}
type Pair = { case_id: string; repeat: number; baseline: Observation; candidate: Observation; change: string }
type Scores = {
  baseline: number; candidate: number; baseline_paired: number; candidate_paired: number
  fixed: number; regressions: number; planned: number; complete: number; baseline_cost: Cost; candidate_cost: Cost
}
type Receipt = { action: Action; plan_id: string; actor_id: string; reason: string | null; at: string }
export type Report = {
  plan: Plan; state: string; blockers: string[]; eligible: boolean; actions: Action[]; history: Receipt[]
  experiment_decision?: string; pairs: Pair[]; scores: Scores; report_digest: string
}
type Item = {
  plan_id: string; candidate_id: string; plan_digest: string; number: number; revision: number; state: string
  operator_action: 'start' | 'stop' | null
}
type Rollback = { plan_id: string; plan_digest: string; can_rollback: boolean; previous_number: number; previous_version: string }
export type Evaluations = {
  selected: string; selected_number: number; revision: number; available: boolean; can_propose: boolean; can_read: boolean
  rollback: Rollback | null; items: Item[]; report: Report | null
}

export function stagingRoot(namespace: string, graph: string) {
  if (!exactMatch(namespacePattern, namespace) || !exactMatch(namespacePattern, graph)) throw new Error()
  return '/console/api/v1/namespaces/' + encodeURIComponent(namespace) + '/graphs/' + encodeURIComponent(graph) + '/'
}

const key = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/u
const states = ['proposed', 'confirmed', 'running', 'stopping', 'finished', 'rejected', 'released', 'rolled_back']
const operations = ['confirm', 'start', 'stop', 'release', 'reject']
const quoteCheck = 'support_topic.quote.v1'
function member(value: unknown, choices: string[]) {
  return typeof value === 'string' && choices.includes(value)
}
function label(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(key, value)
}
function target(value: unknown): value is Target {
  return isRecord(value) && integer(value.number) && prefixedId(value.version, 'gv_')
    && hash(value.deployment_digest) && hash(value.prompt_digest) && hash(value.contract_digest)
}
function topic(value: unknown, outcomes: string[]) {
  return isRecord(value) && Object.keys(value).length === 1 && member(value.topic, outcomes)
}
function example(value: unknown, outcomes: string[]): value is Example {
  return isRecord(value) && label(value.id) && topic(value.expected, outcomes) && typeof value.rule === 'string' && value.rule.length <= 512
    && isRecord(value.params) && typeof value.params.message === 'string' && value.params.message.length <= 1024
}
function cost(value: unknown) {
  return isRecord(value) && member(value.completeness, ['complete', 'partial', 'unavailable'])
    && member(value.pricing_status, ['estimated', 'partially_priced', 'not_billable', 'unpriced'])
    && (value.usd_estimate === null || (typeof value.usd_estimate === 'string' && exactMatch(/^[0-9.]{1,64}$/u, value.usd_estimate)))
}

function validOutput(value: Record<string, unknown>, outcomes: string[], pinned: Target | undefined, message?: string) {
  if (!pinned || value.output === null) return !('evidence' in value) && (value.output === null || topic(value.output, outcomes))
  if (!answer(value.output) || !facts(value.evidence, value.output) || value.evidence.message !== message) return false
  if (value.evidence.proof.prompt_digest !== pinned.prompt_digest
    || value.evidence.proof.execution_contract !== pinned.contract_digest) return false
  if (!value.run_id || !value.summary_id || !value.session_id || !value.evidence_digest) return false
  return Array.isArray(value.attempts) && value.attempts.length === 1
}

function observation(value: unknown, outcomes: string[], pinned: Target | undefined, message?: string): value is Observation {
  if (!isRecord(value) || !label(value.outcome) || !validOutput(value, outcomes, pinned, message)) return false
  return integer(value.events, 0)
    && (value.run_id === null || prefixedId(value.run_id, 'run_')) && (value.cost === null || cost(value.cost))
    && Array.isArray(value.attempts) && value.attempts.length <= 2 && value.attempts.every(item => prefixedId(item, 'att_'))
    && (value.model === null || typeof value.model === 'string') && (value.evidence_digest === null || hash(value.evidence_digest))
    && [value.summary_id, value.session_id].every(item => item === null || prefixedId(item))
    && (member(value.outcome, ['pass', 'fail']) === (value.output !== null))
}
export function receipt(value: unknown): value is Receipt {
  return isRecord(value) && value.environment === 'recorded_staging' && prefixedId(value.actor_id) && prefixedId(value.plan_id, 'ev_')
    && hash(value.plan_digest) && member(value.action, [...operations, 'propose', 'rollback']) && instant(value.at)
    && (value.reason === null || (typeof value.reason === 'string' && value.reason.length <= 512))
}

function validDecisions(value: Record<string, unknown>, planId: string) {
  if (typeof value.eligible !== 'boolean' || !Array.isArray(value.actions) || value.actions.length > 4
    || !value.actions.every(action => member(action, operations))) return false
  if (!Array.isArray(value.history) || value.history.length > 7
    || !value.history.every(item => receipt(item) && item.plan_id === planId)) return false
  return Array.isArray(value.blockers) && value.blockers.length <= 24 && value.blockers.every(label)
    && value.eligible === (value.blockers.length === 0) && (!value.actions.includes('release') || value.eligible)
}

function validSuite(value: unknown, outcomes: string[]): value is Plan['suite'] {
  return isRecord(value) && label(value.name) && Array.isArray(value.cases)
    && value.cases.length > 0 && value.cases.length <= 4 && value.cases.every(item => example(item, outcomes))
}

function validRules(value: unknown): value is Plan['rules'] {
  return isRecord(value) && hasExactKeys(value, ['check', 'repeats', 'seconds', 'require_price'])
    && member(value.check, ['support_topic.exact.v1', quoteCheck, 'review.exact.v1'])
    && integer(value.repeats) && value.repeats <= 2 && integer(value.seconds, 10) && value.seconds <= 600 && typeof value.require_price === 'boolean'
}

function validScores(scores: Record<string, unknown>, pairCount: number) {
  return scores.planned === pairCount && cost(scores.baseline_cost) && cost(scores.candidate_cost)
    && [scores.complete, scores.baseline, scores.candidate, scores.baseline_paired, scores.candidate_paired,
      scores.fixed, scores.regressions].every(count => integer(count, 0) && count <= pairCount)
}

function report(value: unknown, namespace: string, graph: string, planId: string): value is Report {
  if (!isRecord(value) || !isRecord(value.plan) || !isRecord(value.scores) || !hash(value.report_digest)
    || !member(value.state, states) || !validDecisions(value, planId)) return false
  const { plan, scores, pairs } = value
  if (plan.environment !== 'recorded_staging' || plan.namespace !== namespace || plan.id !== planId || !integer(plan.revision)
    || !target(plan.baseline) || !target(plan.trial) || !instant(plan.expires_at)) return false
  if (!isRecord(plan.candidate) || !integer(plan.candidate.number) || !prefixedId(plan.candidate.candidate_id, 'rc_')
    || !prefixedId(plan.namespace_id) || !prefixedId(plan.graph_id)
    || plan.candidate.graph !== graph || !validRules(plan.rules)) return false

  let outcomes = supportTopics
  if (plan.rules.check === 'review.exact.v1') {
    if (!validOutcomes(plan.outcomes) || ('critical' in plan && !validCritical(plan.critical, plan.outcomes))) return false
    outcomes = plan.outcomes
  } else if ('outcomes' in plan || 'critical' in plan) return false
  if (!validSuite(plan.suite, outcomes)) return false

  const cases = plan.suite.cases
  const quoted = plan.rules.check === quoteCheck
  const { baseline, trial } = plan
  if (!Array.isArray(pairs) || pairs.length !== cases.length * plan.rules.repeats || plan.max_runs !== 2 * pairs.length) return false
  return pairs.every((pair: unknown, index) => {
    if (!isRecord(pair)) return false
    const expected = cases[index % cases.length]
    return pair.case_id === expected?.id && pair.repeat === 1 + Math.floor(index / cases.length)
      && observation(pair.baseline, outcomes, quoted ? baseline : undefined, expected?.params.message)
      && observation(pair.candidate, outcomes, quoted ? trial : undefined, expected?.params.message)
      && member(pair.change, ['fixed', 'regressed', 'still_passing', 'still_failing', 'incomplete'])
  }) && validScores(scores, pairs.length)
}

function validRollback(value: unknown) {
  return value === null || (isRecord(value) && prefixedId(value.plan_id, 'ev_') && hash(value.plan_digest)
    && prefixedId(value.previous_version, 'gv_') && integer(value.previous_number) && typeof value.can_rollback === 'boolean')
}

function validOperatorAction(item: Record<string, unknown>, listing: Record<string, unknown>) {
  return item.operator_action === null
    || (item.operator_action === 'start' && item.state === 'confirmed'
      && item.revision === listing.revision && listing.available === true)
    || (item.operator_action === 'stop' && item.state === 'running')
}

function validPlanList(listing: Record<string, unknown>) {
  if (!Array.isArray(listing.items) || listing.items.length > 32 || !validRollback(listing.rollback)) return false
  const seen = new Set<string>()
  for (const item of listing.items) {
    if (!isRecord(item) || !prefixedId(item.plan_id, 'ev_') || seen.has(item.plan_id) || !hash(item.plan_digest)
      || !integer(item.number) || !integer(item.revision) || !prefixedId(item.candidate_id, 'rc_')
      || !member(item.state, states) || !validOperatorAction(item, listing)) return false
    seen.add(item.plan_id)
  }
  return true
}

export function checked(value: unknown, namespace: string, graph: string, plan?: string): value is Evaluations {
  if (!isRecord(value) || value.environment !== 'recorded_staging' || !integer(value.revision)
    || !prefixedId(value.selected, 'gv_') || !integer(value.selected_number) || typeof value.available !== 'boolean'
    || typeof value.can_propose !== 'boolean' || typeof value.can_read !== 'boolean' || (value.can_propose && !value.can_read)) return false
  if (!validPlanList(value)) return false
  return plan ? value.can_read && report(value.report, namespace, graph, plan) : value.report === null
}

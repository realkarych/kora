import { answer, facts, type Answer, type QuoteFacts } from './quoteEvidence'
import { hash, id, integer } from './candidates'
import { exactMatch, instant, isRecord } from './runEvents'

export type Action = 'propose' | 'confirm' | 'start' | 'stop' | 'reject' | 'release' | 'rollback'
type Target = { version: string; number: number; deployment_digest: string; prompt_digest: string; contract_digest: string }
type Topic = { topic: 'delivery' | 'billing' | 'other' }
type Example = { id: string; expected: Topic; params: { message: string }; rule: string }
type Cost = { completeness: string; usd_estimate: string | null; pricing_status: string }
export type Observation = {
  run_id: string | null; attempts: string[]; outcome: string; output: Topic | Answer | null; evidence?: QuoteFacts; events: number
  summary_id: string | null; session_id: string | null; evidence_digest: string | null; model: string | null; cost: Cost | null
}
type Plan = {
  id: string; candidate: { number: number; candidate_id: string }; baseline: Target; trial: Target
  namespace: string; revision: number; max_runs: number; suite: { name: string; cases: Example[] }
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

const key = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/u
const states = ['proposed', 'confirmed', 'running', 'stopping', 'finished', 'rejected', 'released', 'rolled_back']
const operations = ['confirm', 'start', 'stop', 'release', 'reject']
function member(value: unknown, choices: string[]) {
  return typeof value === 'string' && choices.includes(value)
}
function identifier(value: unknown, prefix = ''): value is string {
  return typeof value === 'string' && value.startsWith(prefix) && exactMatch(id, value.slice(prefix.length))
}
function label(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(key, value)
}
function target(value: unknown): value is Target {
  return isRecord(value) && integer(value.number) && identifier(value.version, 'gv_')
    && hash(value.deployment_digest) && hash(value.prompt_digest) && hash(value.contract_digest)
}
function topic(value: unknown) {
  return isRecord(value) && Object.keys(value).length === 1 && member(value.topic, ['billing', 'delivery', 'other'])
}
function example(value: unknown): value is Example {
  return isRecord(value) && label(value.id) && topic(value.expected) && typeof value.rule === 'string' && value.rule.length <= 512
    && isRecord(value.params) && typeof value.params.message === 'string' && value.params.message.length <= 1024
}
function cost(value: unknown) {
  return isRecord(value) && member(value.completeness, ['complete', 'partial', 'unavailable'])
    && member(value.pricing_status, ['estimated', 'partially_priced', 'not_billable', 'unpriced'])
    && (value.usd_estimate === null || (typeof value.usd_estimate === 'string' && exactMatch(/^[0-9.]{1,64}$/u, value.usd_estimate)))
}
function observation(value: unknown, pinned: Target | undefined, message?: string): value is Observation {
  if (!isRecord(value) || !label(value.outcome)) return false
  if (pinned && value.output !== null) {
    if (!answer(value.output) || !facts(value.evidence, value.output) || value.evidence.message !== message
      || value.evidence.proof.prompt_digest !== pinned.prompt_digest || value.evidence.proof.execution_contract !== pinned.contract_digest
      || !value.run_id || !value.summary_id || !value.session_id || !value.evidence_digest
      || !Array.isArray(value.attempts) || value.attempts.length !== 1) return false
  } else if ('evidence' in value || (value.output !== null && !topic(value.output))) return false
  return integer(value.events, 0)
    && (value.run_id === null || identifier(value.run_id, 'run_')) && (value.cost === null || cost(value.cost))
    && Array.isArray(value.attempts) && value.attempts.length <= 2 && value.attempts.every(item => identifier(item, 'att_'))
    && (value.model === null || typeof value.model === 'string') && (value.evidence_digest === null || hash(value.evidence_digest))
    && [value.summary_id, value.session_id].every(item => item === null || identifier(item))
    && (member(value.outcome, ['pass', 'fail']) === (value.output !== null))
}
export function receipt(value: unknown): value is Receipt {
  return isRecord(value) && value.environment === 'recorded_staging' && identifier(value.actor_id) && identifier(value.plan_id, 'ev_')
    && hash(value.plan_digest) && member(value.action, [...operations, 'propose', 'rollback']) && instant(value.at)
    && (value.reason === null || (typeof value.reason === 'string' && value.reason.length <= 512))
}
function report(value: unknown, namespace: string, planId: string): value is Report {
  if (!isRecord(value) || !isRecord(value.plan) || !isRecord(value.scores) || !hash(value.report_digest) || !member(value.state, states)
    || typeof value.eligible !== 'boolean' || !Array.isArray(value.actions) || value.actions.length > 4
    || !value.actions.every(action => member(action, operations)) || !Array.isArray(value.history) || value.history.length > 7
    || !value.history.every(item => receipt(item) && item.plan_id === planId)
    || !Array.isArray(value.blockers) || value.blockers.length > 24 || !value.blockers.every(label)
    || value.eligible !== (value.blockers.length === 0) || (value.actions.includes('release') && !value.eligible)) return false
  const { plan, scores, pairs } = value
  if (plan.environment !== 'recorded_staging' || plan.namespace !== namespace || plan.id !== planId || !integer(plan.revision)
    || !target(plan.baseline) || !target(plan.trial) || !instant(plan.expires_at) || !isRecord(plan.candidate)
    || !integer(plan.candidate.number) || !identifier(plan.candidate.candidate_id, 'rc_') || plan.candidate.graph !== 'support_topic'
    || !isRecord(plan.suite) || !label(plan.suite.name) || !Array.isArray(plan.suite.cases)
    || !plan.suite.cases.every(example) || !plan.suite.cases.length || plan.suite.cases.length > 4
    || !isRecord(plan.rules) || !member(plan.rules.check, ['support_topic.exact.v1', 'support_topic.quote.v1']) || !integer(plan.rules.repeats) || plan.rules.repeats > 2
    || !integer(plan.rules.seconds) || typeof plan.rules.require_price !== 'boolean') return false
  const cases = plan.suite.cases
  const quoted = plan.rules.check === 'support_topic.quote.v1'
  const { baseline, trial } = plan
  return Array.isArray(pairs) && pairs.length === cases.length * plan.rules.repeats && plan.max_runs === 2 * pairs.length
    && pairs.every((pair: unknown, index) => isRecord(pair) && pair.case_id === cases[index % cases.length]?.id
      && pair.repeat === 1 + Math.floor(index / cases.length)
      && observation(pair.baseline, quoted ? baseline : undefined, cases[index % cases.length]?.params.message)
      && observation(pair.candidate, quoted ? trial : undefined, cases[index % cases.length]?.params.message)
      && member(pair.change, ['fixed', 'regressed', 'still_passing', 'still_failing', 'incomplete']))
    && scores.planned === pairs.length && cost(scores.baseline_cost) && cost(scores.candidate_cost)
    && [scores.complete, scores.baseline, scores.candidate, scores.baseline_paired, scores.candidate_paired,
      scores.fixed, scores.regressions].every(count => integer(count, 0) && count <= pairs.length)
}

export function checked(value: unknown, namespace: string, plan?: string): value is Evaluations {
  if (!isRecord(value) || value.environment !== 'recorded_staging' || !integer(value.revision)
    || !identifier(value.selected, 'gv_') || !integer(value.selected_number) || typeof value.available !== 'boolean'
    || typeof value.can_propose !== 'boolean' || typeof value.can_read !== 'boolean' || (value.can_propose && !value.can_read)
    || !Array.isArray(value.items) || value.items.length > 32) return false
  const rollback = value.rollback
  if (rollback !== null && (!isRecord(rollback) || !identifier(rollback.plan_id, 'ev_') || !hash(rollback.plan_digest)
    || !identifier(rollback.previous_version, 'gv_') || !integer(rollback.previous_number) || typeof rollback.can_rollback !== 'boolean')) return false
  const seen = new Set<string>()
  for (const item of value.items) {
    if (!isRecord(item) || !identifier(item.plan_id, 'ev_') || seen.has(item.plan_id) || !hash(item.plan_digest)
      || !integer(item.number) || !integer(item.revision) || !identifier(item.candidate_id, 'rc_') || !member(item.state, states)) return false
    if (item.operator_action !== null && !(item.operator_action === 'start' && item.state === 'confirmed'
      && item.revision === value.revision && value.available) && !(item.operator_action === 'stop' && item.state === 'running')) return false
    seen.add(item.plan_id)
  }
  return plan ? value.can_read && report(value.report, namespace, plan) : value.report === null
}

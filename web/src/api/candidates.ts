import { exactMatch, hasExactKeys, instant, isRecord } from './runEvents'

type Trial = { candidate_id: string; author_id: string; created_at: string; number: number; registered_revision: number; deployment_digest: string }
export type Status = {
  graph_id: string; namespace_id: string
  mode: 'unprotected' | 'locked' | 'protected'; can_stage: boolean; decision_maker: boolean; revision: number; default_version: string
  suite_digest: string | null; rules_digest: string | null; candidates: Trial[]
}

export const id = /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/u
const digest = /^[a-f0-9]{64}$/u

const trialKeys = ['candidate_id', 'graph', 'number', 'registered_revision', 'author_id', 'created_at', 'ir_digest',
  'execution_contract_digest', 'deployment_digest', 'source_digest']
const statusKeys = ['namespace_id', 'graph_id', 'graph', 'default_version', 'revision', 'mode', 'suite_digest',
  'rules_digest', 'can_stage', 'decision_maker', 'candidates']

export function integer(value: unknown, minimum = 1): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= minimum && value <= 2147483647
}

export function hash(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(digest, value)
}

export function trial(value: unknown, graph: string, revision: number): value is Trial {
  return isRecord(value) && hasExactKeys(value, trialKeys) && value.graph === graph
    && typeof value.candidate_id === 'string' && value.candidate_id.startsWith('rc_') && exactMatch(id, value.candidate_id.slice(3))
    && typeof value.author_id === 'string' && exactMatch(id, value.author_id)
    && integer(value.number) && integer(value.registered_revision) && value.registered_revision <= revision
    && instant(value.created_at) && hash(value.deployment_digest) && hash(value.ir_digest)
    && hash(value.execution_contract_digest) && (value.source_digest === null || hash(value.source_digest))
}

export function valid(value: unknown, graph: string): value is Status {
  if (!isRecord(value) || !hasExactKeys(value, statusKeys) || value.graph !== graph
    || typeof value.can_stage !== 'boolean' || typeof value.decision_maker !== 'boolean'
    || typeof value.graph_id !== 'string' || !exactMatch(id, value.graph_id)
    || typeof value.namespace_id !== 'string' || !exactMatch(id, value.namespace_id)
    || typeof value.default_version !== 'string' || !value.default_version.startsWith('gv_') || !exactMatch(id, value.default_version.slice(3))
    || !integer(value.revision, value.mode === 'unprotected' ? 0 : 1)
    || (value.mode !== 'protected' && value.mode !== 'unprotected' && value.mode !== 'locked')
    || (value.can_stage && value.mode !== 'protected') || (value.decision_maker && !value.can_stage)
    || ![value.suite_digest, value.rules_digest].every(item => value.mode === 'unprotected' ? item === null : hash(item))
    || !Array.isArray(value.candidates) || value.candidates.length > 32) return false
  const seen = new Set<string>()
  let previous = Infinity
  for (const row of value.candidates) {
    if (!trial(row, graph, value.revision) || row.number >= previous || seen.has(row.candidate_id)) return false
    seen.add(row.candidate_id)
    previous = row.number
  }
  return true
}

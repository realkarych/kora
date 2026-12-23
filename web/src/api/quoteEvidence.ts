import { hash, id } from './candidates'
import { exactMatch, hasExactKeys, isRecord } from './runEvents'

const digests = ['report_digest', 'receipt_digest', 'report_contract', 'receipt_contract', 'execution_contract', 'prompt_digest'] as const
const fields = ['report_id', 'receipt_id', ...digests] as const
export type Proof = Record<typeof fields[number], string>
export type QuoteFacts = {
  matched: boolean; positions: number[]; message: string; proof: Proof
  source: '$params.message'; quote: 'classify.summary.quote'; source_digest: string
}
export type Answer = { topic: 'billing' | 'delivery' | 'other'; quote: string }

export function proof(value: unknown): value is Proof {
  return isRecord(value) && hasExactKeys(value, [...fields]) && digests.every(key => hash(value[key]))
    && typeof value.report_id === 'string' && exactMatch(id, value.report_id)
    && typeof value.receipt_id === 'string' && exactMatch(id, value.receipt_id) && value.receipt_id !== value.report_id
}

export function answer(value: unknown): value is Answer {
  return isRecord(value) && hasExactKeys(value, ['topic', 'quote']) && typeof value.topic === 'string'
    && ['billing', 'delivery', 'other'].includes(value.topic) && typeof value.quote === 'string'
    && Array.from(value.quote).length <= 160 && Array.from(value.quote).some(character =>
      !/\p{White_Space}/u.test(character) && (character.charCodeAt(0) < 28 || character.charCodeAt(0) > 31))
}

export function facts(value: unknown, output: Answer, binding?: Proof): value is QuoteFacts {
  if (!isRecord(value) || !hasExactKeys(value, ['matched', 'positions', 'message', 'source', 'quote', 'source_digest', 'proof'])
    || value.source !== '$params.message' || value.quote !== 'classify.summary.quote' || !hash(value.source_digest)
    || !proof(value.proof) || !Array.isArray(value.positions) || typeof value.message !== 'string'
    || !value.message || Array.from(value.message).length > 65536) return false
  const saved = value.proof
  if (binding && (!value.matched || fields.some(key => saved[key] !== binding[key]))) return false
  const index = value.message.indexOf(output.quote)
  if (index < 0) return value.matched === false && value.positions.length === 0
  const start = Array.from(value.message.slice(0, index)).length
  return value.matched === true && value.positions.length === 2 && value.positions[0] === start
    && value.positions[1] === start + Array.from(output.quote).length
}

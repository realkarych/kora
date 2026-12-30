import { exactMatch, hasExactKeys, isRecord } from './runEvents'

export type CriticalPair = { expected: string; observed: string }
export const supportTopics = ['billing', 'delivery', 'other']
export const supportCritical = [{ expected: 'billing', observed: 'other' }]

function reference(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/u, value)
    && !/(?:^|[._-])(?:gh[pousr]_|github_pat_|sk[-_]|xox[a-z0-9]+[-_]|AKIA|ASIA|eyJ|glpat[-_]|bearer[._-])/iu.test(value)
}

export function validOutcomes(value: unknown): value is string[] {
  return Array.isArray(value) && value.length >= 1 && value.length <= 32
    && value.every(reference) && new Set(value).size === value.length
}

export function validCritical(value: unknown, outcomes: string[]): value is CriticalPair[] {
  if (!Array.isArray(value) || !value.length || value.length > 32) return false
  const pairs = new Set<string>()
  for (const pair of value) {
    if (!isRecord(pair) || !hasExactKeys(pair, ['expected', 'observed'])) return false
    const { expected, observed } = pair
    if (typeof expected !== 'string' || typeof observed !== 'string' || expected === observed
      || !outcomes.includes(expected) || !outcomes.includes(observed)) return false
    pairs.add(expected + ':' + observed)
  }
  return pairs.size === value.length && (!outcomes.includes('billing') || !outcomes.includes('other') || pairs.has('billing:other'))
}

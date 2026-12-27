export type TaskWaitView = {
  task: string
  step: string
  reason: keyof typeof waits
  waitingMinutes: number | null
  cause: string
  evidence: readonly { source: string; observation: string }[]
  limitation: string
  owner: string | null
  nextStep: string
}

export type ProcessScope = {
  version: string
  period: string
  tasks: number | null
  runs: number
}

export type ProcessTimingView = ProcessScope & {
  elapsedMinutes: number | null
  parallelMinutes: number | null
  branchWorkMinutes: number | null
  humanMinutes: number | null
  intervals: readonly {
    path: string
    kind: 'node' | 'transition'
    activity: 'work' | keyof typeof waits
    startMinute: number | null
    minutes: number | null
  }[]
}

export type Price = { totalUsd: string } | { totalUsd: null; knownUsd: string | null }

type Check = 'pass' | 'fail' | 'incomplete' | 'error' | 'unavailable' | 'not_applicable'
type Judgment = {
  judgment: 'supports' | 'does_not_support' | 'insufficient_evidence'
  explanation: string | null
  source: string | null
} | {
  judgment: 'not_selected' | 'not_applicable' | 'unavailable' | 'error'
  explanation: null
  source: null
}

export type AssessmentView = Judgment & {
  run: string
  question: string
  checker: string
  check: Check
  finding: string
  rubric: string
  model: string | null
  required: boolean
  needs_human_review: boolean
  price: Price
  sample: string
  coverage: { eligible: number; selected: number; scored: number; unknown: number; notSelected: number }
}

type Arm = 'code' | 'graph' | 'candidate'
type Outcome = 'pass' | 'fail' | 'correct_abstention' | 'escalated' | 'incomplete' | 'not_run'

export type ComparisonView = {
  suite: string
  criterion: string
  total: number
  decision: string
  variants: Record<Arm, { version: string; passed: number | null; price: Price }>
  cases: readonly (Record<Arm, Outcome> & {
    id: string
    change: 'fixed' | 'regressed' | 'still_failing' | 'still_passing' | 'unpaired'
    evidence: string
  })[]
}

export type RecurringCauseView = ProcessScope & {
  step: string
  attempts: number
  eligibleTasks: number | null
  cause: string
  status: 'hypothesis' | 'confirmed' | 'rejected'
  impact: string
  gaps: string
  example: string
  counterexample: string | null
  proposedCheck: string
}

export function minutes(value: number | null) {
  return value === null || !Number.isFinite(value) || value < 0 ? 'Unknown' : String(value) + ' min'
}

export const waits = {
  queue: 'Worker queue', ci: 'CI', review: 'Review', next_step: 'Next step', unknown: 'Unknown reason',
}

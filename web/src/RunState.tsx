import Icon from './Icon'
import type { AdmissionWaitReason } from './api/generated/run-events'
import type { ReactNode } from 'react'

type Shape = 'inactive' | 'cancelled' | 'active' | 'person' | 'success' | 'failure' | 'unknown'

const symbols = {
  inactive: 'skip', cancelled: 'cancelled', active: 'run', person: 'wait', success: 'ok', failure: 'error', unknown: 'unknown',
} as const

const states = new Map<string, [Shape, string]>([
  ['created', ['inactive', 'Created']],
  ['pending', ['inactive', 'Pending']],
  ['inactive', ['inactive', 'Inactive']],
  ['skipped', ['inactive', 'Skipped']],
  ['cancelled', ['cancelled', 'Cancelled']],
  ['cancel_requested', ['cancelled', 'Cancellation requested']],
  ['ready', ['active', 'Ready']],
  ['queued', ['active', 'Queued · waiting on system']],
  ['waiting', ['active', 'Waiting · reason unknown']],
  ['started', ['active', 'Started']],
  ['claimed', ['active', 'Claimed']],
  ['submitted', ['active', 'Submitted']],
  ['running', ['active', 'Running']],
  ['finishing', ['active', 'Finishing']],
  ['succeeded', ['success', 'Succeeded']],
  ['failed', ['failure', 'Failed']],
  ['timeout', ['failure', 'Timed out']],
  ['upstream_failed', ['failure', 'Upstream step failed']],
  ['lost', ['failure', 'Lost']],
])

const observations = new Map<string, [Shape, string]>([
  ['attempt.execution_observed', ['unknown', 'Execution observed']],
  ['attempt.execution_unknown', ['unknown', 'Execution state unknown']],
  ['attempt.recovery_required', ['unknown', 'Recovery required']],
  ['attempt.cancelled', ['cancelled', 'Attempt cancelled']],
  ['attempt.succeeded', ['success', 'Attempt succeeded']],
  ['attempt.failed', ['failure', 'Attempt failed']],
  ['attempt.lost', ['failure', 'Attempt lost']],
])

const waitLabels = {
  concurrency_limit: 'Waiting · limit at start',
  execution_recovery: 'Waiting · recovery at start',
} satisfies Record<AdmissionWaitReason, string>

type Props = {
  state: string
  observation?: string
  run?: boolean
  review?: boolean
  waitReason?: AdmissionWaitReason
  attempt?: string
  children?: ReactNode
}

export default function RunState({ state, observation, run, review, waitReason, attempt, children }: Props) {
  const known = observation ? observations.get(observation) : states.get(state)
  const [shape, word] = review && state === 'waiting'
    ? ['person', 'Waiting for review'] as const
    : waitReason && state === 'waiting' ? ['active', waitLabels[waitReason]] as const
    : known ?? ['unknown', 'Unknown state']
  return <strong className="run-state" data-state={known ? observation ?? state : 'unknown'} data-shape={shape}>
    <Icon name={shape === 'active' && state === 'queued' ? 'queue' : symbols[shape]} />
    {!known ? <span>{word} · {children}</span>
      : attempt ? attempt + ' · ' + word.toLowerCase() : run ? 'Run ' + word.toLowerCase() : word}
  </strong>
}

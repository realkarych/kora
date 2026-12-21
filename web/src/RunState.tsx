import type { ReactNode } from 'react'

type Shape = 'inactive' | 'cancelled' | 'active' | 'person' | 'success' | 'failure' | 'unknown'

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

type Props = {
  state: string
  observation?: string
  run?: boolean
  review?: boolean
  attempt?: string
  children?: ReactNode
}

export default function RunState({ state, observation, run, review, attempt, children }: Props) {
  const known = observation ? observations.get(observation) : states.get(state)
  const [shape, word] = review && state === 'waiting'
    ? ['person', 'Waiting for review'] as const
    : known ?? ['unknown', 'Unknown state']
  return <strong className="run-state" data-state={known ? observation ?? state : 'unknown'} data-shape={shape}>
    <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2">
      {shape === 'unknown' && <path d="M8 1.5L14.5 8 8 14.5 1.5 8Z" />}
      {shape === 'success' && <path d="M2 8l4 4 8-9" />}
      {shape === 'failure' && <path d="M3 3l10 10M3 13L13 3" />}
      {shape === 'inactive' && <path d="M2 8h12" />}
      {shape === 'cancelled' && <><circle cx="8" cy="8" r="6" /><path d="M4 4l8 8" /></>}
      {shape === 'active' && <circle cx="8" cy="8" r="4" fill="currentColor" />}
      {shape === 'person' && <circle cx="8" cy="8" r="5" />}
    </svg>
    {!known ? <span>{word} · {children}</span>
      : attempt ? attempt + ' · ' + word.toLowerCase() : run ? 'Run ' + word.toLowerCase() : word}
  </strong>
}

import type { RunEvent } from './api/generated/run-events'
import { isAdmissionWaitReason } from './api/runEvents'

export function waitReason(event?: RunEvent) {
  return event?.kind === 'node.waiting' && isAdmissionWaitReason(event.reason) ? event.reason : undefined
}

export function eventReason(event: RunEvent) {
  return event.reason === 'cancelled' && event.kind.endsWith('.cancelled') ? null : event.reason
}

export function terminal(events: RunEvent[]) {
  for (const event of events) {
    if (event.node_instance_id !== null || event.attempt_id !== null) continue
    const kind = event.kind
    if (kind === 'run.succeeded' || kind === 'run.failed' || kind === 'run.cancelled') return kind
  }
}

export function settlement(event: RunEvent) {
  return [
    'attempt.succeeded', 'attempt.failed', 'attempt.cancelled', 'attempt.lost',
    'node.succeeded', 'node.failed', 'node.cancelled',
  ].includes(event.kind)
}

export function settled(events: RunEvent[], attempt: string) {
  return events.some(event => event.attempt_id === attempt && settlement(event))
}

export function outstanding(events: RunEvent[]) {
  return events.some(event => event.attempt_id !== null && (event.kind.startsWith('attempt.')
    || ['node.queued', 'node.running', 'node.cancel_requested'].includes(event.kind))
    && !settled(events, event.attempt_id))
}

export function reviewRequested(events: RunEvent[], wait: RunEvent) {
  const node = wait.node_instance_id
  if (!node || wait.kind !== 'node.waiting' || wait.attempt_id !== null) return false
  if (terminal(events)) return false
  const request = events.find(event => event.node_instance_id === node && event.kind.startsWith('approval.'))
  return request?.kind === 'approval.requested' && request.attempt_id === null && request.id > wait.id
    && events.find(event => event.node_instance_id === node && event.kind.startsWith('node.')) === wait
}

export function attemptUpdate(events: RunEvent[], queued: RunEvent) {
  if (queued.kind !== 'node.queued' || queued.attempt_id === null) return
  const latest = events.find(event => event.node_instance_id === queued.node_instance_id
    && event.attempt_id === queued.attempt_id)
  if (!latest?.kind.startsWith('attempt.')) return
  if (latest.kind === 'attempt.claimed') return { event: latest, state: 'running', note: 'Attempt claimed' }
  if (latest.kind === 'attempt.retired' || latest.kind === 'attempt.dispatcher_closed') {
    return { event: latest, state: 'finishing', note: 'Attempt closing' }
  }
  return { event: latest, observation: latest.kind }
}

export function runEvent(events: RunEvent[]) {
  return events.find(item => item.node_instance_id === null && item.attempt_id === null && item.kind.startsWith('run.'))
}

export function failureReason(event: RunEvent, events: RunEvent[]) {
  if (event.kind === 'node.waiting') return null
  return eventReason(event) ?? (event.kind === 'node.failed' && event.attempt_id
    ? events.find(item => item.node_instance_id === event.node_instance_id
      && item.attempt_id === event.attempt_id && item.kind === 'attempt.failed')?.reason : null)
}

export function waitTimedOut(event: RunEvent, events: RunEvent[]) {
  if (event.kind !== 'node.failed' || !event.node_instance_id || failureReason(event, events) !== 'command_failed') return false
  const wait = events.find(item => item.node_instance_id === event.node_instance_id && item.kind.startsWith('wait.'))
  return wait?.kind === 'wait.timed_out' && wait.attempt_id === null && wait.id < event.id
}

export type AttemptOutcomeState = 'succeeded' | 'failed' | 'cancelled' | 'lost'

export function attemptOutcome(events: RunEvent[], attempt: string): { state: AttemptOutcomeState; reason: string | null } | null {
  const matches = events.filter(event => event.attempt_id === attempt)
  const attemptEnd = matches.find(event => event.kind.startsWith('attempt.') && settlement(event))
  const end = attemptEnd ?? matches.find(settlement)
  if (!end) return null
  const suffix = end.kind.slice(end.kind.indexOf('.') + 1)
  if (suffix !== 'succeeded' && suffix !== 'failed' && suffix !== 'cancelled' && suffix !== 'lost') return null
  return { state: suffix, reason: attemptEnd ? eventReason(attemptEnd) ?? null : null }
}

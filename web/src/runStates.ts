import type { RunEvent } from './api/generated/run-events'

export function terminal(events: RunEvent[]) {
  return events.some(event => event.node_instance_id === null && event.attempt_id === null
    && ['run.succeeded', 'run.failed', 'run.cancelled'].includes(event.kind))
}

export function settled(events: RunEvent[], attempt: string) {
  return events.some(event => event.attempt_id === attempt && [
    'attempt.succeeded', 'attempt.failed', 'attempt.cancelled', 'attempt.lost',
    'node.succeeded', 'node.failed', 'node.cancelled',
  ].includes(event.kind))
}

export function outstanding(events: RunEvent[]) {
  return events.some(event => event.attempt_id !== null && (event.kind.startsWith('attempt.')
    || ['node.queued', 'node.running', 'node.cancel_requested'].includes(event.kind))
    && !settled(events, event.attempt_id))
}

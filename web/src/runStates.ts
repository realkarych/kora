import type { RunEvent } from './api/generated/run-events'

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

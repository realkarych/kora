import type { RunEvent } from './api/generated/run-events'

const historyLimit = 1000
const finishes = new Set(['attempt.succeeded', 'attempt.failed', 'attempt.cancelled', 'attempt.lost'])
const waitEnds = new Set([
  'node.ready', 'node.queued', 'node.succeeded', 'node.failed', 'node.cancelled', 'node.skipped', 'node.upstream_failed',
  'approval.responded', 'approval.expired', 'approval.invalidated', 'wait.resolved', 'wait.timed_out', 'wait.cancelled',
])

type Interval = { start: number; end: number }

type RecordBase = {
  event: RunEvent
  path?: string | null
  offset: number
  conflict: boolean
}

export type TimingRow = RecordBase & (
  | { kind: 'wait'; wait?: Interval }
  | { kind: 'unlinked' }
  | { kind: 'attempt'; queue?: Interval; execution?: Interval; finish?: RunEvent; claimed: boolean; queued: boolean }
)

function instant(at: string) {
  return at.length === 27
    ? { ms: Date.parse(at.slice(0, 23) + 'Z'), us: Number(at.slice(23, 26)) }
    : { ms: Date.parse(at), us: 0 }
}

export function timingEvidence(events: readonly RunEvent[], complete: boolean) {
  const page = events.slice(0, historyLimit).reverse()
  const partial = !complete || events.length > historyLimit
  const first = page.reduce<RunEvent | undefined>((earliest, event) =>
    !earliest || event.at < earliest.at ? event : earliest, undefined)
  const origin = first ? instant(first.at) : { ms: 0, us: 0 }
  function time(event: RunEvent) {
    const { ms, us } = instant(event.at)
    return ms - origin.ms + (us - origin.us) / 1000
  }
  const interval = (start?: RunEvent, end?: RunEvent) => {
    if (start && end && start.id < end.id && start.at <= end.at) return { start: time(start), end: time(end) }
  }

  const paths = new Map<string, string | null>()
  const attempts = new Map<string, RunEvent[]>()
  const waits = new Map<string, RunEvent>()
  const rows: TimingRow[] = []
  let extent = 0

  function recordWait(event: RunEvent, end?: RunEvent) {
    const wait = interval(event, end)
    rows.push({ kind: 'wait', event, offset: time(event), wait, conflict: !!end && !wait })
  }

  for (const event of page) {
    extent = Math.max(extent, time(event))
    const node = event.node_instance_id
    if (node && event.node_path) {
      const path = paths.get(node)
      paths.set(node, path === undefined || path === event.node_path ? event.node_path : null)
    }
    if (node && event.kind === 'wait.opened' && !event.attempt_id && !waits.has(node)) waits.set(node, event)
    const transition = event.kind.startsWith('node.') && event.kind !== 'node.cancel_requested'
    if (node && (transition || waitEnds.has(event.kind))) {
      const wait = waits.get(node)
      if (wait) {
        recordWait(wait, waitEnds.has(event.kind) ? event : undefined)
        waits.delete(node)
      }
      if (event.kind === 'node.waiting' && !event.attempt_id) waits.set(node, event)
      if (event.kind === 'node.queued' && !event.attempt_id) {
        rows.push({ kind: 'unlinked', event, offset: time(event), conflict: false })
      }
    }
    if (!event.attempt_id || !(event.kind.startsWith('attempt.') || event.kind.startsWith('node.'))) continue
    const key = event.attempt_id + '/' + (node ?? '')
    const history = attempts.get(key) ?? []
    history.push(event)
    attempts.set(key, history)
  }
  for (const wait of waits.values()) recordWait(wait)

  for (const history of attempts.values()) {
    const event = history[0]
    if (!event) continue
    const queues = history.filter(item => item.kind === 'node.queued')
    const claims = history.filter(item => item.kind === 'attempt.claimed')
    const ends = history.filter(item => finishes.has(item.kind))
    const [queued] = queues
    const [claim] = claims
    const [finish] = ends
    const cancelled = !partial && !claim && finish?.kind === 'attempt.cancelled'
    const next = claim ?? finish
    const fromQueue = interval(queued, next)
    const queue = claim || cancelled ? fromQueue : undefined
    const execution = interval(claim, finish)
    const conflict = queues.length > 1 || claims.length > 1 || ends.length > 1
      || !!(queued && next && !fromQueue) || !!(claim && finish && !execution)
    rows.push({
      kind: 'attempt', event, offset: time(event), conflict,
      queued: !!queued, claimed: !!claim, finish: ends.length === 1 ? finish : undefined,
      queue: conflict ? undefined : queue, execution: conflict ? undefined : execution,
    })
  }
  for (const row of rows) {
    const node = row.event.node_instance_id
    row.path = node ? paths.get(node) : row.event.node_path
  }
  rows.sort((a, b) => a.event.id < b.event.id ? -1 : 1)
  return { rows, partial, origin: first?.at, extent, clipped: events.length - page.length }
}

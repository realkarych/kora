import assert from 'node:assert/strict'
import { test } from 'node:test'
import type { RunEvent } from '../../src/api/generated/run-events'
import { timingEvidence } from '../../src/timingEvidence.ts'

function event(sequence: number, kind: string, attempt: string | null, node = 'node_a'): RunEvent {
  return {
    id: 'event_' + String(sequence).padStart(26, '0'), run_id: 'run_a', kind, node_instance_id: node,
    attempt_id: attempt, actor: { kind: 'system', component: 'scheduler' }, node_path: 'compile',
    at: new Date(Date.UTC(2026, 11, 12, 0, 0, sequence)).toISOString().replace('Z', '123Z'),
  }
}

await test('overlapping attempts and retries retain their own evidence and inspection target', () => {
  const original = event(1, 'node.queued', 'first')
  const retry = event(6, 'node.queued', 'retry')
  const page = [
    event(9, 'attempt.succeeded', 'retry'), event(8, 'attempt.succeeded', 'peer', 'node_b'),
    event(7, 'attempt.claimed', 'retry'), retry, event(5, 'attempt.failed', 'first'),
    event(4, 'attempt.claimed', 'peer', 'node_b'), event(3, 'node.queued', 'peer', 'node_b'),
    event(2, 'attempt.claimed', 'first'), original,
  ]

  const { rows, extent } = timingEvidence(Object.freeze(page), true)

  assert.equal(extent, 8000)
  assert.equal(rows.length, 3)
  assert.equal(rows[0]?.event, original)
  assert.equal(rows[2]?.event, retry)
  assert.deepEqual(rows.map(row => row.kind === 'attempt' && [row.queue, row.execution, row.finish?.kind]), [
    [{ start: 0, end: 1000 }, { start: 1000, end: 4000 }, 'attempt.failed'],
    [{ start: 2000, end: 3000 }, { start: 3000, end: 7000 }, 'attempt.succeeded'],
    [{ start: 5000, end: 6000 }, { start: 6000, end: 8000 }, 'attempt.succeeded'],
  ])
})

await test('a recorded wait ends only at a matching transition and stays separate from queue time', () => {
  const waiting = { ...event(1, 'node.waiting', null), reason: 'execution_recovery' } as const
  const other = event(3, 'node.waiting', null, 'node_b')
  const page = [
    event(6, 'attempt.claimed', 'first'), event(5, 'node.queued', 'first'), event(4, 'node.ready', null),
    other, event(2, 'node.ready', null, 'node_b'), waiting,
  ]

  const { rows, partial } = timingEvidence(page, false)

  assert(partial)
  assert.equal(rows[0]?.event, waiting)
  assert.deepEqual(rows[0].kind === 'wait' && rows[0].wait, { start: 0, end: 3000 })
  assert.equal(rows[1]?.event, other)
  assert.equal(rows[1].kind === 'wait' && rows[1].wait, undefined)
  assert.deepEqual(rows[2]?.kind === 'attempt' && rows[2].queue, { start: 4000, end: 5000 })
  assert.equal(rows[2]?.kind === 'attempt' && rows[2].execution, undefined)
})

await test('only a complete history can time a queue ending at unclaimed cancellation', () => {
  const page = [event(3, 'attempt.cancelled', 'a'), event(2, 'node.cancel_requested', 'a'), event(1, 'node.queued', 'a')]

  const [complete] = timingEvidence(page, true).rows
  const [partial] = timingEvidence(page, false).rows

  assert(complete?.kind === 'attempt' && partial?.kind === 'attempt')
  assert.deepEqual(complete.queue, { start: 0, end: 2000 })
  assert.equal(partial.queue, undefined)
  assert.equal(complete.execution, undefined)
})

await test('unlinked queues, foreign claims and logical step outcomes cannot fill missing boundaries', () => {
  const page = [
    event(4, 'node.cancelled', 'a', 'node_b'), event(3, 'attempt.claimed', 'a', 'node_b'),
    event(2, 'node.queued', 'a'), event(1, 'node.queued', null, 'node_b'),
  ]

  const { rows } = timingEvidence(page, true)

  assert.equal(rows[0]?.kind, 'unlinked')
  assert.equal(rows.length, 3)
  assert(rows.every(row => row.kind !== 'attempt' || (!row.queue && !row.execution)))
})

await test('inverted event order, submillisecond clock reversals and duplicate claims are conflicts', () => {
  const queued = event(1, 'node.queued', 'a')
  const claim = event(2, 'attempt.claimed', 'a')
  const earlier = { ...claim, at: queued.at.replace('123Z', '122Z') }

  const conflicts = [
    [earlier, queued], [event(3, 'node.queued', 'a'), claim], [event(3, 'attempt.claimed', 'a'), claim, queued],
  ].map(page => timingEvidence(page, true).rows[0])

  assert(conflicts.every(row => row?.kind === 'attempt' && row.conflict && !row.queue && !row.execution))
})

await test('zero duration is measurable and oversized input stays partial and bounded', () => {
  const queued = event(1, 'node.queued', 'a')
  const claim = { ...event(2, 'attempt.claimed', 'a'), at: queued.at }
  const large = Array.from({ length: 1001 }, (_, index) => event(1001 - index, 'node.queued', String(index)))

  const [row] = timingEvidence([claim, queued], true).rows
  const bounded = timingEvidence(large, true)

  assert.deepEqual(row?.kind === 'attempt' && row.queue, { start: 0, end: 0 })
  assert(bounded.partial)
  assert.equal(bounded.rows.length, 1000)
  assert.equal(bounded.clipped, 1)
  assert.equal(bounded.rows[0]?.event, large[999])
})

await test('without a claim the finish still has to follow the queue in both event and clock order', () => {
  const queued = event(2, 'node.queued', 'a')
  const outcomes = ['attempt.failed', 'attempt.succeeded', 'attempt.lost', 'attempt.cancelled']
  const inverted = outcomes.flatMap(kind => [
    [queued, { ...event(1, kind, 'a'), at: queued.at }],
    [{ ...event(3, kind, 'a'), at: queued.at.replace('123Z', '122Z') }, queued],
  ])

  const rows = inverted.flatMap(page => [true, false].map(complete => timingEvidence(page, complete).rows[0]))
  const ordered = outcomes.map(kind => timingEvidence([event(3, kind, 'a'), queued], false).rows[0])

  assert(rows.every(row => row?.kind === 'attempt' && row.conflict && !row.queue && !row.execution))
  assert(ordered.every(row => row?.kind === 'attempt' && !row.conflict && !row.queue && !row.execution))
})

await test('cancel requests keep the wait open until its own end, including a partial external wait', () => {
  const waiting = event(1, 'node.waiting', null)
  const request = event(2, 'node.cancel_requested', null)
  const ends = ['wait.cancelled', 'node.cancelled', 'node.skipped', 'node.upstream_failed']

  const closed = ends.map(kind => timingEvidence([event(3, kind, null), request, waiting], false).rows[0])
  const [pending] = timingEvidence([event(3, 'wait.cancelled', null, 'other'), request, waiting], false).rows

  for (const row of closed) {
    assert.equal(row?.event, waiting)
    assert.deepEqual(row.kind === 'wait' && row.wait, { start: 0, end: 2000 })
  }
  assert(pending?.kind === 'wait' && !pending.wait)
})

await test('external waits can open independently and a paired personal signal keeps its node event', () => {
  const waiting = event(1, 'node.waiting', null)
  const opened = event(2, 'wait.opened', null)
  const cancelled = event(3, 'wait.cancelled', null)
  const resolved = event(3, 'wait.resolved', null)

  const external = timingEvidence([cancelled, opened], false).rows
  const personal = timingEvidence([event(4, 'node.succeeded', null), resolved, opened, waiting], true).rows

  assert.equal(external.length, 1)
  assert.equal(external[0]?.event, opened)
  assert.deepEqual(external[0].kind === 'wait' && external[0].wait, { start: 0, end: 1000 })
  assert.equal(personal.length, 1)
  assert.equal(personal[0]?.event, waiting)
  assert.deepEqual(personal[0].kind === 'wait' && personal[0].wait, { start: 0, end: 2000 })
})

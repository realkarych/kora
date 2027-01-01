import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement, type FunctionComponent } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { runnerImport } from 'vite'
import type { RunEvent } from '../../src/api/generated/run-events'
import type * as Api from '../../src/api/runEvents.ts'
import type * as States from '../../src/runStates.ts'
import type * as Steps from '../../src/stepEvidence.ts'

Object.assign(globalThis, { document: { querySelector: () => null } })
const { module: { readBrowserRunEvents } } = await runnerImport<typeof Api>('./src/api/runEvents.ts')
const { module: { attemptOutcome, failureReason, waitTimedOut } } = await runnerImport<typeof States>('./src/runStates.ts')
const { module: { stepEvidence, stepKind } } = await runnerImport<typeof Steps>('./src/stepEvidence.ts')
const { module: { NodeStatus } } = await runnerImport<{
  NodeStatus: FunctionComponent<{ data?: Steps.Evidence | null }>
}>('./src/GraphCanvas.tsx')
const { module: { AttemptOutcome, EventDetails } } = await runnerImport<{
  AttemptOutcome: FunctionComponent<{ events: RunEvent[]; attempt: string; card?: boolean }>
  EventDetails: FunctionComponent<{ event: RunEvent }>
}>('./src/EventInspector.tsx')

const wait: RunEvent = {
  kind: 'node.waiting', id: 'event_' + '1'.repeat(26), at: '2026-12-18T09:00:00.000000Z',
  actor: { kind: 'system', component: 'scheduler' }, run_id: 'run_' + '2'.repeat(26),
  node_path: 'assemble', node_instance_id: 'node_' + '3'.repeat(26), attempt_id: null,
}

function read(items: unknown[]) {
  const page = { graph: 'pipeline', graph_version_id: 'gv_' + '4'.repeat(26), graph_version_number: 1,
    next_cursor: null, observed_at: wait.at, items }
  Object.assign(globalThis, { window: { location: new URL('http://127.0.0.1:8100'),
    fetch: () => Promise.resolve(Response.json(page)) } })
  return readBrowserRunEvents({ run: wait.run_id, namespace: 'default' }, { marker: 'a'.repeat(64), expire: assert.fail })
}

function status(events: RunEvent[]) {
  const data = stepEvidence(events, false).get('assemble')
  return renderToStaticMarkup(createElement(NodeStatus, { data }))
}

for (const [reason, label] of [
  ['concurrency_limit', 'limit at start'],
  ['execution_recovery', 'recovery at start'],
] as const) {
  await test(reason + ' is historical evidence in the graph and event details', async () => {
    const event = { ...wait, reason }
    const ready = { ...wait, id: 'event_' + '5'.repeat(26), kind: 'node.ready' }

    const result = await read([ready, event])
    const waiting = status([event])
    const resumed = status([ready, event])
    const details = renderToStaticMarkup(createElement(EventDetails, { event }))

    assert(result.kind === 'page')
    assert.deepEqual(result.page.items, [ready, event])
    assert.match(waiting, /data-shape="active"/u)
    assert(waiting.includes('Waiting · ' + label))
    assert.doesNotMatch(waiting, /unknown|review/u)
    assert.match(resumed, /Ready/u)
    assert.doesNotMatch(resumed, /Waiting|at start/u)
    assert(details.includes('Recorded when the wait started · <code>' + reason + '</code>'))
    assert.equal(failureReason(event, [event]), null)
  })
}

await test('legacy waits stay unknown and only matching approvals show review', async () => {
  const legacy = { ...wait, reason: null }
  const approval = { ...wait, id: 'event_' + '5'.repeat(26), kind: 'approval.requested' }
  const foreign = { ...approval, node_instance_id: 'node_' + '6'.repeat(26), node_path: 'other' }

  const missing = await read([wait])
  const empty = await read([legacy])
  const unknown = status([wait])
  const unrelated = status([foreign, legacy])
  const review = status([approval, legacy])

  assert.equal(missing.kind, 'page')
  assert.equal(empty.kind, 'page')
  assert.match(unknown, /Waiting · reason unknown/u)
  assert.match(unrelated, /Waiting · reason unknown/u)
  assert.match(review, /data-shape="person".*Waiting for review/u)
})

await test('signal timeout evidence and the original failure code stay separate from admission', () => {
  const expired = { ...wait, id: 'event_' + '4'.repeat(26), kind: 'wait.timed_out' }
  const failure = { ...wait, id: 'event_' + '5'.repeat(26), kind: 'node.failed', reason: 'command_failed' } as const

  const timedOut = waitTimedOut(failure, [failure, expired, wait])
  const details = renderToStaticMarkup(createElement(EventDetails, { event: failure }))

  assert(timedOut)
  assert.match(details, /Reason <code>command_failed<\/code>/u)
  assert.doesNotMatch(details, /wait started/u)
})

await test('a misplaced reason or private wait data rejects the entire page', async () => {
  const recorded = { ...wait, reason: 'execution_recovery' }
  const invalid = [
    { ...recorded, kind: 'node.failed' }, { ...recorded, kind: 'run.failed', reason: 'concurrency_limit' },
    { ...recorded, node_instance_id: null }, { ...recorded, attempt_id: 'att_' + '6'.repeat(26) },
    { ...recorded, actor: { kind: 'user', owner: 'someone', token_id: 'user-token' } },
    { ...wait, reason: 'timeout' }, { ...wait, reason: 'approval' }, { ...wait, reason: 'operator_event' },
    { ...wait, reason: { kind: 'execution_recovery' } }, { ...recorded, limit: 839271 },
    { ...recorded, blockers: ['private-identifier'] },
  ]
  const newer = { ...wait, id: 'event_' + '5'.repeat(26), kind: 'node.ready' }

  for (const event of invalid) {
    const result = await read([newer, event])

    assert.deepEqual(result, { kind: 'client-error', code: 'CLT003', reason: 'schema', requestId: null })
  }
})

await test('a page with both admission waits and workspace_unavailable Git failures parses cleanly', async () => {
  const waited = { ...wait, reason: 'concurrency_limit' } as const
  const gitFailed: RunEvent = {
    ...wait, id: 'event_' + '6'.repeat(26), kind: 'node.failed',
    node_path: 'checkout', node_instance_id: 'node_' + '7'.repeat(26),
    reason: 'workspace_unavailable',
  }

  const result = await read([gitFailed, waited])

  assert(result.kind === 'page')
  assert.deepEqual(result.page.items, [gitFailed, waited])
  assert.equal(failureReason(gitFailed, result.page.items), 'workspace_unavailable')
  assert.equal(failureReason(waited, result.page.items), null)
})

await test('attempt outcomes surface each attempt reason without borrowing across attempts or empty pages', () => {
  const first = 'att_' + '1'.repeat(26)
  const second = 'att_' + '2'.repeat(26)
  const active = 'att_' + '3'.repeat(26)
  const missing = 'att_' + '4'.repeat(26)
  const pageEvents: RunEvent[] = [
    { ...wait, id: 'event_' + '9'.repeat(26), kind: 'node.failed', attempt_id: second, reason: null },
    { ...wait, id: 'event_' + '8'.repeat(26), kind: 'attempt.failed', attempt_id: second, reason: 'harness_error' },
    { ...wait, id: 'event_' + '7'.repeat(26), kind: 'attempt.failed', attempt_id: first, reason: 'artifact_invalid' },
    { ...wait, id: 'event_' + '6'.repeat(26), kind: 'attempt.claimed', attempt_id: active, reason: null },
  ]
  const isolated: RunEvent[] = [
    { ...wait, id: 'event_' + '9'.repeat(26), kind: 'node.failed', attempt_id: second, reason: null },
    { ...wait, id: 'event_' + '7'.repeat(26), kind: 'attempt.failed', attempt_id: first, reason: 'artifact_invalid' },
  ]
  const stepFailed: RunEvent = { ...wait, id: 'event_' + '9'.repeat(26), kind: 'node.failed', attempt_id: second, reason: 'worker_shutdown' }
  const stepHarness: RunEvent = { ...wait, id: 'event_' + '9'.repeat(26), kind: 'node.failed', attempt_id: second, reason: 'harness_error' }
  const stepAndAttempt: RunEvent[] = [
    stepFailed,
    { ...wait, id: 'event_' + '8'.repeat(26), kind: 'attempt.failed', attempt_id: second, reason: 'nonzero_exit' },
  ]
  const harnessMismatch: RunEvent[] = [
    stepHarness,
    { ...wait, id: 'event_' + '8'.repeat(26), kind: 'attempt.failed', attempt_id: second, reason: 'nonzero_exit' },
  ]
  const stepReasonOnly: RunEvent[] = [stepFailed]

  const secondCard = renderToStaticMarkup(createElement(AttemptOutcome, { events: pageEvents, attempt: second, card: true }))
  const firstSummary = renderToStaticMarkup(createElement(AttemptOutcome, { events: pageEvents, attempt: first }))
  const distinctCard = renderToStaticMarkup(createElement(AttemptOutcome, { events: stepAndAttempt, attempt: second, card: true }))
  const stepOnlySummary = renderToStaticMarkup(createElement(AttemptOutcome, { events: stepReasonOnly, attempt: second }))
  const unsettled = renderToStaticMarkup(createElement(AttemptOutcome, { events: pageEvents, attempt: active, card: true }))
  const absent = renderToStaticMarkup(createElement(AttemptOutcome, { events: pageEvents, attempt: missing }))

  assert.deepEqual(attemptOutcome(pageEvents, second), { state: 'failed', reason: 'harness_error' })
  assert.deepEqual(attemptOutcome(pageEvents, first), { state: 'failed', reason: 'artifact_invalid' })
  assert.equal(attemptOutcome(isolated, second), null)
  assert.deepEqual(attemptOutcome(stepAndAttempt, second), { state: 'failed', reason: 'nonzero_exit' })
  assert.equal(failureReason(stepFailed, stepAndAttempt), 'worker_shutdown')
  assert.deepEqual(attemptOutcome(harnessMismatch, second), { state: 'failed', reason: 'nonzero_exit' })
  assert.equal(attemptOutcome(stepReasonOnly, second), null)
  assert.equal(attemptOutcome(pageEvents, active), null)
  assert.equal(attemptOutcome(pageEvents, missing), null)
  assert.match(secondCard, /Failed.*Reason harness_error/u)
  assert.doesNotMatch(secondCard, /<strong|<code/u)
  assert.match(firstSummary, /Failed.*Reason <code>artifact_invalid<\/code>/u)
  assert.doesNotMatch(firstSummary, new RegExp(first, 'u'))
  assert.match(distinctCard, /Failed.*Reason nonzero_exit/u)
  assert.doesNotMatch(distinctCard, /worker_shutdown/u)
  assert.equal(stepOnlySummary, '')
  assert.equal(unsettled, '')
  assert.equal(absent, '')
})

await test('stepKind resolves root and nested topology nodes and returns null when unknown', () => {
  const definition = {
    root: {
      nodes: [
        { id: 'audit', kind: 'agent' as const, body: null },
        { id: 'verify', kind: 'command' as const, body: null },
        { id: 'loop', kind: 'subgraph' as const, body: 'inner' },
      ],
      edges: [],
      layers: new Map<string, number>(),
    },
    subgraphs: new Map([
      ['inner', {
        nodes: [{ id: 'check', kind: 'command' as const, body: null }],
        edges: [],
        layers: new Map<string, number>(),
      }],
    ]),
  }

  assert.equal(stepKind(definition, 'verify'), 'command')
  assert.equal(stepKind(definition, 'audit'), 'agent')
  assert.equal(stepKind(definition, 'loop@2.check'), 'command')
  assert.equal(stepKind(definition, 'missing'), null)
  assert.equal(stepKind(definition, null), null)
  assert.equal(stepKind(undefined, 'verify'), null)
})

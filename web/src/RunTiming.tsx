import { useMemo, useState } from 'react'
import type { RunEvent } from './api/generated/run-events'
import { HistoryTime } from './HistoryTime'
import Icon from './Icon'
import { shortId } from './identifiers'
import RunState from './RunState'
import { waitReason } from './runStates'
import { formatElapsed } from './stepEvidence'
import { timingEvidence, type TimingRow } from './timingEvidence'
import './runTiming.css'

type Props = {
  events: readonly RunEvent[]
  complete: boolean
  onInspect: (event: RunEvent) => void
}

function duration(ms: number) {
  if (ms === 0) return '0 ms'
  return ms < 1 ? '<1 ms' : formatElapsed(Math.round(ms))
}

function RecordLabel({ row }: { row: TimingRow }) {
  if (row.conflict) return <span className="timing-warning">Conflicting events</span>
  if (row.kind === 'unlinked') return <>No attempt ID</>
  if (row.kind === 'wait') {
    const reason = waitReason(row.event)
    return <>
      {reason === 'concurrency_limit' ? 'Concurrency limit at start'
        : reason === 'execution_recovery' ? 'Execution recovery at start' : 'Reason unknown'}
      {!row.wait && <span>No recorded end</span>}
    </>
  }
  return <>
    {row.finish && <RunState state={row.finish.kind.slice('attempt.'.length)} />}
    {!row.queued && <span>No queue event</span>}
    {!row.claimed && <span>No recorded claim</span>}
    {!row.finish && row.claimed && <span>No recorded finish</span>}
  </>
}

function phases(row: TimingRow) {
  if (row.kind === 'wait') return [{ name: 'Wait', span: row.wait }]
  if (row.kind === 'unlinked') return [{ name: 'Queue', span: undefined }]
  if (row.queue && !row.claimed) return [{ name: 'Queue', span: row.queue }]
  return [
    { name: 'Queue', span: row.queue }, { name: 'Execution', span: row.execution },
  ]
}

const actions = { attempt: 'Inspect attempt', wait: 'Inspect wait', unlinked: 'Inspect queue event' }

function TimingLane({ row, extent, peers, onInspect }: {
  row: TimingRow
  extent: number
  peers: string[]
  onInspect: Props['onInspect']
}) {
  const event = row.event
  const identity = event.attempt_id ?? event.node_instance_id ?? event.id
  const parts = phases(row)
  const point = !parts.some(part => part.span)
  const percent = (ms: number) => String(extent ? ms / extent * 100 : 0) + '%'
  return <li>
    <button type="button" id={'timing-' + event.id} className="timing-lane" aria-haspopup="dialog"
      onClick={() => { onInspect(event) }}>
      <span className="timing-name">
        <span className="visually-hidden">{actions[row.kind]}</span>
        <strong>{row.path ?? 'Unknown step'}</strong>
        <code title={identity}>{shortId(identity, peers)}</code>
      </span>
      <span className="timing-label"><RecordLabel row={row} /></span>
      <span className="timing-track" aria-hidden="true">
        {parts.map(({ name, span }) => span && <span key={name} data-phase={name}
          style={{ left: percent(span.start), width: percent(span.end - span.start) }} />)}
        {point && <span className="timing-point" style={{ left: percent(row.offset) }} />}
      </span>
      <span className="timing-values">
        {point && <span className="visually-hidden">Observed at +{duration(row.offset)}</span>}
        {parts.map(({ name, span }) => <span key={name}>
          <i data-phase={name} aria-hidden="true" />{name}
          {span ? <>
            <span className="visually-hidden"> at +{duration(span.start)} for </span>
            <b>{duration(span.end - span.start)}</b>
          </> : <span>Unknown</span>}
        </span>)}
      </span>
      <Icon name="right" />
    </button>
  </li>
}

const laneLimit = 25

export default function RunTiming({ events, complete, onInspect }: Props) {
  const { rows, extent, origin, partial, clipped } = useMemo(() => timingEvidence(events, complete), [events, complete])
  const [offset, move] = useState(0)
  if (offset && offset >= rows.length) move(0)
  const end = Math.min(offset + laneLimit, rows.length)
  const peers = rows.map(({ event }) => event.attempt_id ?? event.node_instance_id ?? event.id)
  const attempts = rows.filter(row => row.kind === 'attempt')
  const waits = rows.filter(row => row.kind === 'wait').length
  const queues = attempts.flatMap(row => row.queue ? [row.queue.end - row.queue.start] : [])
  const unclaimed = attempts.filter(row => row.queued && !row.claimed && !row.finish && !row.conflict).length

  return <section className="run-timing" aria-label="Run timing">
    <div className="timing-header">
      <h2>Queue and execution</h2>
      <span>{attempts.length} {attempts.length === 1 ? 'attempt' : 'attempts'}</span>
      <span>{waits} {waits === 1 ? 'wait' : 'waits'}</span>
      {partial && <strong className="timing-warning">Partial history · {clipped
        ? `Showing the newest ${String(events.length - clipped)} loaded events` : 'Only loaded events'}</strong>}
    </div>
    {!rows.length ? <p>No attempts or waits in these events.</p> : <>
      <div className="timing-summary">
        <Icon name="queue" size={18} />
        <span>Longest measured queue <strong>{queues.length ? duration(Math.max(...queues)) : 'Unknown'}</strong></span>
        {!!unclaimed && <span><strong>{unclaimed}</strong> queued without a recorded claim or finish</span>}
        <span>Current quota unknown</span>
      </div>
      {rows.length > laneLimit && <div className="timing-pages">
        <span role="status">Rows {offset + 1}–{end} of {rows.length}</span>
        <button type="button" aria-disabled={!offset} onClick={() => { move(Math.max(0, offset - laneLimit)) }}>
          Previous rows
        </button>
        <button type="button" aria-disabled={end === rows.length}
          onClick={() => { if (end < rows.length) move(end) }}>Next rows</button>
      </div>}
      <div className="timing-axis">
        <span>Step and attempt</span>
        <span>Outcome or cause</span>
        <span className="timing-scale">
          {origin && <span>From <HistoryTime compact timestamp={origin} /></span>}
          {extent >= 2 && <span className="timing-midpoint">+{duration(extent / 2)}</span>}
          {extent > 0 && <span>+{duration(extent)}</span>}
        </span>
        <span>Duration</span>
      </div>
      <ol role="list" aria-label="Attempts and waits in event order">
        {rows.slice(offset, end).map(row => <TimingLane key={row.event.id} row={row} extent={extent} peers={peers} onInspect={onInspect} />)}
      </ol>
      <p>Queue ends at claim or confirmed cancellation before claim. Execution runs from claim to attempt finish.
        {' '}A diamond marks the first event when duration is unknown.</p>
    </>}
  </section>
}

import { useState } from 'react'
import type { RunEvent } from './api/generated/run-events'
import { subgraphStop } from './api/runEvents'
import EventId from './EventId'
import { Actor, EventDetails, EventKind, HistoryTime } from './EventInspector'
import Icon from './Icon'
import type { Selection } from './runNavigation'
import { eventReason } from './runStates'

type RowProps = {
  event: RunEvent
  peers: string[]
  selected: boolean
  compact: boolean
  busy: boolean
  inspect: (selection: Selection | null) => void
}

function eventSymbol(kind: string) {
  if (['run.failed', 'node.failed', 'node.upstream_failed', 'attempt.failed', 'attempt.lost'].includes(kind)) return 'error'
  if (['run.cancelled', 'node.cancelled', 'attempt.cancelled'].includes(kind)) return 'cancelled'
  if (['run.succeeded', 'node.succeeded', 'attempt.succeeded', 'branch.selected'].includes(kind)) return 'ok'
  if (kind === 'node.skipped') return 'skip'
  if (kind === 'approval.requested' || kind === 'node.waiting') return 'wait'
  if (kind === 'node.queued') return 'queue'
  return 'run'
}

export default function EventRow({ event, peers, selected, compact, busy, inspect }: RowProps) {
  const [expanded, toggle] = useState(false)
  const hasNode = event.node_instance_id !== null
  const inspectable = hasNode || event.attempt_id !== null
  const stopped = subgraphStop(event)
  const symbol = stopped ? 'error' : eventSymbol(event.kind)
  const ids = <>
    <EventId id={event.id} peers={peers} />
    {hasNode && <code>{event.node_instance_id}</code>}
    {event.attempt_id !== null && <code>{event.attempt_id}</code>}
  </>
  return <li className={selected ? 'selected' : undefined} data-expanded={compact && expanded}>
    <HistoryTime timestamp={event.at} compact={compact && !expanded} />
    <div className="event-record">
      <strong data-symbol={symbol}>{compact && <Icon name={symbol} />}<EventKind event={event} /></strong>
      <EventDetails event={event} />
      {compact && !event.node_path && <span className="step-path">{hasNode ? 'Unspecified' : 'Run'}</span>}
      {compact ? <button type="button" className="event-ids" aria-label={'Event IDs and actor for ' + event.id}
        aria-expanded={expanded} title="Event IDs and actor" onClick={() => { toggle(!expanded) }}>
        <Icon name={expanded ? 'minus' : 'info'} />
      </button> : ids}
      {inspectable && <button type="button" className="inspect-event" id={event.id}
        aria-controls={selected ? 'event-inspector' : undefined} aria-expanded={selected}
        aria-label={`Inspect ${hasNode ? 'step' : 'attempt'} for ${event.id}`}
        aria-disabled={busy} onClick={() => {
          if (!busy) inspect(selected ? null : {
            event: event.id, node: event.node_instance_id, recorded: event.attempt_id,
            attempt: hasNode ? null : event.attempt_id,
          })
        }}>
        {compact ? <Icon name={selected ? 'close' : 'right'} /> : <>
          {hasNode ? 'Inspect step' : 'Inspect attempt'}
          <span aria-hidden="true">{selected ? '−' : '→'}</span>
        </>}
      </button>}
    </div>
    {compact && expanded && <div className="ids-record">{ids}</div>}
    {(!compact || expanded || (!eventReason(event) && !event.selected_targets && !stopped)) && <Actor event={event} />}
  </li>
}

import { useLayoutEffect, useRef, type ReactNode } from 'react'
import Icon from './Icon'
import EventId from './EventId'
import { HistoryTime } from './HistoryTime'
import RunState from './RunState'
import { topologyEnabled } from './useTopology'
import { restoreFocus } from './runNavigation'
import { attemptOutcome, eventReason, settled, settlement, waitReason, type AttemptOutcomeState } from './runStates'
import type { AdmissionWaitReason, RunEvent } from './api/generated/run-events'
import { subgraphStop } from './api/runEvents'

const stopMessages = {
  'subgraph.exhausted': 'The subgraph exhausted its retry limit.',
  'subgraph.retry_denied': 'The retry policy did not allow another round.',
  'subgraph.sibling_failed': 'A sibling step failed, so the subgraph could not retry.',
} as const

function displayText(value: string): string {
  return Array.from(value, character => /[\p{Cc}\p{Bidi_Control}\p{Zl}\p{Zp}]/u.test(character)
    ? '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0') : character).join('')
}

export { HistoryTime }

function instant(timestamp: string) {
  return new Date(timestamp.slice(0, 23) + 'Z')
}

export function Elapsed({ events, end }: { events: RunEvent[]; end?: RunEvent }) {
  if (!end || !settlement(end)) return null
  const start = events.find(event => event.node_instance_id === end.node_instance_id
    && event.attempt_id === end.attempt_id && event.id < end.id
    && ['attempt.started', 'attempt.claimed', 'node.started', 'node.running', 'node.queued', 'node.waiting'].includes(event.kind))
  if (!start || start.at > end.at) return null
  const ms = instant(end.at).getTime() - instant(start.at).getTime()
  const seconds = Math.floor(ms / 1000)
  const duration = ms < 1000 ? String(ms) + ' ms' : seconds < 60 ? String(seconds) + 's'
    : String(Math.floor(seconds / 60)) + 'm ' + String(seconds % 60) + 's'
  const from = start.kind === 'node.queued' ? ' from queue' : start.kind === 'attempt.claimed' ? ' from claim' : ''
  return <span>Elapsed {duration}{from}</span>
}

export function EventKind({ event }: { event: RunEvent }) {
  return <bdi>{displayText(event.kind)}</bdi>
}

export function RecordedWait({ reason }: { reason: AdmissionWaitReason }) {
  return <span className="event-reason">Recorded when the wait started · <code>{reason}</code></span>
}

export function EventDetails({ event }: { event: RunEvent }) {
  const reason = eventReason(event)
  const wait = waitReason(event)
  const stop = subgraphStop(event)
  return <>
    {event.node_path && <code className="step-path">{event.node_path}</code>}
    {stop && <span className="event-reason">{stopMessages[stop]}</span>}
    {event.kind === 'branch.selected' && event.selected_targets && <span className="event-targets">
      Selected targets <code>{event.selected_targets.join(', ') || 'None'}</code>
      {event.selected_targets.includes('$fail_attempt') && ' · Branch rejected this round.'}
    </span>}
    {reason === 'manual_source_verification' && <span className="event-reason">
      The quote was absent from the original message. Verify the source manually. No approval was requested.
    </span>}
    {reason === 'artifact_invalid' && event.node_path === 'quote_source' && <span className="event-reason">
      Kora could not verify the source or answer. Check the saved input and quote before trying again.
    </span>}
    {wait ? <RecordedWait reason={wait} /> : reason && <span className="event-reason">Reason <code>{reason}</code></span>}
  </>
}

export function Actor({ event: { actor } }: { event: RunEvent }) {
  return <div className="event-actor">{actor.kind === 'system'
    ? <span>{actor.component} (system)</span>
    : <><bdi>{displayText(actor.owner)}</bdi> ({actor.kind})<code>{actor.token_id}</code></>}</div>
}

type PanelProps = {
  title: string
  description?: string
  identity: string
  openerId: string
  stepId?: string
  close: () => void
  freshness: ReactNode
  children: ReactNode
}

function InspectorPanel({ title, description, identity, openerId, stepId, close, freshness, children }: PanelProps) {
  const panel = useRef<HTMLDialogElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)

  useLayoutEffect(() => {
    const dialog = panel.current
    if (!dialog) return
    const fallback = document.querySelector<HTMLElement>('.run-header h1')
    const compact = window.matchMedia('(max-width: 1279px)')
    const modal = () => topologyEnabled || !!stepId || compact.matches
    const display = () => {
      if (dialog.querySelector('.inspection[open]')) return
      dialog.close()
      if (modal()) dialog.showModal()
      else dialog.show()
      heading.current?.focus({ preventScroll: true })
    }
    const resume = (event: Event) => {
      if (event.target === dialog || !dialog.open || dialog.matches(':modal') === modal()) return
      const active = document.activeElement
      display()
      if (active instanceof HTMLElement && dialog.contains(active)) active.focus({ preventScroll: true })
    }
    let escaped = false
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !dialog.querySelector('.inspection[open]')) {
        event.preventDefault()
        escaped = true
        close()
      }
    }
    display()
    if (!stepId && !topologyEnabled) compact.addEventListener('change', display)
    dialog.addEventListener('close', resume, true)
    window.addEventListener('keydown', escape)
    return () => {
      compact.removeEventListener('change', display)
      dialog.removeEventListener('close', resume, true)
      window.removeEventListener('keydown', escape)
      const restore = escaped || dialog.contains(document.activeElement)
      dialog.close()
      if (restore) queueMicrotask(() => {
        if (!fallback?.isConnected || document.querySelector('dialog[open]')) return
        const opener = document.getElementById(stepId ?? openerId)
        const active = document.activeElement
        if (!escaped && active !== document.body && active !== fallback && active !== opener) return
        restoreFocus(opener?.isConnected ? opener : fallback)
      })
    }
  }, [openerId, stepId, close])

  useLayoutEffect(() => {
    heading.current?.focus({ preventScroll: true })
    if (panel.current) panel.current.scrollTop = 0
  }, [title, identity])

  return <dialog id="event-inspector" aria-labelledby="inspector-heading" ref={panel}
    onCancel={close} onClick={event => {
      if (event.target === event.currentTarget) close()
    }}>
    <div className="inspector-content">
      <div className="inspector-freshness" aria-live="polite">{freshness}</div>
      <div className="inspector-heading">
        <h2 id="inspector-heading" aria-describedby={description} ref={heading} tabIndex={-1}>
          {title}
        </h2>
        <button type="button" aria-label="Close details" onClick={close}>×</button>
      </div>
      <code className="inspected-id">{identity}</code>
      {children}
    </div>
  </dialog>
}

function AttemptReference({ id }: { id: string }) {
  return <div className="event-attempt">Attempt <code>{id}</code></div>
}

function Rounds({ events, path }: { events: RunEvent[]; path?: string | null }) {
  if (!path) return null
  const wrapper = path.split('@')[0]
  if (!wrapper) return null
  const rounds = new Map<number, string[]>()
  for (const event of events) {
    if (!event.node_path?.startsWith(wrapper + '@')) continue
    const round = Number(event.node_path.slice(wrapper.length + 1, event.node_path.indexOf('.')))
    const rejected = rounds.get(round) ?? []
    if (event.kind === 'branch.selected' && event.selected_targets?.includes('$fail_attempt')) {
      if (!rejected.includes(event.node_path)) rejected.push(event.node_path)
    }
    rounds.set(round, rejected)
  }
  const failed = events.find(event => event.node_path === wrapper && event.kind === 'node.failed')
  const cause = events.find(event => event.node_path === wrapper && subgraphStop(event)
    && (!failed || failed.node_instance_id === event.node_instance_id))
  const stop = cause && subgraphStop(cause)
  if (!rounds.size && !stop) return null
  return <section className="round-history">
    <h3>{wrapper} · Rounds on this page</h3>
    {[...rounds].sort(([a], [b]) => a - b).map(([round, rejected]) => <p key={round}>
      Round {round}{round > 1 && ' (subgraph retry)'}
      {rejected.map(step => <span key={step}> · Rejected by <code>{step}</code> ($fail_attempt)</span>)}
    </p>)}
    {stop ? <p>Subgraph stopped · {stopMessages[stop]}</p>
      : failed && <p>Subgraph stopped · {failed.reason ?? 'failed'}.
        {failed.reason === 'attempt_failed' && ' This history cannot tell whether the retry limit was exhausted.'}</p>}
  </section>
}

function RelatedEvents({ related, selected, showAttempts, peers }: {
  related: RunEvent[]; selected?: string; showAttempts?: boolean; peers: string[]
}) {
  return <ol aria-label="Related events" role="list">
    {related.map(event => <li key={event.id}>
      <strong><EventKind event={event} /></strong>
      {selected === event.id && <>{' '}<span className="source-marker">Inspecting</span></>}
      <HistoryTime timestamp={event.at} />
      <EventDetails event={event} />
      {showAttempts && event.attempt_id && <AttemptReference id={event.attempt_id} />}
      <EventId id={event.id} peers={peers} />
      <Actor event={event} />
    </li>)}
  </ol>
}

type HistoryProps = {
  run: string
  attempt: string
  openerId: string
  stepId?: string
  events: RunEvent[]
  latest: boolean
  more: boolean
  busy: boolean
  close: () => void
  earlier: () => void
  restart: () => void
  returnToEvent: () => void
  attemptTools: ReactNode
  freshness: ReactNode
  children: ReactNode
}

const outcomeMeta: Record<AttemptOutcomeState, readonly ['success' | 'failure' | 'cancelled', 'ok' | 'error' | 'cancelled', string]> = {
  succeeded: ['success', 'ok', 'Succeeded'],
  failed: ['failure', 'error', 'Failed'],
  cancelled: ['cancelled', 'cancelled', 'Cancelled'],
  lost: ['failure', 'error', 'Lost'],
}

export function AttemptOutcome({ events, attempt, card }: { events: RunEvent[]; attempt: string; card?: boolean }) {
  const outcome = attemptOutcome(events, attempt)
  if (!outcome) return null
  const [shape, icon, label] = outcomeMeta[outcome.state]
  if (card) {
    return <span className="attempt-outcome" data-state={outcome.state} data-shape={shape}>
      <Icon name={icon} />
      <span>{label}</span>
      {outcome.reason && <span className="attempt-outcome-reason">· Reason {outcome.reason}</span>}
    </span>
  }
  return <div className="attempt-outcome-summary">
    <RunState state={outcome.state} />
    {outcome.reason && <span className="event-reason">Reason <code>{outcome.reason}</code></span>}
  </div>
}

export function AttemptHistory({
  run, attempt, openerId, stepId, events, latest, more, busy, freshness, close, earlier, restart, returnToEvent, attemptTools, children,
}: HistoryProps) {
  const matches = events.filter(event => event.run_id === run && event.attempt_id === attempt)
  return <InspectorPanel title="Attempt history" description="attempt-status" identity={attempt}
    openerId={openerId} stepId={stepId} close={close} freshness={freshness}>
    <button type="button" className="return-event" aria-disabled={busy}
      onClick={() => { if (!busy) returnToEvent() }}>← Return to inspected event</button>
    <div id="attempt-status" className="attempt-status" role="status" aria-atomic="true">
      <strong>{latest ? 'Latest page' : 'Earlier page'}</strong>
      {matches.length > 0
        ? <span>{matches.length} {matches.length === 1 ? 'match' : 'matches'} on this page</span>
        : <span>No events for this attempt on this page.</span>}
      <span>{more ? 'Earlier events available.' : 'End of run history.'}</span>
    </div>
    <AttemptOutcome events={matches} attempt={attempt} />
    <Elapsed events={matches} end={matches.find(settlement)} />
    <div className="attempt-actions">
      {more && <button type="button" aria-disabled={busy}
        onClick={() => { if (!busy) earlier() }}>Earlier events</button>}
      <button type="button" aria-disabled={busy}
        onClick={() => { if (!busy) restart() }}>Latest events</button>
    </div>
    {attemptTools}
    <Rounds events={events} path={matches.find(item => item.node_path)?.node_path} />
    {matches.length > 0 && <RelatedEvents related={matches} peers={events.map(event => event.id)} />}
    {children}
  </InspectorPanel>
}

type InspectorProps = {
  freshness: ReactNode
  children: ReactNode
  finished: boolean
  cost: ReactNode
  stepActions: ReactNode
  attemptTools: ReactNode
  source: RunEvent
  stepId?: string
  events: RunEvent[]
  attempt: string | null
  busy: boolean
  follow: () => void
  choose: (attempt: string | null) => void
  close: () => void
}

export default function EventInspector({ source, stepId, events, attempt, finished, busy, choose, follow, close, cost, attemptTools, stepActions, freshness, children }: InspectorProps) {
  const node = source.node_instance_id
  const peers = events.map(event => event.id)
  const related = events.filter(event => attempt !== null
    ? event.attempt_id === attempt
    : node !== null && event.node_instance_id === node)
  const attempts = new Map<string, RunEvent>()
  for (const event of related) {
    if (event.attempt_id && !attempts.has(event.attempt_id)) attempts.set(event.attempt_id, event)
  }

  return <InspectorPanel title={attempt === null ? 'Node instance' : 'Attempt'}
    identity={attempt ?? node ?? ''} openerId={stepId ?? source.id} stepId={stepId} close={close} freshness={freshness}>
    {stepActions}
    {attempt !== null && node !== null && <button type="button" className="relation"
      aria-disabled={busy} onClick={() => { if (!busy) choose(null) }}>← Node instance<code>{node}</code></button>}
    {attempt !== null && <AttemptOutcome events={related} attempt={attempt} />}
    {attempt !== null && !finished && !settled(events, attempt) && <button type="button" className="follow-attempt" aria-disabled={busy}
      onClick={() => { if (!busy) follow() }}>Follow this attempt</button>}
    {attempt !== null && <Elapsed events={related} end={related.find(settlement)} />}
    {attempt !== null && cost}
    {attemptTools}
    <Rounds events={events} path={related.find(item => item.node_path)?.node_path ?? source.node_path} />
    {attempt === null && attempts.size > 0 && <>
      <h3>Attempts on this page</h3>
      {attempts.size > 1 && <p className="attempt-context">Step retries · Latest visible event per attempt</p>}
      {Array.from(attempts, ([id, event]) => <button key={id} type="button" className="relation"
        aria-disabled={busy} onClick={() => { if (!busy) choose(id) }}>
        <span className="attempt-choice">
          {attempts.size > 1 && <strong><EventKind event={event} /></strong>}
          <span>Inspect attempt <span aria-hidden="true">→</span></span>
        </span>
        {attempts.size > 1 && <HistoryTime timestamp={event.at} />}
        <AttemptOutcome events={related} attempt={id} card />
        <code>{id}</code>
      </button>)}
    </>}
    <h3>{attempt === null ? 'Events on this page' : 'Attempt events on this page'}</h3>
    <RelatedEvents related={related} selected={source.id} showAttempts={attempts.size > 1} peers={peers} />
    {attempt !== null && source.attempt_id !== attempt && <>
      <h3 className="original-event">{source.attempt_id ? 'Original event from another attempt' : 'Original event without an attempt ID'}</h3>
      <strong><EventKind event={source} /></strong>
      <HistoryTime timestamp={source.at} />
      <EventDetails event={source} />
      {source.attempt_id && <AttemptReference id={source.attempt_id} />}
      <EventId key={source.id} id={source.id} peers={peers} />
      <Actor event={source} />
    </>}
    {children}
  </InspectorPanel>
}

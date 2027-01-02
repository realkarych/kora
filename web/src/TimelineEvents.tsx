import type { ReactNode } from 'react'
import EventRow from './EventRow'
import EventInspector, { AttemptHistory, HistoryTime } from './EventInspector'
import { shortId } from './identifiers'
import { missingEvent, type RunHistory } from './useRunHistory'

const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone

export function Freshness({ display, attempt = false }: Pick<RunHistory, 'display'> & { attempt?: boolean }) {
  const { page, stale, historical } = display
  return page && (stale || historical) && <div className="history-freshness" data-stale={!!stale}>
    {stale && <strong>{stale === 'interrupted' ? 'Stale history. Reload latest to check again.'
      : stale === 'loading' ? 'Stale history. Loading events…'
        : 'Stale history. Checking for updates…'}</strong>}
    {!attempt && (historical ? 'Earlier page · ' : 'Latest page · ')}Observed <HistoryTime timestamp={page.observed_at} />
  </div>
}

function Notice({ view, canPoll, missing }: RunHistory['notice'] & { missing: boolean }) {
  if (view.kind === 'unlisted') return 'This namespace is no longer in your session.'
  if (view.kind === 'loading') return view.label
  if (view.kind === 'ready') {
    if (view.missing != null) return view.missing
    if (missing) return missingEvent
    return view.displayed.page.items.length === 0 ? 'No events yet.' : null
  }
  const message = view.message ?? (view.latest && canPoll
    ? 'Connection interrupted while loading events. Choose Retry page to check again and resume updates.'
    : 'Connection interrupted while loading events. Choose Retry page to check again.')
  return <>
    <p><code>{view.code}</code> {message}</p>
    {view.outcome && <p>{view.outcome}</p>}
    {view.requestId && <p>Request <code>{view.requestId}</code></p>}
    {view.errorRequestId && <p>Error request <code>{view.errorRequestId}</code></p>}
  </>
}

type Props = Pick<RunHistory, 'display' | 'notice'> & {
  position: Pick<RunHistory['position'], 'source' | 'origin' | 'issue' | 'inspect'>
  paging: Pick<RunHistory['paging'], 'retry' | 'earlier'>
  focus: RunHistory['focus']
  filtered: string | null
  clearFilter: () => void
  compact: boolean
  children: ReactNode
}

export default function TimelineEvents({
  display, notice, position, paging, focus, filtered, clearFilter, compact, children,
}: Props) {
  const { page, historical, busy } = display
  const { initial } = notice
  const { origin, source } = position
  const { earlier, retryButton, heading } = focus
  const visibleEvents = filtered ? page?.items.filter(event => event.node_instance_id === filtered) : page?.items
  const eventIds = visibleEvents?.map(event => event.id) ?? []
  return <div className="run-evidence">
    <div className={initial ? 'timeline-loading' : !page ? 'history-failure' : undefined}>
      {!initial && <div className={page ? 'timeline-observed' : undefined}>
        <h2 ref={heading} tabIndex={-1}>Events</h2>
        {page && <>
          <span>{historical ? 'Earlier page' : 'Latest page'} · Newest first · {filtered && <>{visibleEvents?.length} of </>}{page.items.length} on this page</span>
          <span>Observed <HistoryTime timestamp={page.observed_at} /> · {localZone}</span>
        </>}
      </div>}
      <div className="history-notice" role="status" aria-atomic="true">
        <Notice {...notice} missing={position.issue === 'event-missing'} />
      </div>
      {paging.retry && <button type="button" ref={retryButton} aria-disabled={busy}
        onClick={paging.retry}>Retry page</button>}
    </div>
    {page !== undefined && (page.items.length > 0 || origin) && <div className="history-layout">
      <div className="history-list">
        {filtered && <div className="event-filter">
          <span>Filtered by instance</span><code title={filtered}>{visibleEvents?.find(event => event.node_path)?.node_path ?? shortId(filtered)}</code>
          <span>Only recorded events on this page. Inspect a step to follow an attempt.</span>
          <button type="button" onClick={() => { clearFilter(); heading.current?.focus() }}>Clear filter</button>
        </div>}
        {compact && <div className="event-labels" aria-hidden="true">
          <span>Time</span><span>Event</span><span>Step</span><span>Details</span>
        </div>}
        <ol aria-busy={busy} role="list" aria-label="Run events">
          {visibleEvents?.map(event => <EventRow key={event.id} event={event} peers={eventIds}
            compact={compact}
            selected={event.id === source?.id} busy={busy} inspect={position.inspect} />)}
        </ol>
        {!origin && page.next_cursor != null && <button type="button" ref={earlier} aria-disabled={busy}
          onClick={() => { paging.earlier() }}>Earlier events</button>}
      </div>
      {children}
    </div>}
  </div>
}

type InspectorProps = Pick<RunHistory, 'display' | 'position'> & {
  paging: Pick<RunHistory['paging'], 'reloadLatest' | 'earlier'>
  run: string
  stepActions: ReactNode
  attemptTools: ReactNode
  cost: ReactNode
  children: ReactNode
}

export function TimelineInspector({ display, position, paging, run, stepActions, attemptTools, cost, children }: InspectorProps) {
  const { page, historical, busy, finished } = display
  const { source, selection, origin, close } = position
  if (!page) return null
  const inspected = selection ?? origin?.selection
  const stepId = inspected?.exact?.opener ?? inspected?.stepId
  if (origin) return <AttemptHistory key={position.cursor} run={run} stepId={stepId}
    attemptTools={attemptTools} freshness={<Freshness display={display} attempt />}
    attempt={origin.selection.attempt} openerId={origin.selection.event} events={page.items}
    latest={!historical} more={page.next_cursor != null} busy={busy}
    close={close} earlier={paging.earlier} restart={paging.reloadLatest} returnToEvent={position.returnToEvent}>
    {children}
  </AttemptHistory>
  if (!source || !selection) return null
  return <EventInspector key={selection.stepId ?? source.id} source={source} events={page.items}
    stepActions={stepActions} stepId={stepId} freshness={<Freshness display={display} />} cost={cost}
    attemptTools={attemptTools} finished={finished} attempt={selection.attempt} busy={busy}
    close={close} follow={position.startFollowing} choose={position.choose}>
    {children}
  </EventInspector>
}

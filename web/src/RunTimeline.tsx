import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import type { ListRunEventsResponse, RunEvent } from './api/generated/run-events'
import EventInspector, { Actor, AttemptHistory, EventDetails, EventKind, HistoryTime } from './EventInspector'
import { terminal } from './runStates'
import RunCost from './RunCost'
import RunArtifacts from './RunArtifacts'
import { RunInputs, RunVersion } from './RunInputs'
import RunCancellation, { RunCleanup } from './RunCancellation'
import ActionStatus from './ActionStatus'
import './artifacts.css'
import RunDestination from './RunDestination'
import RunSummary, { type ResultAccess } from './RunSummary'
import { inView, restoreFocus, type RunNavigation, type Selection } from './runNavigation'
import { historyFailure } from './historyFailure'
import { csrfToken } from './api/currentSession'
import { readBrowserRunEvents } from './api/runEvents'

const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone

type Scope = { namespace: string; run: string }
type Failure = ReturnType<typeof historyFailure>
type DisplayedPage = { page: ListRunEventsResponse; cursor: string | null }
type Inspection = Selection & { stepId?: string }
const changedStep = 'The selected step or attempt has changed. Inspect the step again.'
const missingEvent = 'The inspected event or its attempt is no longer on this page.'
type Origin = Readonly<{ usage: boolean; cursor: string | null; selection: Inspection & { attempt: string }; offset: number }>
type View =
  | { kind: 'loading'; displayed?: DisplayedPage; revalidating?: boolean; quiet?: boolean; label?: string; reload?: boolean; retry?: boolean }
  | { kind: 'ready'; displayed: DisplayedPage; missing?: string; stale?: boolean; checkingAccess?: boolean }
  | { kind: 'unlisted'; reload: false; retry: false }
  | Failure

function Notice({ failure, canPoll }: { failure: Failure; canPoll: boolean }) {
  const message = failure.message ?? (failure.latest && canPoll
    ? 'Connection interrupted while loading events. Choose Retry page to check again and resume updates.'
    : 'Connection interrupted while loading events. Choose Retry page to check again.')
  return <>
    <p><code>{failure.code}</code> {message}</p>
    {failure.outcome && <p>{failure.outcome}</p>}
    {failure.requestId && <p>Request <code>{failure.requestId}</code></p>}
    {failure.errorRequestId && <p>Error request <code>{failure.errorRequestId}</code></p>}
  </>
}

function checkedSelection(page: ListRunEventsResponse, selection: Inspection | null) {
  if (!selection) return null
  const source = page.items.find(item => item.id === selection.event)
  if (!source || source.node_instance_id !== selection.node || source.attempt_id !== selection.recorded) return null
  if (selection.stepId && page.items.find(item => item.node_instance_id === selection.node
    && item.kind.startsWith('node.')) !== source) return null
  if (selection.attempt === null || source.attempt_id === selection.attempt) return selection
  return source.node_instance_id !== null && page.items.some(item => item.node_instance_id === source.node_instance_id
    && item.attempt_id === selection.attempt) ? selection : null
}

type RowProps = {
  event: RunEvent
  selected: boolean
  busy: boolean
  inspect: (selection: Selection | null) => void
}

function EventRow({ event, selected, busy, inspect }: RowProps) {
  const hasNode = event.node_instance_id !== null
  const inspectable = hasNode || event.attempt_id !== null
  return <li className={selected ? 'selected' : undefined}>
    <HistoryTime timestamp={event.at} />
    <div className="event-record">
      <strong><EventKind event={event} /></strong>
      <EventDetails event={event} />
      <code>{event.id}</code>
      {hasNode && <code>{event.node_instance_id}</code>}
      {event.attempt_id !== null && <code>{event.attempt_id}</code>}
      {inspectable && <button type="button" className="inspect-event" id={event.id}
        aria-controls={selected ? 'event-inspector' : undefined} aria-expanded={selected}
        aria-label={`Inspect ${hasNode ? 'step' : 'attempt'} for ${event.id}`}
        aria-disabled={busy} onClick={() => {
          if (!busy) inspect(selected ? null : {
            event: event.id, node: event.node_instance_id, recorded: event.attempt_id,
            attempt: hasNode ? null : event.attempt_id,
          })
        }}>
        {hasNode ? 'Inspect step' : 'Inspect attempt'}
        <span aria-hidden="true">{selected ? '−' : '→'}</span>
      </button>}
    </div>
    <Actor event={event} />
  </li>
}

type TimelineProps = Scope & {
  access: ResultAccess
  unlisted: boolean
  navigation: RunNavigation
  newRun: (graph: string) => void
  graphRuns: (graph: string) => void
  visit: (run: string, offset: number) => boolean
  marker: string
  suspended: boolean
  signOut: () => void
  expire: () => void
  refreshed: () => void
  revokeReview: () => void
}

export default function RunTimeline({
  namespace, run, access, unlisted, marker, suspended, signOut, expire, refreshed, revokeReview, navigation, visit, graphRuns, newRun,
}: TimelineProps) {
  const [view, setView] = useState<View>({ kind: 'loading' })
  const [polling, setPolling] = useState(false)
  const poll = useRef<AbortController | null>(null)
  const [observedEnd, setObservedEnd] = useState<ReturnType<typeof terminal>>()
  const [revision, revise] = useState(0)
  const [usage, setUsage] = useState(false)
  const [uncertainCancellation, setUncertainCancellation] = useState(false)
  const [inspection, select] = useState<Inspection | 'step-changed' | 'event-missing' | null>(null)
  const selection = typeof inspection === 'string' ? null : inspection
  const [origin, follow] = useState<Origin | null>(null)
  const returning = useRef<Origin | null>(null)
  const moving = useRef<{ previous: string | null; revalidating: boolean } | null>(null)
  const owned = useRef<AbortController | null>(null)
  const requested = useRef<string | null>(null)
  const earlier = useRef<HTMLButtonElement>(null)
  const latest = useRef<HTMLButtonElement>(null)

  const retryButton = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const tools = useRef<HTMLDivElement>(null)
  const restore = useRef<'history' | 'cancellation' | null>(null)
  const restoring = useRef<ReturnType<RunNavigation['arrive']>>(null)

  const displayed = 'displayed' in view ? view.displayed : undefined
  if (unlisted && displayed) {
    setObservedEnd(undefined)
    select(null)
    follow(null)
    setView({ kind: 'unlisted', reload: false, retry: false })
  }

  useLayoutEffect(() => {
    if (view.kind === 'unlisted') {
      navigation.clear()
      owned.current?.abort()
      owned.current = null
      moving.current = null
      returning.current = null
      restoring.current = null
      requested.current = null
      restore.current = 'history'
    }
    if (!displayed) return
    navigation.display({ cursor: displayed.cursor, selection })
    const position = restoring.current
    if (position && view.kind === 'ready' && !suspended) {
      restoring.current = null
      if (!position.selection || selection) window.scrollTo(0, position.offset)
    }
    return () => { navigation.display(null) }
  }, [displayed, view.kind, navigation, selection, suspended])

  useLayoutEffect(() => {
    if (view.kind === 'loading' || !restore.current) return
    const fromCancellation = restore.current === 'cancellation'
    restore.current = null
    if (suspended || document.querySelector('dialog[open]')) return
    if (fromCancellation) {
      if (document.activeElement === document.body) restoreFocus(document.getElementById('check-cleanup') ?? heading.current)
      return
    }
    const target = view.kind === 'ready' ? heading.current : retryButton.current ?? latest.current ?? heading.current
    target?.focus()
  }, [view, suspended])

  const stopPoll = useCallback(() => {
    if (!poll.current) return
    poll.current.abort()
    if (owned.current === poll.current) owned.current = null
    poll.current = null
    setPolling(false)
  }, [])

  const load = useCallback(async (cursor: string | null, action: 'read' | 'initial' | 'focus' | 'traverse' | 'cost' | 'poll' | 'result' = 'read') => {
    if (action !== 'poll') stopPoll()
    if (action === 'result' && owned.current) {
      owned.current.abort()
      owned.current = null
    }
    if (owned.current !== null) return
    const admitted = csrfToken()
    if (admitted !== marker) { expire(); return }
    const revalidate = action === 'focus'
    if (action === 'traverse') moving.current = { previous: requested.current, revalidating: false }
    if (moving.current && revalidate) moving.current.revalidating = true
    if (action === 'initial') {
      restoring.current = navigation.arrive()
      cursor = restoring.current?.cursor ?? null
      setUsage(restoring.current?.usage ?? false)
    }
    requested.current = cursor
    const quiet = cursor === null && (action === 'cost' || action === 'read' || action === 'result'
      || (action === 'traverse' && !returning.current))
    if (!revalidate && action !== 'poll') select(null)
    const request = new AbortController()
    owned.current = request
    if (action === 'poll') {
      poll.current = request
      setPolling(true)
    } else setView(previous => ({ kind: 'loading', revalidating: revalidate, quiet,
      displayed: 'displayed' in previous ? previous.displayed : undefined,
      reload: previous.kind === 'ready' || previous.reload,
      retry: previous.kind !== 'ready' && previous.retry }))
    const timer = quiet || action === 'poll' ? undefined : window.setTimeout(() => {
      if (owned.current === request) setView(view => view.kind === 'loading' && !view.displayed
        ? { ...view, label: 'Loading events…' } : view)
    }, 1000)
    request.signal.addEventListener('abort', () => { window.clearTimeout(timer) }, { once: true })
    const result = await readBrowserRunEvents({ namespace, run, cursor: requested.current, limit: 20, signal: request.signal },
      { marker, expire })
    window.clearTimeout(timer)
    if (request.signal.aborted || owned.current !== request) return
    owned.current = null
    if (poll.current === request) {
      poll.current = null
      setPolling(false)
    }
    moving.current = null
    const authorized = admitted === csrfToken()
    if (result.kind !== 'page' || !authorized) select(null)
    if (!authorized) { expire(); return }

    const active = document.activeElement
    restore.current = active && active === retryButton.current ? 'history' : null
    if (result.kind === 'page') {
      const finished = terminal(result.page.items)
      if (finished && active?.id === 'preview-cancellation' && inView(active)) restore.current = 'cancellation'
      if (finished) setObservedEnd(finished)
      if (action === 'read' || (finished && action !== 'result')) revise(value => value + 1)
      if (result.page.next_cursor === null && active && active === earlier.current) latest.current?.focus()
      const target = returning.current
      if (target) {
        returning.current = null
        follow(null)
        const confirmed = checkedSelection(result.page, target.selection)
        select(confirmed)
        if (confirmed) restoring.current = target
        else restore.current = 'history'
        const missing = target.selection.stepId ? changedStep : missingEvent
        setView({ kind: 'ready', displayed: { page: result.page, cursor }, checkingAccess: revalidate, missing: confirmed ? undefined : missing })
      } else {
        const position = restoring.current
        select(current => {
          if (typeof current === 'string') return current
          const before: Inspection | null = position?.selection ?? current
          const confirmed = checkedSelection(result.page, before)
          if (before && !confirmed) return before.stepId ? 'step-changed' : 'event-missing'
          return confirmed
        })
        setView({ kind: 'ready', displayed: { page: result.page, cursor }, checkingAccess: revalidate })
      }
    } else if (result.kind !== 'cancelled') {
      restoring.current = null
      const failure = historyFailure(result, cursor)
      if (failure.code === 'API005') navigation.clear()
      if (failure.code === 'API009') { expire(); return }
      if (!failure.retry) {
        setObservedEnd(undefined)
        requested.current = null
        returning.current = null
        follow(null)
      }
      if (active && (active === earlier.current || active === latest.current || active.closest('.history-layout, .open-run, .run-destination, .run-cost'))) {
        restore.current = 'history'
      }
      setView(failure)
    }
    if (revalidate || (result.kind === 'api-error' && result.error.error.code === 'API005')) refreshed()
    return result.kind === 'page' ? result.page.items : undefined
  }, [namespace, run, marker, expire, refreshed, navigation, stopPoll])

  useLayoutEffect(() => {
    let current = true
    const abort = () => { owned.current?.abort(); owned.current = null }
    const focus = () => {
      abort()
      flushSync(() => { void load(requested.current, 'focus') })
    }
    queueMicrotask(() => { if (current) void load(null, 'initial') })
    window.addEventListener('focus', focus)
    return () => { current = false; abort(); window.removeEventListener('focus', focus) }
  }, [load])

  const busy = view.kind === 'loading'
  const page = displayed?.page
  const historical = displayed?.cursor != null
  const interrupted = view.kind === 'ready' && !!view.stale
  const checking = view.kind === 'ready' && !!view.checkingAccess && access === 'checking'
  const quiet = busy && !!view.quiet && !!page
  const stale = (busy && !quiet) || checking || interrupted
  const finished = observedEnd !== undefined
  const cancelled = observedEnd === 'run.cancelled'
  const canPoll = !finished && !unlisted && !suspended && access !== 'checking' && access !== 'unavailable'
  const live = canPoll && !!page && !historical && !busy && !stale

  useLayoutEffect(() => {
    if (!live) return
    let timer: number | undefined
    const schedule = () => {
      window.clearTimeout(timer)
      if (document.visibilityState === 'visible') {
        timer = window.setTimeout(() => {
          if (document.visibilityState === 'visible') void load(null, 'poll')
        }, 2500)
      } else stopPoll()
    }
    schedule()
    document.addEventListener('visibilitychange', schedule)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', schedule)
      stopPoll()
    }
  }, [live, page, load, stopPoll])

  const syncResult = useCallback(() => load(null, 'result'), [load])
  const freshness = (attempt = false) => page && (stale || historical) && <div className="history-freshness" data-stale={stale}>
    {stale && <strong>{interrupted ? 'Stale history. Reload latest to check again.'
      : busy && !view.revalidating ? 'Stale history. Loading events…'
        : 'Stale history. Checking for updates…'}</strong>}
    {!attempt && (historical ? 'Earlier page · ' : 'Latest page · ')}Observed <HistoryTime timestamp={page.observed_at} />
  </div>
  const keepSummary = view.kind === 'ready' || quiet || (busy && view.revalidating)
  const source = page?.items.find(event => event.id === selection?.event)
  const inspectingStep = selection?.stepId ?? origin?.selection.stepId
  const showActions = (!source && !origin) || !!inspectingStep
  const cursor = page?.next_cursor
  const reload = view.kind === 'ready' || view.reload
  const retry = view.kind !== 'ready' && view.retry
  const initial = busy && reload === undefined

  const close = useCallback(() => {
    returning.current = null
    follow(null)
    select(null)
    if (!moving.current) return
    const { previous, revalidating } = moving.current
    requested.current = previous
    moving.current = null
    owned.current?.abort()
    owned.current = null
    setView(current => current.kind === 'loading' && current.displayed
      ? { kind: 'ready', displayed: current.displayed, stale: revalidating } : current)
    if (revalidating) refreshed()
  }, [refreshed])

  function startFollowing() {
    if (marker !== csrfToken()) { expire(); return }
    if (!displayed || !selection?.attempt) return
    follow({ usage, selection: { ...selection, attempt: selection.attempt }, cursor: displayed.cursor, offset: window.scrollY })
    select(null)
  }

  function reloadLatest() {
    if (busy) return
    returning.current = null
    if (!page) follow(null)
    void load(null, origin && page ? 'traverse' : 'read')
  }

  const destination = page && !suspended && <RunDestination namespace={namespace} run={run} busy={busy}
    visit={(target, offset) => {
      if (marker !== csrfToken()) { expire(); return false }
      return visit(target, offset)
    }} />

  const scope = { namespace, run, marker, expire }
  const inspectable = (view.kind === 'ready' || quiet) && !stale && !suspended
    && access !== 'checking' && access !== 'unavailable'
  const artifacts = inspectable && document.querySelector('meta[name="kora-artifacts"]')?.getAttribute('content') === 'enabled'
  const showCost = (view.kind === 'ready' && !stale) || quiet
  const cost = showCost && !suspended && !origin && <RunCost
    syncing={busy}
    syncHistory={!source && !historical ? () => { void load(null, 'cost') } : undefined}
    key={selection?.attempt}
    target={selection?.attempt ? { attempt: selection.attempt, node: selection.node } : undefined}
    namespace={namespace} run={run} marker={marker} expire={expire}
    denied={failure => {
      stopPoll()
      owned.current?.abort()
      owned.current = null
      navigation.clear()
      setObservedEnd(undefined)
      select(null)
      requested.current = null
      restore.current = 'history'
      setView({ ...historyFailure(failure), retry: false, reload: false, outcome: null,
        message: 'Access to this run was denied. Check your namespace access in Your session.' })
      refreshed()
    }} />

  return <>
    {!initial && <div className="timeline-actions">
      {reload && <button type="button" ref={latest} aria-disabled={busy}
        onClick={reloadLatest}>Reload latest</button>}
      <button type="button" onClick={signOut}>Sign out</button>
    </div>}
    {page && <div className="run-graph">
      <div className="run-version">
        <strong>{page.graph} v{page.graph_version_number}</strong>
        <code>{page.graph_version_id}</code>
      </div>
      <span className="refreshing" data-visible={quiet || polling}>Refreshing…</span>
      {showActions && !suspended && <div className="run-options">
        <button type="button" disabled={stale} onClick={() => { graphRuns(page.graph) }}>Graph runs</button>
        {inspectable && <RunVersion scope={scope} page={page} />}
        <button type="button" disabled={stale} onClick={() => { newRun(page.graph) }}>New run <span>on default</span></button>
      </div>}
    </div>}
    {showActions && destination && <div className="run-shortcuts">
      {cost && <button type="button" onClick={() => { restoreFocus(tools.current?.querySelector('button') ?? null) }}>
        {inspectable ? 'Cost and actions' : 'Run cost'} <span aria-hidden="true">↓</span>
      </button>}
      <button type="button" onClick={() => { restoreFocus(heading.current) }}>Events <span aria-hidden="true">↓</span></button>
      {destination}
    </div>}
    {page && <div className="page-freshness" aria-live={source || origin ? 'off' : 'polite'}>{freshness()}</div>}
    {inspection === 'step-changed' && <p className="review-prompt" role="status">{changedStep}</p>}
    {page && keepSummary && <RunSummary key={page.graph_version_id} graphVersion={page.graph_version_id}
      historical={historical} namespace={namespace} run={run} observedEnd={observedEnd}
      revision={revision} busy={busy} syncResult={syncResult} usage={usage}
      events={page.items} revokeReview={revokeReview}
      inspectStep={(event, stepId) => {
        if (marker !== csrfToken()) { expire(); return }
        select({ event: event.id, node: event.node_instance_id, recorded: event.attempt_id, attempt: null, stepId })
      }}
      access={(busy && !quiet) || interrupted ? 'refreshing' : access} marker={marker} expire={expire}
      inspecting={!inspectingStep && (!!source || !!origin)} />}
    <div ref={tools}>
      {!source && cost}
      {!source && !origin && page && inspectable && <div className="run-inspections" role="group" aria-label="Run inspection">
        <RunInputs scope={scope} page={page} />
        {artifacts && <RunArtifacts {...scope} />}
        <ActionStatus {...scope} />
        <RunCancellation {...scope} events={page.items} finished={finished} refresh={reloadLatest} uncertain={setUncertainCancellation} />
        {cancelled && <RunCleanup {...scope} uncertain={setUncertainCancellation} />}
      </div>}
      {uncertainCancellation && inspectable && !source && <p role="status">
        Cancellation delivery is unknown. {cancelled ? 'Check cleanup for this run.' : finished
          ? 'Reload latest to check the run status.' : 'Preview cancellation again to check this run.'}
      </p>}
    </div>
    <div className={initial ? 'timeline-loading' : !page ? 'history-failure' : undefined}>
      {!initial && <div className={page ? 'timeline-observed' : undefined}>
        <h2 ref={heading} tabIndex={-1}>Events</h2>
        {page && <>
          <span>{historical ? 'Earlier page' : 'Latest page'} · Newest first · {page.items.length} on this page</span>
          <span>Observed <HistoryTime timestamp={page.observed_at} /> · {localZone}</span>
        </>}
      </div>}
      <div className="history-notice" role="status" aria-atomic="true">
        {view.kind === 'failed' ? <Notice failure={view} canPoll={canPoll} />
          : view.kind === 'unlisted' ? 'This namespace is no longer in your session.'
            : busy ? view.label : view.missing ?? (inspection === 'event-missing' ? missingEvent
              : page?.items.length === 0 ? 'No events yet.' : null)}
      </div>
      {retry && <button type="button" ref={retryButton} aria-disabled={busy}
        onClick={() => { if (!busy) void load(requested.current) }}>Retry page</button>}
    </div>
    {page !== undefined && (page.items.length > 0 || origin) && <div className="history-layout">
      <div className="history-list">
        <ol aria-busy={busy} role="list" aria-label="Run events">
          {page.items.map(event => <EventRow key={event.id} event={event}
            selected={event.id === source?.id} busy={busy} inspect={next => {
              follow(null)
              select(next)
            }} />)}
        </ol>
        {!origin && cursor != null && <button type="button" ref={earlier} aria-disabled={busy}
          onClick={() => { if (!busy) void load(cursor) }}>Earlier events</button>}
      </div>
      {!suspended && source && selection && <EventInspector key={source.id} source={source} events={page.items}
        stepId={selection.stepId} freshness={freshness()} cost={cost}
        artifacts={artifacts && selection.attempt && <RunArtifacts key={selection.attempt}
          {...scope} attempt={selection.attempt} node={selection.node} />}
        finished={finished} attempt={selection.attempt} busy={busy} close={close} follow={startFollowing}
        choose={attempt => { select({ ...selection, attempt }) }}>
        {destination}
      </EventInspector>}
      {!suspended && origin && displayed && <AttemptHistory key={displayed.cursor} run={run}
        stepId={origin.selection.stepId} freshness={freshness(true)}
        attempt={origin.selection.attempt} openerId={origin.selection.event} events={page.items}
        latest={displayed.cursor === null} more={cursor != null} busy={busy}
        close={close} earlier={() => { if (cursor != null) void load(cursor, 'traverse') }}
        restart={reloadLatest} returnToEvent={() => {
          returning.current = origin
          void load(origin.cursor, 'traverse')
        }}>
        {artifacts && <RunArtifacts {...scope} attempt={origin.selection.attempt} node={origin.selection.node} />}
        {destination}
      </AttemptHistory>}
    </div>}
  </>
}

import { useCallback, useLayoutEffect, useRef, useState, type ReactNode, type Ref } from 'react'
import { flushSync } from 'react-dom'
import type { ListRunEventsResponse, RunEvent } from './api/generated/run-events'
import EventInspector, { Actor, AttemptHistory, EventDetails, EventKind, HistoryTime } from './EventInspector'
import { attemptOutcome, eventReason, failureReason, settlement, terminal, waitTimedOut } from './runStates'
import { stepKind } from './stepEvidence'
import Icon from './Icon'
import { shortId } from './identifiers'
import RunTools from './RunTools'
import RunIdentity from './RunIdentity'
import RunGraph from './RunGraph'
import { topologyEnabled, useTopology } from './useTopology'
import RunCost from './RunCost'
import RunPatches from './RunPatches'
import { useRunPatches } from './useRunPatches'
import RunReview from './RunReview'
import AttemptTrace from './AttemptTrace'
import type { Detail } from './api/artifacts'
import RunArtifacts from './RunArtifacts'
import { InputPreview, RunInputs, RunVersion } from './RunInputs'
import RunCancellation, { RunCleanup } from './RunCancellation'
import ActionStatus from './ActionStatus'
import './artifacts.css'
import RunDestination from './RunDestination'
import RunSummary, { type ResultAccess } from './RunSummary'
import { inView, restoreFocus, type GraphPosition, type RunNavigation, type Selection } from './runNavigation'
import { historyFailure } from './historyFailure'
import { csrfToken } from './api/currentSession'
import { readBrowserRunEvents, subgraphStop } from './api/runEvents'

const eventLimit = topologyEnabled ? 100 : 20
const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone

type Scope = { namespace: string; run: string }
type Failure = ReturnType<typeof historyFailure>
type DisplayedPage = { page: ListRunEventsResponse; cursor: string | null }
type Inspection = Selection & { stepId?: string; marker?: Pick<Selection, 'event' | 'recorded'> }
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
  const opening = page.items.find(item => item.id === selection.event)
  if (!opening || opening.node_instance_id !== selection.node || opening.attempt_id !== selection.recorded) return null
  const marker = selection.marker
  const source = marker ? page.items.find(item => item.id === marker.event) : opening
  if (!source || source.node_instance_id !== selection.node || (marker && source.attempt_id !== marker.recorded)) return null
  if (selection.stepId && source.kind !== 'branch.selected') {
    const latest = page.items.find(item => item.node_instance_id === selection.node && item.kind.startsWith('node.'))
    if (latest !== source) {
      if (!latest || !source.node_instance_id || !['node.waiting', 'node.queued', 'node.running', 'node.started'].includes(source.kind)
        || latest.id <= source.id || (source.node_path && latest.node_path && source.node_path !== latest.node_path)
        || (source.attempt_id && latest.attempt_id !== source.attempt_id)
        || (selection.attempt && selection.attempt !== latest.attempt_id)) return null
      return { ...selection, marker: { event: latest.id, recorded: latest.attempt_id } }
    }
  }
  if (selection.attempt === null || source.attempt_id === selection.attempt) return selection
  return source.node_instance_id !== null && page.items.some(item => item.node_instance_id === source.node_instance_id
    && item.attempt_id === selection.attempt) ? selection : null
}

type RowProps = {
  event: RunEvent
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

function EventRow({ event, selected, compact, busy, inspect }: RowProps) {
  const [expanded, toggle] = useState(false)
  const hasNode = event.node_instance_id !== null
  const inspectable = hasNode || event.attempt_id !== null
  const stopped = subgraphStop(event)
  const symbol = stopped ? 'error' : eventSymbol(event.kind)
  const ids = <>
    <code>{event.id}</code>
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

function ResultLink({ inspector, jump }: { inspector: boolean; jump: () => void }) {
  const [visible, update] = useState(false)
  const [focused, focus] = useState(false)
  useLayoutEffect(() => {
    const heading = document.getElementById('run-result')
    if (!heading || inspector) return
    const observer = new IntersectionObserver(([entry]) => { update(!!entry?.isIntersecting && entry.intersectionRatio === 1) },
      { rootMargin: '0px 0px -64px 0px', threshold: 1 })
    observer.observe(heading)
    return () => { observer.disconnect() }
  }, [inspector])
  return (!visible || focused) && <button className="graph-link" type="button" onClick={jump}
    onFocus={() => { focus(true) }} onBlur={() => { focus(false) }}>
    View run result <Icon name="arrow" size={15} />
  </button>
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
  submitting: boolean
  queues: ReactNode
  runHeading: Ref<HTMLHeadingElement>
  back: ReactNode
  expire: () => void
  refreshed: () => void
  revokeReview: () => void
  denyTranscripts: () => void
}

export default function RunTimeline({
  namespace, run, access, unlisted, marker, suspended, submitting, queues, runHeading, back, expire, refreshed,
  revokeReview, denyTranscripts, navigation, visit, graphRuns, newRun,
}: TimelineProps) {
  const [view, setView] = useState<View>({ kind: 'loading' })
  const [polling, setPolling] = useState(false)
  const poll = useRef<AbortController | null>(null)
  const [observedEnd, setObservedEnd] = useState<ReturnType<typeof terminal>>()
  const [revision, revise] = useState(0)
  const [usage, setUsage] = useState(false)
  const [inputsDenied, setInputsDenied] = useState(false)
  const [traceDenied, denyTrace] = useState(false)
  const [uncertainCancellation, setUncertainCancellation] = useState(false)
  const [inspection, select] = useState<Inspection | 'step-changed' | 'event-missing' | null>(null)
  const graph = useRef<() => GraphPosition>(null)
  const [finalAttempt, setFinalAttempt] = useState<string>()
  const [initialGraph, setInitialGraph] = useState<GraphPosition>()
  const [nodeFilter, filter] = useState<string | null>(null)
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
  const [tabs, setTabs] = useState<HTMLDivElement | null>(null)
  const [reviewSlot, setReviewSlot] = useState<HTMLDivElement | null>(null)
  const tools = useRef<HTMLDivElement>(null)
  const restore = useRef<'history' | 'cancellation' | 'step' | null>(null)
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
    navigation.display({ cursor: displayed.cursor, selection, graph: () => graph.current?.() })
    const position = restoring.current
    if (position && view.kind === 'ready' && !suspended) {
      restoring.current = null
      if (!position.selection || selection) window.scrollTo(0, position.offset)
    }
    return () => { navigation.display(null) }
  }, [displayed, view.kind, navigation, selection, suspended])

  useLayoutEffect(() => {
    if (view.kind === 'loading' || !restore.current) return
    const mode = restore.current
    restore.current = null
    if (suspended || document.querySelector('dialog[open]')) return
    if (mode === 'cancellation') {
      if (document.activeElement === document.body) restoreFocus(document.getElementById('check-cleanup') ?? heading.current)
      return
    }
    if (mode === 'step') {
      const active = document.activeElement
      if (!active || active === document.body || active.id === 'step-title' || active.closest('.step-paging')) {
        restoreFocus(document.getElementById('step-title') ?? heading.current)
      }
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

  const onAccessLost = useCallback(() => {
    flushSync(() => {
      if (marker !== csrfToken()) expire()
      else denyTrace(true)
    })
  }, [marker, expire])

  const load = useCallback(async (
    cursor: string | null,
    action: 'read' | 'initial' | 'focus' | 'traverse' | 'cost' | 'poll' | 'result' = 'read',
    fromStep = false,
  ) => {
    if (action !== 'poll') stopPoll()
    if (action === 'result' && owned.current) {
      owned.current.abort()
      owned.current = null
    }
    if (owned.current !== null) return
    const admitted = csrfToken()
    if (admitted !== marker) { expire(); return }
    const revalidate = action === 'focus'
    if (revalidate) {
      setInputsDenied(false)
      denyTrace(false)
      setInitialGraph(undefined)
    }
    if (action === 'traverse') moving.current = { previous: requested.current, revalidating: false }
    if (moving.current && revalidate) moving.current.revalidating = true
    if (action === 'initial') {
      restoring.current = navigation.arrive()
      cursor = restoring.current?.cursor ?? null
      setInitialGraph(restoring.current?.graph)
      setUsage(restoring.current?.usage ?? false)
    }
    if (requested.current !== cursor) filter(null)
    requested.current = cursor
    const quiet = !fromStep && cursor === null && (action === 'cost' || action === 'read' || action === 'result'
      || (action === 'traverse' && !returning.current))
    if (!revalidate && action !== 'poll') select(null)
    const request = new AbortController()
    owned.current = request
    let keepStepFocus = fromStep
    const movedFocus = (event: FocusEvent) => {
      if (!(event.target instanceof Element) || !event.target.closest('.step-paging')) keepStepFocus = false
    }
    const cleanupFocus = () => {
      if (fromStep) document.removeEventListener('focusin', movedFocus, true)
    }
    if (fromStep) document.addEventListener('focusin', movedFocus, true)
    const stepFocusEligible = () => {
      const active = document.activeElement
      return keepStepFocus && (!active || active === document.body || active.id === 'step-title' || !!active.closest('.step-paging'))
    }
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
    request.signal.addEventListener('abort', () => {
      window.clearTimeout(timer)
      cleanupFocus()
    }, { once: true })
    const finishPoll = () => {
      if (poll.current !== request) return
      poll.current = null
      setPolling(false)
    }
    const fail = (failure: Failure) => {
      restoring.current = null
      if (!failure.retry) {
        setObservedEnd(undefined)
        requested.current = null
        returning.current = null
        follow(null)
      }
      const active = document.activeElement
      if ((active && (active === earlier.current || active === latest.current || active === retryButton.current
        || active.closest('.history-layout, .open-run, .run-destination, .run-cost')))
        || stepFocusEligible()) {
        restore.current = 'history'
      }
      setView(failure)
    }
    const onDenied = (requestId: string | null) => {
      if (owned.current !== request || request.signal.aborted) return
      cleanupFocus()
      if (admitted !== csrfToken()) { expire(); return }
      moving.current = null
      navigation.clear()
      flushSync(() => {
        finishPoll()
        select(null)
        fail(historyFailure({ kind: 'denied', requestId }))
        refreshed()
      })
    }
    const result = await readBrowserRunEvents({ namespace, run, cursor: requested.current, limit: eventLimit, signal: request.signal },
      { marker, expire, onDenied, onAccessLost })
    window.clearTimeout(timer)
    cleanupFocus()
    if (request.signal.aborted || owned.current !== request) return
    owned.current = null
    finishPoll()
    moving.current = null
    const authorized = admitted === csrfToken()
    if (result.kind !== 'page' || !authorized) select(null)
    if (!authorized) { expire(); return }

    if (result.kind === 'denied' || (result.kind === 'api-error' && result.status === 403)) {
      if (stepFocusEligible()) restore.current = 'history'
      setView(historyFailure(result))
      return
    }
    if (result.kind === 'page') {
      const active = document.activeElement
      restore.current = active && active === retryButton.current ? 'history' : stepFocusEligible() ? 'step' : null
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
        const linked = action === 'initial' && result.page.items.find(item => item.attempt_id && '#' + item.attempt_id === window.location.hash)
        select(current => {
          if (typeof current === 'string') return current
          const before: Inspection | null = position?.selection ?? current ?? (linked ? {
            event: linked.id, node: linked.node_instance_id, recorded: linked.attempt_id, attempt: linked.attempt_id,
          } : null)
          const confirmed = checkedSelection(result.page, before)
          if (before && !confirmed) return before.stepId ? 'step-changed' : 'event-missing'
          return confirmed
        })
        setView({ kind: 'ready', displayed: { page: result.page, cursor }, checkingAccess: revalidate })
      }
    } else if (result.kind !== 'cancelled') {
      const failure = historyFailure(result, cursor)
      if (failure.code === 'API009') { expire(); return }
      fail(failure)
    }
    if (revalidate) refreshed()
    return result.kind === 'page' ? result.page.items : undefined
  }, [namespace, run, marker, expire, refreshed, navigation, stopPoll, onAccessLost])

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
  const selectedEvent = selection?.marker?.event ?? selection?.event
  const source = page?.items.find(event => event.id === selectedEvent)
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

  const destination = page && !suspended && <RunDestination namespace={namespace} run={run} busy={busy || submitting}
    visit={(target, offset) => {
      if (marker !== csrfToken()) { expire(); return false }
      return visit(target, offset)
    }} />

  const resultDenied = useCallback(() => {
    denyTrace(true)
    revokeReview()
  }, [revokeReview])
  const scope = { namespace, run, marker, expire, onAccessLost }
  const permitted = !suspended && access !== 'checking' && access !== 'unavailable'
  const inspectable = permitted && (view.kind === 'ready' || quiet) && !stale
  const paging = busy && !!page && !view.revalidating && !quiet
  const topology = useTopology(scope, page, inspectable || (permitted && paging))
  useLayoutEffect(() => {
    if (initialGraph && graph.current) setInitialGraph(undefined)
  }, [initialGraph, topology.definition])
  const filtered = topology.definition && !origin && nodeFilter && page?.items.some(item => item.node_instance_id === nodeFilter)
    ? nodeFilter : null
  if (nodeFilter && !filtered) filter(null)
  const visibleEvents = filtered ? page?.items.filter(event => event.node_instance_id === filtered) : page?.items
  const missingGraph = topology.failure?.status === 404 && topology.failure.code === 'API001'
  const artifacts = inspectable && document.querySelector('meta[name="kora-artifacts"]')?.getAttribute('content') === 'enabled'
  const completion = artifacts && page && !historical && (live || finished)
    ? page.items.find(event => (event.kind.startsWith('node.') && settlement(event))
      || (event.kind === observedEnd && !event.node_instance_id && !event.attempt_id))?.id : undefined
  const canReadInputs = access !== 'denied' && !inputsDenied
  const denyInputs = () => { setInputsDenied(true) }
  const compare = artifacts && canReadInputs && !!page
  const artifactScope = { ...scope, denyInputs: canReadInputs ? denyInputs : undefined,
    compareInputs: (item: Detail) => compare && <RunInputs scope={scope} page={page} compare={item} deny={denyInputs} /> }
  function denyHistory(failure: Parameters<typeof historyFailure>[0]) {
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
  }

  const success = page?.items.find(event => event.attempt_id
    && (event.kind === 'attempt.succeeded' || event.kind === 'node.succeeded'))?.attempt_id
  const patches = useRunPatches(scope, inspectable && !unlisted
    && !!(success || finished || historical || cursor), success ?? undefined, revision,
    () => { denyHistory({ kind: 'denied', requestId: null }) })
  const patchProps = { scope, result: patches.result, allowed: canReadInputs && !traceDenied,
    deny: () => { denyTranscripts(); patches.refresh() } }

  function attemptTools(attempt: string, node: string | null) {
    if (!inspectable) return null
    return <>
      <RunPatches {...patchProps} attempt={attempt} />
      {artifacts && <RunArtifacts key={attempt} {...artifactScope} attempt={attempt} node={node} />}
      {compare && <RunArtifacts key={JSON.stringify([attempt, page.graph, page.graph_version_id, page.graph_version_number])}
        {...scope} attempt={attempt} node={node}
        denyInputs={denyInputs} comparison={{ page, render: (item, json) => <InputPreview run={run} compare={item} json={json} /> }} />}
      {canReadInputs && !traceDenied
        ? <AttemptTrace key={'trace-' + attempt} scope={scope} attempt={attempt} denied={denyTranscripts} />
        : <p className="attempt-context" id="trace-denied" tabIndex={-1} aria-live="polite">
          Transcripts access required to inspect attempt trace.
        </p>}
    </>
  }
  const showCost = (view.kind === 'ready' && !stale) || quiet
  const cost = showCost && !suspended && !origin && <RunCost
    syncing={busy}
    syncHistory={!source && !historical ? () => { void load(null, 'cost') } : undefined}
    key={selection?.attempt}
    target={selection?.attempt ? { attempt: selection.attempt, node: selection.node } : undefined}
    {...scope}
    denied={denyHistory} />

  function jump(target: 'Result' | 'Inputs' | 'Artifacts' | 'Actions' | 'Version') {
    if (source) flushSync(close)
    if (target === 'Result') {
      const result = document.getElementById('run-result')
      result?.focus({ preventScroll: true })
      result?.scrollIntoView({ block: 'start' })
      return
    }
    const button = tools.current?.querySelector<HTMLButtonElement>(`[data-inspect="${target}"]`)
    restoreFocus(button ?? null)
    button?.click()
  }

  function stepActions(event: RunEvent, attempt?: string | null, inspector = false) {
    if (!inspectable || origin || (attempt && attempt !== event.attempt_id)) return null
    if (event.kind === 'node.succeeded' && event.attempt_id === finalAttempt) {
      return <ResultLink inspector={inspector} jump={() => { jump('Result') }} />
    }
    if (event.kind !== 'node.failed') return null
    const items = page?.items ?? []
    const reason = failureReason(event, items)
    const stepReason = eventReason(event)
    const kind = stepKind(topology.definition, event.node_path)
    const attemptFailure = event.attempt_id ? attemptOutcome(items, event.attempt_id) : null
    const nonzero = attemptFailure?.state === 'failed' && attemptFailure.reason === 'nonzero_exit'
    let guidance: ReactNode = 'Check the events for this step.'
    let checkExternalActions = false
    if (reason === 'artifact_invalid') {
      guidance = <>The step output failed validation. Check {canReadInputs && 'the run inputs and '}the step’s output schema.</>
    } else if (reason === 'missing_message_id') {
      guidance = 'A required ID is missing. For Merge, compare the IDs in the input named by coverage '
        + 'with the combined IDs from the other inputs.'
    } else if (attemptFailure?.state === 'failed' && attemptFailure.reason === 'harness_error') {
      guidance = 'The attempt failed with a harness error. Check the attempt outcome and any available records for this step.'
    } else if (
      nonzero && (stepReason == null || stepReason === 'command_failed' || stepReason === 'nonzero_exit')
    ) {
      guidance = kind === 'command'
        ? 'The command exited with a nonzero status. Command output is not recorded in attempt trace. '
          + 'Review the command profile and code before reproducing manually in isolation using the recorded revision if present.'
        : 'The step process exited with a nonzero status. Check the step events and any saved records for this step.'
    } else if (waitTimedOut(event, items)) {
      guidance = 'The wait for an event timed out. A late signal cannot resume this step.'
    } else if (kind === 'command' && reason === 'command_failed') {
      checkExternalActions = true
    }
    return <div className="step-actions">
      <p>{guidance}</p>
      {canReadInputs && <button type="button" aria-haspopup="dialog" onClick={() => { jump('Inputs') }}>Run inputs</button>}
      {inspector && artifacts && <button type="button" aria-haspopup="dialog" onClick={() => { jump('Artifacts') }}>Run artifacts</button>}
      {checkExternalActions && <button type="button" aria-haspopup="dialog" onClick={() => { jump('Actions') }}>Check external actions</button>}
    </div>
  }

  function inspectNode(event: RunEvent, stepId?: string) {
    if (marker !== csrfToken()) { expire(); return }
    follow(null)
    select({ event: event.id, node: event.node_instance_id, recorded: event.attempt_id, attempt: null, stepId })
  }

  function historyNotice() {
    if (view.kind === 'failed') return <Notice failure={view} canPoll={canPoll} />
    if (view.kind === 'unlisted') return 'This namespace is no longer in your session.'
    if (busy) return view.label
    const missing = view.missing
    if (missing != null) return missing
    if (inspection === 'event-missing') return missingEvent
    return page?.items.length === 0 ? 'No events yet.' : null
  }

  const commands = !source && !origin && page && inspectable
  const more = !source && !origin && page && !suspended
  const stepPaging = !source && !origin && !selection && (inspectable || (permitted && paging))
  return <>
    <div className="run-graph run-header">
      <RunIdentity run={run} page={page} historical={historical} observedEnd={observedEnd}
        finalAttempt={finalAttempt} heading={runHeading} back={back} inspect={commands ? () => { jump('Version') } : undefined} />
      {!initial && <div className="timeline-actions">
        <span className="refreshing" data-visible={quiet || polling}>Refreshing…</span>
        {reload && <button type="button" ref={latest} aria-label="Reload latest" title="Reload latest"
          aria-disabled={busy} onClick={reloadLatest}><Icon name="refresh" /></button>}
        {page && showActions && !suspended && <button className="primary" type="button" disabled={stale || submitting}
          onClick={() => { newRun(page.graph) }}><Icon name="play" />New run <span>on default</span></button>}
      </div>}
    </div>
    {more && cost && <button type="button" className="skip-tools" onClick={() => {
      const button = tools.current?.querySelector<HTMLButtonElement>('[data-inspect="Cost"]')
      restoreFocus(button?.getClientRects().length ? button : document.getElementById('more-actions'))
    }}>Skip to run tools</button>}
    {page && <div className="page-freshness" aria-live={source || origin ? 'off' : 'polite'}>{freshness()}</div>}
    {inspection === 'step-changed' && <p className="review-prompt" role="status">{changedStep}</p>}
    {topology.loading && <p className="graph-notice" role="status">Loading graph…</p>}
    {topology.failure && <div className="graph-notice" role="status">
      {topology.failure.status === 503 && topology.failure.code === 'API011'
        ? 'The graph service is temporarily busy' : 'Graph unavailable'} ({topology.failure.code}).
      {missingGraph && ' The catalog has no map for this version. It may be an unpublished candidate.'}
      {' '}Recorded events are still available.
      {topology.failure.requestId && <span>Request <code>{topology.failure.requestId}</code></span>}
      {topology.failure.errorRequestId && topology.failure.errorRequestId !== topology.failure.requestId
        && <span>Error request <code>{topology.failure.errorRequestId}</code></span>}
      {!missingGraph && <button type="button" onClick={topology.retry}>Retry graph</button>}
    </div>}
    <div className="run-workspace" data-mapped={!!topology.definition}>
      <RunTools ref={tools} tabs={setTabs} review={setReviewSlot} destination={more && destination} cost={!source && cost} inspections={commands && <>
        {canReadInputs && <RunInputs scope={scope} page={page} deny={denyInputs} />}
        {artifacts && <RunArtifacts {...artifactScope} completion={completion} />}
        <ActionStatus {...scope} />
      </>}>
        {more && <>
          {commands && <RunVersion scope={scope} page={page} />}
          <button type="button" disabled={stale || submitting} onClick={() => { graphRuns(page.graph) }}>
            <Icon name="runs" />Runs for this graph
          </button>
          <button type="button" onClick={() => { restoreFocus(heading.current) }}><Icon name="history" />Events</button>
          {commands && <>
            <RunCancellation {...scope} events={page.items} finished={finished} refresh={reloadLatest} uncertain={setUncertainCancellation} />
            {cancelled && <RunCleanup {...scope} uncertain={setUncertainCancellation} />}
          </>}
        </>}
      </RunTools>
      {uncertainCancellation && inspectable && !source && <p className="delivery-warning" role="status">
        Cancellation delivery is unknown. {cancelled ? 'Check cleanup for this run.' : finished
          ? 'Reload latest to check the run status.' : 'Preview cancellation again to check this run.'}
      </p>}
      {page && topology.definition && <RunGraph tabs={tabs} key={page.graph_version_id} definition={topology.definition}
        ref={graph} version={page.graph_version_id} initial={initialGraph?.version === page.graph_version_id ? initialGraph : undefined}
        events={page.items} finished={finished} historical={historical} partial={historical || !!cursor}
        queues={queues} paging={paging} busy={busy} inspect={inspectNode} stepActions={stepActions}
        earlierPage={stepPaging && cursor != null ? () => { if (!busy) void load(cursor, 'read', true) } : undefined}
        latestPage={stepPaging && historical ? () => { if (!busy) { returning.current = null; void load(null, 'read', true) } } : undefined}
        filtered={filtered} filter={filter} />}
      <div className="run-report">
        {page && !source && !origin && inspectable && !historical && !unlisted &&
          <RunReview slot={reviewSlot} key={namespace + run + page.graph_version_id + marker + access} {...scope} version={page.graph_version_id} visit={visit} />}
        <RunPatches {...patchProps} />
        {page && keepSummary && <RunSummary mapped={!!topology.definition} key={page.graph_version_id} graphVersion={page.graph_version_id}
          historical={historical} namespace={namespace} run={run} observedEnd={observedEnd}
          revision={revision} busy={busy} syncResult={syncResult} usage={usage}
          events={page.items} revokeReview={resultDenied} onAccessLost={onAccessLost}
          inspectStep={inspectNode} setFinalAttempt={setFinalAttempt}
          access={(busy && !quiet) || interrupted ? 'refreshing' : access} marker={marker} expire={expire}
          inspecting={!inspectingStep && (!!source || !!origin)} />}
      </div>
      <div className="run-evidence">
        <div className={initial ? 'timeline-loading' : !page ? 'history-failure' : undefined}>
          {!initial && <div className={page ? 'timeline-observed' : undefined}>
            <h2 ref={heading} tabIndex={-1}>Events</h2>
            {page && <>
              <span>{historical ? 'Earlier page' : 'Latest page'} · Newest first · {filtered && <>{visibleEvents?.length} of </>}{page.items.length} on this page</span>
              <span>Observed <HistoryTime timestamp={page.observed_at} /> · {localZone}</span>
            </>}
          </div>}
          <div className="history-notice" role="status" aria-atomic="true">
            {historyNotice()}
          </div>
          {retry && <button type="button" ref={retryButton} aria-disabled={busy}
            onClick={() => { if (!busy) void load(requested.current) }}>Retry page</button>}
        </div>
        {page !== undefined && (page.items.length > 0 || origin) && <div className="history-layout">
          <div className="history-list">
            {filtered && <div className="event-filter">
              <span>Filtered by instance</span><code title={filtered}>{visibleEvents?.find(event => event.node_path)?.node_path ?? shortId(filtered)}</code>
              <span>Only recorded events on this page. Inspect a step to follow an attempt.</span>
              <button type="button" onClick={() => { filter(null); heading.current?.focus() }}>Clear filter</button>
            </div>}
            {topology.definition && <div className="event-labels" aria-hidden="true">
              <span>Time</span><span>Event</span><span>Step</span><span>Details</span>
            </div>}
            <ol aria-busy={busy} role="list" aria-label="Run events">
              {visibleEvents?.map(event => <EventRow key={event.id} event={event}
                compact={!!topology.definition}
                selected={event.id === source?.id} busy={busy} inspect={next => {
                  follow(null)
                  select(next)
                }} />)}
            </ol>
            {!origin && cursor != null && <button type="button" ref={earlier} aria-disabled={busy}
              onClick={() => { if (!busy) void load(cursor) }}>Earlier events</button>}
          </div>
          {!suspended && source && selection && <EventInspector key={selection.stepId ?? source.id} source={source} events={page.items}
            stepActions={stepActions(source, selection.attempt, true)} stepId={selection.stepId} freshness={freshness()} cost={cost}
            attemptTools={selection.attempt && attemptTools(selection.attempt, selection.node)}
            finished={finished} attempt={selection.attempt} busy={busy} close={close} follow={startFollowing}
            choose={attempt => { select({ ...selection, attempt }) }}>
            {destination}
          </EventInspector>}
          {!suspended && origin && displayed && <AttemptHistory key={displayed.cursor} run={run}
            attemptTools={attemptTools(origin.selection.attempt, origin.selection.node)}
            stepId={origin.selection.stepId} freshness={freshness(true)}
            attempt={origin.selection.attempt} openerId={origin.selection.event} events={page.items}
            latest={displayed.cursor === null} more={cursor != null} busy={busy}
            close={close} earlier={() => { if (cursor != null) void load(cursor, 'traverse') }}
            restart={reloadLatest} returnToEvent={() => {
              returning.current = origin
              void load(origin.cursor, 'traverse')
            }}>
            {destination}
          </AttemptHistory>}
        </div>}
      </div>
    </div>
  </>
}

import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { csrfToken } from './api/currentSession'
import type { ListRunEventsResponse, RunEvent } from './api/generated/run-events'
import { historyFailure } from './historyFailure'
import { checkedSelection, exactEvent, type Inspection } from './runInspection'
import type { GraphPosition, RunNavigation } from './runNavigation'
import { terminal } from './runStates'
import type { ResultAccess } from './RunSummary'
import { useHistoryFocus } from './useHistoryFocus'
import { useHistoryRefresh, useHistoryRequests, type HistoryAction } from './useHistoryRequests'
import type { EventScope, useRunOverview } from './useRunOverview'

type DisplayedPage = { page: ListRunEventsResponse; cursor: string | null }
type Origin = { cursor: string | null; selection: Inspection & { attempt: string }; offset: number }
type InspectionState = Inspection | Origin | 'step-changed' | 'event-missing' | null
type Failure = ReturnType<typeof historyFailure>
type View =
  | { kind: 'loading'; displayed?: DisplayedPage; revalidating?: boolean; quiet?: boolean; label?: string; reload?: boolean; retry?: boolean }
  | { kind: 'ready'; displayed: DisplayedPage; missing?: string; stale?: boolean; checkingAccess?: boolean }
  | { kind: 'unlisted'; reload: false; retry: false }
  | Failure

export const changedStep = 'The selected step or attempt has changed. Inspect the step again.'
export const missingEvent = 'The inspected event or its attempt is no longer on this page.'

type Access = { access: ResultAccess; suspended: boolean; unlisted: boolean }

function pageStatus(view: View, observedEnd: ReturnType<typeof terminal>, { access, suspended, unlisted }: Access) {
  const displayed = 'displayed' in view ? view.displayed : undefined
  const historical = displayed?.cursor != null
  const busy = view.kind === 'loading'
  const quiet = busy && !!view.quiet && !!displayed
  const interrupted = view.kind === 'ready' && !!view.stale
  const checking = view.kind === 'ready' && view.checkingAccess && access === 'checking'
  const loading = busy && !quiet
  const stale = interrupted ? 'interrupted' : loading && !view.revalidating ? 'loading'
    : loading || checking ? 'checking' : undefined
  const permitted = !suspended && access !== 'checking' && access !== 'unavailable'
  const finished = observedEnd !== undefined
  const canPoll = !finished && !unlisted && permitted
  const keepSummary = view.kind === 'ready' || quiet || (busy && view.revalidating)
  const live = canPoll && !!displayed && !historical && !busy && !stale
  const current = (view.kind === 'ready' || quiet) && !stale
  const paging = stale === 'loading' && !!displayed
  const reload = view.kind === 'ready' || view.reload
  return {
    displayed, live, quiet, reload,
    display: { page: displayed?.page, historical, busy, stale, finished, observedEnd },
    notice: { view, canPoll, initial: busy && reload === undefined },
    availability: {
      summary: keepSummary ? (loading || interrupted ? 'refreshing' : access) : undefined,
      cost: current && !suspended,
      inspectable: current && permitted,
      evidence: !unlisted && permitted && (current || paging) ? displayed?.page : undefined,
      followCompletions: !historical && (live || finished),
      paging,
    },
  } as const
}

function useHistoryPosition({ marker, expire }: EventScope, navigation: RunNavigation,
  displayed: DisplayedPage | undefined, view: View, suspended: boolean) {
  const graph = useRef<() => GraphPosition>(null)
  const [initialGraph, setInitialGraph] = useState<GraphPosition>()
  const [usage, setUsage] = useState(false)
  const [inspection, inspect] = useState<InspectionState>(null)
  const current = typeof inspection === 'string' ? null : inspection
  const selection = current && 'event' in current ? current : null
  const origin = current && 'selection' in current ? current : null
  const selectedEvent = selection?.marker?.event ?? selection?.event
  const source = displayed?.page.items.find(event => event.id === selectedEvent)
  const active = !!source || !!origin
  const restoring = useRef<{ offset: number; selection: Inspection | null } | null>(null)

  useLayoutEffect(() => {
    if (view.kind === 'unlisted') {
      navigation.clear()
      restoring.current = null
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

  const attachGraph = useCallback((read: (() => GraphPosition) | null) => {
    graph.current = read
    if (read) setInitialGraph(undefined)
  }, [])

  const arrive = useCallback(() => {
    const position = navigation.arrive()
    restoring.current = position
    setInitialGraph(position?.graph)
    setUsage(position?.usage ?? false)
    return position?.cursor ?? null
  }, [navigation])

  const clearSelection = useCallback(() => {
    inspect(current => current && typeof current === 'object' && 'selection' in current ? current : null)
  }, [])

  const discardPosition = useCallback((retry: boolean) => {
    restoring.current = null
    if (!retry) inspect(null)
  }, [])

  const confirm = useCallback((page: ListRunEventsResponse, target: Origin | null,
    linked: Inspection | undefined, focusHistory: () => void) => {
    const requested = target?.selection ?? linked
    if (requested) {
      const confirmed = checkedSelection(page, requested)
      if (!confirmed) focusHistory()
      if (!target) {
        inspect(confirmed ?? 'event-missing')
        return
      }
      inspect(confirmed)
      if (confirmed) restoring.current = target
      else return requested.stepId ? changedStep : missingEvent
    } else {
      const saved = restoring.current?.selection
      inspect(current => {
        if (typeof current === 'string' || (current && 'selection' in current)) return current
        const before = saved ?? current
        if (!before) return null
        return checkedSelection(page, before) ?? (before.stepId ? 'step-changed' : 'event-missing')
      })
    }
  }, [])

  function startFollowing() {
    if (marker !== csrfToken()) { expire(); return }
    if (!displayed || !selection?.attempt) return
    inspect({ selection: { ...selection, attempt: selection.attempt }, cursor: displayed.cursor, offset: window.scrollY })
  }

  function inspectNode(event: RunEvent, stepId?: string) {
    if (marker !== csrfToken()) { expire(); return }
    inspect({ event: event.id, node: event.node_instance_id, recorded: event.attempt_id, attempt: null, stepId })
  }

  const inspectEvent: (event: Inspection | null) => void = inspect
  const position = {
    selection, origin, source, active, inspectNode, startFollowing,
    issue: typeof inspection === 'string' ? inspection : null,
    inspecting: active && !(selection?.stepId ?? origin?.selection.stepId),
    choose: (attempt: string | null) => { if (selection) inspect({ ...selection, attempt }) },
    inspect: inspectEvent,
  }
  return { position, graph: { attachGraph, initial: initialGraph }, usage,
    arrive, confirm, discardPosition, inspect, clearSelection, setInitialGraph }
}

type Options = Access & { navigation: RunNavigation; refreshed: () => void; recheck: () => void }

export function useRunHistory(scope: EventScope, options: Options) {
  const { navigation, suspended, unlisted, refreshed, recheck } = options
  const { expire, marker } = scope
  const [view, setView] = useState<View>({ kind: 'loading' })
  const [observedEnd, setObservedEnd] = useState<ReturnType<typeof terminal>>()
  const [revision, revise] = useState(0)
  const [nodeFilter, filter] = useState<string | null>(null)
  const returning = useRef<Origin | null>(null)
  const moving = useRef<{ previous: string | null; revalidating: boolean } | null>(null)
  const requested = useRef<string | null>(null)
  const requests = useHistoryRequests(scope)
  const { begin, abort, stopPoll } = requests
  const status = pageStatus(view, observedEnd, options)
  const { page, busy } = status.display
  const { position, graph, usage, inspect, clearSelection, arrive, confirm, discardPosition, setInitialGraph } =
    useHistoryPosition(scope, navigation, status.displayed, view, suspended)
  const { origin } = position
  if (unlisted && page) {
    setObservedEnd(undefined)
    inspect(null)
    setView({ kind: 'unlisted', reload: false, retry: false })
  }
  useLayoutEffect(() => {
    if (view.kind !== 'unlisted') return
    abort()
    returning.current = null
    moving.current = null
    requested.current = null
  }, [view.kind, abort])

  const { focusHistory, trackFocus, ...focus } = useHistoryFocus(view, suspended)

  const prepare = useCallback((cursor: string | null, action: HistoryAction, fromStep: boolean) => {
    if (action === 'focus') {
      recheck()
      setInitialGraph(undefined)
      if (moving.current) moving.current.revalidating = true
    }
    if (action === 'traverse') moving.current = { previous: requested.current, revalidating: false }
    if (requested.current !== cursor || typeof action === 'object') filter(null)
    requested.current = cursor
    if (action === 'poll') return
    if (action !== 'focus') clearSelection()
    const quiet = !fromStep && cursor === null && (action === 'cost' || action === 'read' || action === 'result'
      || (action === 'traverse' && !returning.current))
    setView(previous => ({ kind: 'loading', revalidating: action === 'focus', quiet,
      displayed: 'displayed' in previous ? previous.displayed : undefined,
      reload: previous.kind === 'ready' || previous.reload,
      retry: previous.kind !== 'ready' && previous.retry }))
    if (!quiet) return () => {
      setView(view => view.kind === 'loading' && !view.displayed ? { ...view, label: 'Loading events…' } : view)
    }
  }, [recheck, setInitialGraph, clearSelection])

  const load = useCallback(async (cursor: string | null, action: HistoryAction = 'read', fromStep = false) => {
    const request = begin(action)
    if (!request) return
    if (action === 'initial') cursor = arrive()
    const delayed = prepare(cursor, action, fromStep)
    const tracked = trackFocus(fromStep, request.signal)
    const target = typeof action === 'object' ? action : undefined
    const fail = (failure: Failure) => {
      discardPosition(failure.retry)
      if (!failure.retry) {
        setObservedEnd(undefined)
        returning.current = null
        requested.current = null
      }
      tracked.failed(target)
      setView(failure)
    }
    const onDenied = (requestId: string | null) => {
      tracked.release()
      moving.current = null
      navigation.clear()
      fail(historyFailure({ kind: 'denied', requestId }))
      refreshed()
    }
    const read = await request.read(cursor, onDenied, delayed)
    tracked.release()
    if (!request.finish()) return
    moving.current = null
    const { result } = read
    const authorized = marker === csrfToken()
    if (result.kind !== 'page' || !authorized) clearSelection()
    if (!authorized) { expire(); return }
    if (result.kind === 'denied' || (result.kind === 'api-error' && result.status === 403)) {
      tracked.denied()
      setView(historyFailure(result))
      return
    }
    if (result.kind === 'page') {
      const { page } = result
      requested.current = read.cursor
      const finished = read.latestEnd ?? terminal(page.items)
      tracked.ready(!!finished, page.next_cursor === null)
      if (finished) setObservedEnd(finished)
      if (action === 'read' || (finished && action !== 'result')) revise(value => value + 1)
      const missing = confirm(page, returning.current, target ?? read.linked, focusHistory) ?? read.missing
      returning.current = null
      setView({ kind: 'ready', displayed: { page, cursor: read.cursor }, checkingAccess: action === 'focus', missing })
    } else if (result.kind !== 'cancelled') {
      const failure = historyFailure(result, cursor)
      if (failure.code === 'API009') { expire(); return }
      fail(failure)
    }
    if (action === 'focus') refreshed()
    return result.kind === 'page' ? result.page.items : undefined
  }, [begin, arrive, prepare, trackFocus, discardPosition, navigation, clearSelection, refreshed, marker, expire, confirm, focusHistory])

  useHistoryRefresh(status.live ? page : undefined, requested, load, requests)
  const syncResult = useCallback(() => load(null, 'result'), [load])
  const close = useCallback(() => {
    returning.current = null
    inspect(null)
    if (!moving.current) return
    const { previous, revalidating } = moving.current
    requested.current = previous
    moving.current = null
    abort()
    setView(current => current.kind === 'loading' && current.displayed
      ? { kind: 'ready', displayed: current.displayed, stale: revalidating } : current)
    if (revalidating) refreshed()
  }, [abort, refreshed, inspect])

  function reloadLatest(fromStep = false) {
    if (busy) return
    returning.current = null
    if (!page) inspect(null)
    void load(null, origin && page ? 'traverse' : 'read', fromStep)
  }

  function returnToEvent() {
    if (!origin) return
    returning.current = origin
    void load(origin.cursor, 'traverse')
  }

  function denyHistory(failure: Parameters<typeof historyFailure>[0]) {
    stopPoll()
    abort()
    navigation.clear()
    setObservedEnd(undefined)
    clearSelection()
    requested.current = null
    focusHistory()
    setView({ ...historyFailure(failure), retry: false, reload: false, outcome: null,
      message: 'Access to this run was denied. Check your namespace access in Your session.' })
    refreshed()
  }

  function inspectRecorded(overview: ReturnType<typeof useRunOverview>, event: RunEvent, opener?: string) {
    if (marker !== csrfToken()) { expire(); return }
    if (!page || !status.availability.inspectable || busy || origin || position.selection || overview.state?.loading) return
    const target = exactEvent(event, page, opener)
    if (!overview.snapshot) {
      inspect(checkedSelection(page, target) ?? 'event-missing')
      return
    }
    const destination = overview.snapshot.cursors.get(event.id)
    if (destination !== undefined) void load(destination, target)
  }

  const cursor = page?.next_cursor
  function earlier(fromStep = false) {
    if (!busy && cursor != null) void load(cursor, origin ? 'traverse' : 'read', fromStep)
  }

  return {
    display: status.display, availability: status.availability, notice: status.notice, focus, denyHistory,
    position: { ...position, close, returnToEvent, inspectRecorded, cursor: status.displayed?.cursor },
    graph: { ...graph, nodeFilter, filter },
    summary: { revision, usage, syncResult },
    paging: {
      refreshing: status.quiet || requests.polling, reload: status.reload, reloadLatest, earlier,
      retry: view.kind !== 'ready' && view.retry ? () => { if (!busy) void load(requested.current) } : undefined,
      syncCost: () => { void load(null, 'cost') },
    },
  }
}

export type RunHistory = ReturnType<typeof useRunHistory>

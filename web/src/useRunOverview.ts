import { useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import type { RunScope } from './api/artifacts'
import { csrfToken } from './api/currentSession'
import type { ListRunEventsResponse, RunEvent } from './api/generated/run-events'
import { prefixedId, readBrowserRunEvents } from './api/runEvents'
import { exactEvent, sameGraph, type Inspection } from './runInspection'
import { terminal } from './runStates'
import { topologyEnabled } from './useTopology'

const eventLimit = topologyEnabled ? 100 : 20
const pageLimit = 10

export type EventScope = Pick<RunScope, 'namespace' | 'run' | 'marker' | 'expire'> & { onAccessLost: () => void }
type Session = EventScope & { onDenied: (id: string | null) => void }
type Continuation = { cursor: string; before: string }
type Snapshot = {
  earlier: boolean
  next?: Continuation
  events: RunEvent[]
  cursors: Map<string, string | null>
  observed: string
  complete: boolean
  pages: number
  interrupted: boolean
}

async function readOverview(session: Session, signal: AbortSignal, pin: ListRunEventsResponse,
  options: { first?: ListRunEventsResponse; attempt?: string; start?: Continuation }) {
  const { first, attempt, start } = options
  const { namespace, run, marker, expire } = session
  const active = () => {
    if (signal.aborted) return false
    if (csrfToken() === marker) return true
    expire()
    return false
  }
  const cursors = new Map<string, string | null>()
  const events: RunEvent[] = []
  const visited = new Set<string | null>()
  let cursor: string | null = start?.cursor ?? null
  let observed = ''
  let interrupted = false
  for (let index = 0; index < pageLimit; index++) {
    if (!active()) return
    let page: ListRunEventsResponse | undefined = index === 0 ? first : undefined
    if (!page) {
      const result = await readBrowserRunEvents({ namespace, run, cursor, limit: eventLimit, signal }, session)
      if (!active()) return
      if (result.kind === 'denied' || (result.kind === 'api-error' && result.status === 403)) return { denial: result }
      if (result.kind !== 'page') {
        interrupted = true
        break
      }
      page = result.page
    }
    const previous = events.at(-1)?.id ?? start?.before
    const newest = page.items[0]
    if (!sameGraph(page, pin) || (previous && (!newest || newest.id >= previous))
      || (page.next_cursor !== null && (!newest || page.next_cursor === cursor || visited.has(page.next_cursor)))) {
      interrupted = true
      break
    }
    visited.add(cursor)
    if (index === 0) observed = page.observed_at
    const match = attempt && page.items.find(event => event.attempt_id === attempt)
    if (match) return { match, page, cursor }
    for (const event of page.items) cursors.set(event.id, cursor)
    events.push(...page.items)
    cursor = page.next_cursor
    if (cursor === null) break
  }
  const before = events.at(-1)?.id
  const snapshot: Snapshot = {
    events, cursors, observed, pages: visited.size, interrupted, earlier: !!start,
    complete: !start && !interrupted && cursor === null,
    next: !interrupted && cursor && before ? { cursor, before } : undefined,
  }
  return { snapshot }
}

type EventRead = {
  result: Awaited<ReturnType<typeof readBrowserRunEvents>>
  cursor: string | null
  latestEnd?: ReturnType<typeof terminal>
  linked?: Inspection
  missing?: string
}

export async function readEventPage(session: Session, signal: AbortSignal, cursor: string | null, initial: boolean): Promise<EventRead> {
  const { namespace, run } = session
  const result = await readBrowserRunEvents({ namespace, run, cursor, limit: eventLimit, signal }, session)
  const attempt = window.location.hash.slice(1)
  if (!initial || cursor !== null || result.kind !== 'page' || !prefixedId(attempt, 'att_')) return { result, cursor }
  const scan = await readOverview(session, signal, result.page, { first: result.page, attempt })
  if (scan?.denial) return { result: scan.denial, cursor }
  if (scan?.match) return {
    result: { ...result, page: scan.page }, cursor: scan.cursor, latestEnd: terminal(result.page.items),
    linked: exactEvent(scan.match, scan.page),
  }
  const missing = scan?.snapshot.complete ? 'The linked attempt was not found in this run.'
    : 'The linked attempt was not found in the events checked. Use Earlier events to keep looking.'
  return { result, cursor, missing }
}

type State = {
  snapshot?: Snapshot
  loading?: boolean
  failed?: boolean
  stale?: boolean
}

export function useRunOverview(scope: EventScope, page: ListRunEventsResponse | undefined, historical: boolean,
  denied: (id: string | null) => void) {
  const [state, show] = useState<State>()
  const active = useRef<AbortController | null>(null)
  const key = page && [scope.namespace, scope.run, page.graph, page.graph_version_id, page.graph_version_number].join('/')
  const [current, update] = useState(key)
  if (key !== current) {
    update(key)
    show(undefined)
  }
  const snapshot = state?.snapshot
  if (snapshot && !snapshot.earlier && !state.stale && page && !historical && current === key
    && page.items[0]?.id !== snapshot.events[0]?.id) show({ ...state, stale: true })

  useLayoutEffect(() => () => {
    active.current?.abort()
    active.current = null
  }, [key])

  function clear() {
    active.current?.abort()
    active.current = null
    show(undefined)
  }

  async function load(start?: Continuation) {
    if (!page || active.current) return
    const request = new AbortController()
    active.current = request
    show({ ...state, loading: true, failed: false })
    const onDenied = (id: string | null) => {
      if (request.signal.aborted) return
      if (csrfToken() !== scope.marker) { scope.expire(); return }
      flushSync(() => { denied(id) })
    }
    const first = historical || start ? undefined : page
    const result = await readOverview({ ...scope, onDenied, onAccessLost: () => { flushSync(scope.expire) } }, request.signal, page, { first, start })
    if (request.signal.aborted) return
    active.current = null
    const next = result?.snapshot
    show(current => next?.observed ? { snapshot: next } : { ...current, loading: false, failed: true })
  }

  return { state, snapshot, clear, load }
}

import { useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type Ref } from 'react'
import { createPortal, flushSync } from 'react-dom'
import type { GraphDefinition } from './api/graphTopology'
import { readAuthMode } from './api/currentSession'
import type { RunEvent } from './api/generated/run-events'
import GraphCanvas, { NodeKind, NodeStatus, type Overlay } from './GraphCanvas'
import { EventKind, HistoryTime, RecordedWait } from './EventInspector'
import { CopyId } from './RunIdentity'
import Icon from './Icon'
import { edgeKey, graphLayout, type Edge, type Layout, type Position } from './graphLayout'
import { bodyChoices, kinds, stepEvidence } from './stepEvidence'
import { inView, restoreFocus, type GraphPosition, type Viewport } from './runNavigation'
import { failureReason, waitReason } from './runStates'
import './runGraph.css'

type Props = {
  tabs: HTMLElement | null
  ref: Ref<() => GraphPosition>
  version: string
  initial?: GraphPosition
  definition: GraphDefinition
  events: RunEvent[]
  finished: boolean
  historical: boolean
  context: ReactNode
  overview: boolean
  paging: boolean
  busy: boolean
  queues: ReactNode
  stepActions: (event: RunEvent) => ReactNode
  earlierPage?: () => void
  latestPage?: () => void
  inspect: (event: RunEvent, opener?: string) => void
  filter: (node: string | null) => void
  filtered: string | null
}

const focusRank = { absent: 0, observed: 1, progressed: 2, active: 3, review: 4, failed: 5 } as const

function stepRank(data: ReturnType<Overlay>) {
  if (!data) return focusRank.absent
  if (data.state === 'failed') return focusRank.failed
  if (data.review) return focusRank.review
  if (data.state === 'running' || data.state === 'waiting') return focusRank.active
  if (data.state && data.state !== 'skipped') return focusRank.progressed
  return focusRank.observed
}

function suggested(layout: Layout, evidence: Overlay) {
  let best: number = focusRank.absent
  let selected: string | undefined
  for (const id of layout.nodes.keys()) {
    const rank = stepRank(evidence(id))
    if (rank > best || (rank === best && rank === focusRank.progressed)) {
      selected = id
      best = rank
    }
  }
  return { selected, priority: best >= focusRank.active ? selected : undefined }
}

type Details = Pick<Props, 'overview' | 'historical' | 'finished' | 'paging' | 'busy' | 'inspect' | 'filtered' | 'filter' | 'queues' | 'stepActions' | 'earlierPage' | 'latestPage'> & {
  list: boolean
  item: Position
  layout: Layout
  evidence: Overlay
  choose: (id: string | null) => void
  enter: (body: string) => void
}

function Overview({
  list, item, layout, evidence, choose, overview, historical, finished, paging, busy, inspect, enter, filter, filtered, queues, stepActions,
  earlierPage, latestPage,
}: Details) {
  const { node, incoming, outgoing } = item
  const data = evidence(node.id)
  const latest = data?.update
  const instance = data?.events[0]?.node_instance_id
  const attempts = new Map<string, RunEvent>()
  for (const event of data?.events ?? []) {
    if (event.attempt_id && !attempts.has(event.attempt_id)) attempts.set(event.attempt_id, event)
  }
  const listedUpdate = overview && latest?.attempt_id && attempts.get(latest.attempt_id)?.id === latest.id
  const route = incoming.find(edge => edge.kinds.includes('branch'))
  const choice = route && evidence(route.source)?.branch
  const decision = data?.branch
  const decided = choice?.selected_targets?.includes(node.id)
  const others = incoming.filter(edge => edge !== route)
  const reason = latest && failureReason(latest, data.events)
  const wait = waitReason(latest)
  const [authMode] = useState(readAuthMode)
  const unexplainedWait = !overview && !historical && !finished && !data?.review
    && (node.kind === 'agent' || node.kind === 'command') && latest?.kind === 'node.waiting'
    && latest.attempt_id === null && !wait
  const waitEvent = unexplainedWait && data?.events.find(event => event.id > latest.id && event.kind.startsWith('wait.'))
  const [readable, setReadable] = useState(true)
  useLayoutEffect(() => {
    const card = document.getElementById('map-' + node.id)
    if (!card) return
    const container = card.closest('.map-steps, .map-plot')
    if (!container) return
    function measure() {
      if (!card || !container) return
      const box = card.getBoundingClientRect()
      const bounds = container.getBoundingClientRect()
      setReadable(box.width >= card.offsetWidth * .6 && box.left >= Math.max(0, bounds.left) - 1
        && box.top >= Math.max(0, bounds.top) - 1 && box.right <= Math.min(innerWidth, bounds.right) + 1
        && box.bottom <= Math.min(innerHeight, bounds.bottom) + 1)
    }
    const plane = card.closest('.map-plane')
    const zoom = new MutationObserver(measure)
    const size = new ResizeObserver(measure)
    const visibility = new IntersectionObserver(measure, { threshold: [0, .99, 1] })
    visibility.observe(card)
    size.observe(container)
    if (plane) zoom.observe(plane, { attributes: true, attributeFilter: ['style'] })
    measure()
    return () => { visibility.disconnect(); size.disconnect(); zoom.disconnect() }
  }, [node.id, list])
  const repeatedTarget = new Set(outgoing.map(edge => edge.target)).size < outgoing.length
  const missingState = data === undefined || (data !== null && !latest)
  const showEarlier = !overview && !!earlierPage && missingState
  const showLatest = !overview && !!latestPage
  function relation(edge: Edge, chosen?: boolean) {
    const previous = edge.target === node.id
    const id = previous ? edge.source : edge.target
    const input = previous || repeatedTarget ? edge.input : null
    const other = layout.nodes.get(id)
    if (!other) return <p key={edgeKey(edge)} className="graph-action">Fail this attempt{chosen && ' · Chosen'}</p>
    return <button type="button" key={edgeKey(edge)} className="map-relation" onClick={() => { choose(id) }}>
      <NodeKind kind={other.node.kind} /><span>{input && <b>{input}: </b>}{id}</span>
      {chosen && <b>Chosen</b>}<Icon name="right" size={14} />
    </button>
  }
  return <aside className="step-overview" aria-labelledby="step-title" inert={paging}>
    <div className="overview-title">
      <NodeKind kind={node.kind} />
      <div><h2 tabIndex={-1} id="step-title" aria-describedby={'map-' + node.id}>{node.id}</h2><span>{kinds[node.kind][0]}</span></div>
      {latest && !listedUpdate && <button className="graph-link" type="button" aria-haspopup="dialog" id="map-attempt-action"
        aria-label={overview ? 'Inspect recorded event' : 'Inspect step and attempts'} onClick={() => { inspect(latest, 'map-attempt-action') }}>
        <span>Inspect<span>{overview ? ' recorded event' : ' step and attempts'}</span></span> <Icon name="arrow" size={15} />
      </button>}
      <button type="button" aria-label="Close step details" onClick={() => { choose(null) }}><Icon name="close" /></button>
    </div>
    <div className="step-outcome">
      {!readable && <NodeStatus data={data} />}
      {wait && <>
        <RecordedWait reason={wait} />
        <p>{wait === 'concurrency_limit' ? 'A concurrency limit was reached.' : 'An earlier attempt required recovery.'}
          {' '}Check newer events for progress.</p>
      </>}
      {reason && reason !== 'artifact_invalid' && <code>{reason}</code>}
      {waitEvent && waitEvent.kind === 'wait.opened' && <p>This step opened an event wait. Check Events for a signal or timeout.</p>}
      {unexplainedWait && !waitEvent && authMode === 'local' && <p>Personal runs one attempt at a time across runs. Another step may be using the worker.
        Check Events for progress before starting another run.</p>}
      {unexplainedWait && !waitEvent && authMode === 'oidc' && node.kind === 'agent' && <p>
        Check Events for unfinished dependencies. If the step is ready, ask the operator to check worker availability.
        The local Team worker handles one attempt at a time.</p>}
      {!overview && historical && <p>Earlier page · recorded state only</p>}
      {!overview && !data && <p>{data === null ? 'Check individual instances in Events.' : 'No update for this step on this page.'}</p>}
      {overview && !latest && <p>{data === null ? 'Multiple instances. Check individual events.'
        : 'No node state in this snapshot.'}</p>}
      {!overview && data && !latest && <p>No node state was recorded on this page.</p>}
      {(showEarlier || showLatest) && <p>Use Run overview above the graph to find attempts across pages.</p>}
      {(showEarlier || showLatest) && <div className="step-paging">
        {showEarlier && <button type="button" aria-disabled={busy} onClick={() => { if (!busy) earlierPage() }}>
          Earlier event page
        </button>}
        {showLatest && <button type="button" aria-disabled={busy} onClick={() => { if (!busy) latestPage() }}>
          Latest event page
        </button>}
      </div>}
      {data?.review && !overview && !historical && queues && <>
        <p>Use this run ID to find the request.</p>
        {queues}
      </>}
      {decision?.selected_targets?.length === 0 && <p>Selected targets · None</p>}
    </div>
    {decision && <button id="map-own-decision" type="button" className="graph-link" aria-haspopup="dialog"
      onClick={() => { inspect(decision, 'map-own-decision') }}>
      View branch decision <Icon name="arrow" size={15} />
    </button>}
    {latest && !overview && stepActions(latest)}
    {overview && attempts.size > 0 && <section className="overview-attempts">
      <h3>Attempts · newest event first</h3>
      {Array.from(attempts, ([id, event]) => <button key={id} type="button" id={'overview-' + event.id}
        aria-haspopup="dialog" aria-label={'Inspect attempt ' + id}
        onClick={() => { inspect(event, 'overview-' + event.id) }}>
        <span><EventKind event={event} /> <HistoryTime timestamp={event.at} compact /></span>
        <code>{id}</code>
      </button>)}
    </section>}
    {route && <section>
      <h3>{decided ? 'Chosen by' : data?.state === 'skipped' && decided === false ? 'Skipped by' : 'Branch'}</h3>
      {relation(route)}
      {choice && <button id="map-branch-action" type="button" className="graph-link" aria-haspopup="dialog"
        onClick={() => { inspect(choice, 'map-branch-action') }}>
        {decision ? 'View preceding branch decision' : 'View branch decision'} <Icon name="arrow" size={15} />
      </button>}
    </section>}
    {instance && <section>
      <dl>
        {data.duration && <><dt>Duration</dt><dd>{data.duration}</dd></>}
        {data.events[0] && <><dt>Last event</dt><dd><HistoryTime timestamp={data.events[0].at} compact /></dd></>}
      </dl>
      <details className="instance-events" key={instance}>
        <summary>Instance and events</summary>
        <code>{instance}</code><CopyId label="Copy instance ID" value={instance} />
        {attempts.size > 0 && <p>{attempts.size} {attempts.size === 1 ? 'attempt' : 'attempts'} shown</p>}
        {reason === 'artifact_invalid' && <code>{reason}</code>}
        {!overview && <button type="button" aria-pressed={filtered === instance} onClick={() => {
          filter(filtered === instance ? null : instance)
        }}><Icon name="filter" />{filtered === instance ? 'Show all events' : 'Only this step’s events'}</button>}
      </details>
    </section>}
    {node.body && <button type="button" onClick={() => { if (node.body) enter(node.body) }}>
      <Icon name="graph" /> Open {node.body}
    </button>}
    {others.length > 0 && <section><h3>Depends on</h3>{others.map(edge => relation(edge))}</section>}
    {outgoing.length > 0 && <section><h3>Next steps</h3>
      {outgoing.map(edge => relation(edge, edge.kinds.includes('branch') && data?.branch?.selected_targets?.includes(edge.target)))}
    </section>}
  </aside>
}

const searchLimit = 50

function Search({ layout, choose }: { layout: Layout; choose: (id: string) => void }) {
  const opener = useRef<HTMLButtonElement>(null)
  const dialog = useRef<HTMLDialogElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const [term, update] = useState<string | null>(null)
  const query = term?.trim().toLowerCase()
  const matches = query === undefined ? [] : Array.from(layout.nodes.keys()).filter(id => id !== query && id.includes(query))
  if (query && layout.nodes.has(query)) matches.unshift(query)
  function finish(id?: string) {
    dialog.current?.close()
    update(null)
    if (id) choose(id)
    else restoreFocus(opener.current)
  }
  return <>
    <button ref={opener} type="button" className="map-find" aria-label="Find step" title="Find step" aria-haspopup="dialog"
      onClick={() => { update(''); dialog.current?.showModal(); input.current?.focus() }}><Icon name="search" /></button>
    <dialog className="find-step" ref={dialog} aria-labelledby="search-title" onCancel={event => { event.preventDefault(); finish() }}>
      <div><h2 id="search-title">Find step</h2>
        <button type="button" aria-label="Close search" onClick={() => { finish() }}><Icon name="close" /></button>
      </div>
      <input ref={input} type="search" aria-label="Step name" placeholder="Step name" value={term ?? ''}
        onChange={event => { update(event.target.value) }}
        onKeyDown={event => {
          if (event.nativeEvent.isComposing) return
          if (event.key === 'Escape') {
            event.preventDefault()
            finish()
          } else if (event.key === 'Enter' && matches[0]) {
            event.preventDefault()
            finish(matches[0])
          }
        }} />
      {matches.length > searchLimit && <p role="status">Showing {searchLimit} of {matches.length} matches. Type more to narrow the list.</p>}
      <ul>{matches.slice(0, searchLimit).map(id => <li key={id}>
        <button type="button" onClick={() => { finish(id) }}>{id}<Icon name="right" /></button>
      </li>)}</ul>
      {term !== null && !matches.length && <p role="status">No matching steps in this graph.</p>}
    </dialog>
  </>
}

export default function RunGraph({
  tabs, ref, version, initial, definition, events, finished, historical, context, overview, paging, busy, inspect, filtered, filter, queues, stepActions,
  earlierPage, latestPage,
}: Props) {
  const [choice, change] = useState(initial?.body ?? '')
  const [selection, select] = useState<string | null | undefined>(initial?.selected)
  const [mode, switchMode] = useState(initial?.mode)
  const [narrow, resize] = useState(() => window.matchMedia('(max-width: 760px)').matches)
  const list = mode ? mode === 'steps' : narrow
  const stage = useRef<HTMLDivElement>(null)
  const viewport = useRef<Viewport>(null)
  useImperativeHandle(ref, () => () => ({
    version, body: choice, selected: selection, mode, viewport: viewport.current ?? undefined,
    stepsOffset: stage.current?.querySelector('.map-steps')?.scrollTop,
  }), [version, choice, selection, mode])
  const evidence = useMemo(() => stepEvidence(events, finished), [events, finished])
  const choices = useMemo(() => bodyChoices(definition, evidence, choice), [definition, evidence, choice])
  const current = choices.get(choice)
  if (!current) {
    change('')
    select(undefined)
  }
  const body = current?.body ?? definition.root
  const layout = useMemo(() => graphLayout(body), [body])
  const lookup: Overlay = id => choice && !current?.prefix ? undefined : evidence.get((current?.prefix ?? '') + id)
  const suggestion = suggested(layout, lookup)
  const id = selection === undefined ? suggestion.selected : selection
  const item = id && layout.nodes.get(id)
  const opener = useRef<string | null>(null)
  const restored = useRef(initial && choice === initial.body ? { step: item && item.node.id, offset: initial.stepsOffset } : null)

  useLayoutEffect(() => {
    if (!restored.current) return
    const { step, offset } = restored.current
    const steps = stage.current?.querySelector('.map-steps')
    if (steps && offset !== undefined) steps.scrollTop = offset
    if (!step) return
    const frame = requestAnimationFrame(() => {
      const active = document.activeElement
      if (document.querySelector('dialog[open]') || (active !== document.body && !active?.matches('.run-header h1'))) return
      const target = document.getElementById('map-' + step)
      target?.scrollIntoView({ block: 'nearest' })
      if (!active.matches(':focus-visible') || (stage.current && inView(stage.current) && inView(active) && !window.scrollY)) return
      if (viewport.current && viewport.current.zoom < .6) restoreFocus(stage.current?.querySelector('.map-canvas') ?? null)
      else restoreFocus(target)
    })
    return () => { cancelAnimationFrame(frame) }
  }, [])

  useLayoutEffect(() => {
    const query = window.matchMedia('(max-width: 760px)')
    let frame = 0
    let scrolledAway: Element | null = null
    const trackScroll = () => {
      const active = document.activeElement
      if (!active?.closest('.step-overview, .map-node, .map-step')) return
      const rect = active.getBoundingClientRect()
      scrolledAway = rect.bottom <= 0 || rect.top >= window.innerHeight ? active : null
    }
    const reset = () => { scrolledAway = null }
    const changed = () => {
      const active = document.activeElement
      const node = active?.matches('.map-node, .map-step') && active.id
      flushSync(() => { resize(query.matches); switchMode(undefined) })
      if (node && !active?.isConnected && document.activeElement === document.body) {
        const replacement = document.getElementById(node)
        if (active === scrolledAway) replacement?.focus({ preventScroll: true })
        else restoreFocus(replacement)
      }
    }
    const reveal = () => {
      cancelAnimationFrame(frame)
      const active = document.activeElement
      if (active === scrolledAway || !active?.closest('.step-overview, .map-node, .map-step')) return
      frame = requestAnimationFrame(() => {
        if (active !== document.activeElement) return
        const rect = active.getBoundingClientRect()
        if (rect.top < 8 || rect.bottom > window.innerHeight - 8) active.scrollIntoView({ block: 'nearest' })
      })
    }
    query.addEventListener('change', changed)
    window.addEventListener('resize', reveal)
    window.addEventListener('scroll', trackScroll)
    document.addEventListener('focusin', reset)
    return () => {
      query.removeEventListener('change', changed)
      window.removeEventListener('resize', reveal)
      window.removeEventListener('scroll', trackScroll)
      document.removeEventListener('focusin', reset)
      cancelAnimationFrame(frame)
    }
  }, [])

  function choose(next: string | null) {
    if (paging) return
    if (filtered) filter(null)
    const target = next ? 'step-title' : 'map-' + (opener.current ?? id ?? '')
    select(next)
    if (next) opener.current = next
    queueMicrotask(() => {
      if (next) {
        const step = document.getElementById('map-' + next)
        if (list) step?.scrollIntoView({ block: 'nearest' })
        else step?.focus({ preventScroll: true })
      }
      restoreFocus(document.getElementById(target))
    })
  }
  function enter(value: string) {
    if (paging) return
    filter(null)
    select(undefined)
    opener.current = null
    change(value)
    queueMicrotask(() => { restoreFocus(document.getElementById('graph-scope')) })
  }
  return <>
    {tabs && createPortal(<div className="graph-tabs" inert={paging}>
      <div role="group" aria-label="Graph view">
        <button type="button" aria-pressed={!list} onClick={() => { switchMode('graph') }}><Icon name="graph" />Graph</button>
        <button type="button" aria-pressed={list} onClick={() => { switchMode('steps') }}><Icon name="list" />Steps</button>
      </div>
      {body.nodes.length > 1 && !list && <span>{body.nodes.length} steps</span>}
    </div>, tabs)}
    {(context || choices.size > 1) && <div className="graph-context">
      {context}
      {choices.size > 1 && <select id="graph-scope" disabled={paging} aria-label="Graph body" value={current ? choice : ''} onChange={event => { enter(event.target.value) }}>
        {Array.from(choices, ([key, body]) => <option key={key} value={key}>{body.label}</option>)}
      </select>}
    </div>}
    <div className="graph-stage" data-single={body.nodes.length <= 1} key={choice} ref={stage} inert={paging}>
      {list && body.nodes.length > 1 && <strong className="steps-heading">Steps <span>{body.nodes.length}</span></strong>}
      {body.nodes.length > 1 && <Search layout={layout} choose={choose} />}
      <GraphCanvas ref={viewport} initialView={choice === initial?.body ? initial.viewport : undefined}
        list={list} layout={layout} evidence={lookup} priority={initial ? undefined : suggestion.priority}
        selected={item ? item.node.id : undefined} choose={choose} />
    </div>
    {item && <Overview list={list} item={item} layout={layout} evidence={lookup} choose={choose} enter={enter} inspect={inspect}
      overview={overview} historical={historical} finished={finished} paging={paging} busy={busy} queues={queues} stepActions={stepActions}
      earlierPage={earlierPage ? () => { select(item.node.id); earlierPage() } : undefined}
      latestPage={latestPage ? () => { select(item.node.id); latestPage() } : undefined}
      filtered={filtered}
      filter={node => {
        if (paging) return
        if (node) select(item.node.id)
        filter(node)
      }} />}
  </>
}

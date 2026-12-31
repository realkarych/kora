import { useId, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, type Ref } from 'react'
import type { Viewport as MapView } from './runNavigation'
import type { TopologyNode } from './api/generated/run-events'
import { edgeKey, labelLength, nodeHeight, nodeWidth, portOffset, portSize, type Layout, type Point, type Position } from './graphLayout'
import { kinds, type Evidence } from './stepEvidence'
import Icon from './Icon'
import RunState from './RunState'
import { waitReason } from './runStates'
import { EventKind } from './EventInspector'

export type Overlay = (id: string) => Evidence | null | undefined
type Props = {
  ref: Ref<MapView>
  initialView?: MapView
  layout: Layout
  evidence: Overlay
  selected?: string
  priority?: string
  choose: (id: string) => void
  list: boolean
}
const initial = { x: 0, y: 0, zoom: 0 }

export function NodeKind({ kind }: { kind: TopologyNode['kind'] }) {
  return <span className="node-kind" data-kind={kind}><Icon name={kinds[kind][1]} size={18} /></span>
}

export function NodeStatus({ data }: { data: ReturnType<Overlay> }) {
  const latest = data?.observation ?? data?.update
  return data?.state ? <RunState state={data.state} review={data.review} waitReason={waitReason(latest)}
    observation={data.observation?.kind}>
    {latest && <EventKind event={latest} />}
  </RunState> : <span className="state-unknown"><Icon name="unknown" size={15} />
    {data === null ? 'Multiple instances' : data ? 'Event only' : 'No event'}</span>
}

function NodeCard({ item, data, active, list, choose }: {
  item: Position; data: ReturnType<Overlay>; active: boolean; list: boolean; choose: Props['choose']
}) {
  const { node, x, y, incoming, outgoing, labelStart } = item
  const size = portSize(incoming.length)
  const split = !list && node.id.length > labelLength
  const labelEnd = labelStart + labelLength
  return <button type="button" id={'map-' + node.id} title={node.id}
    className={list ? 'map-step' : 'map-node'} data-status={data?.state} aria-pressed={active}
    style={list ? undefined : { left: x, top: y, width: nodeWidth, height: nodeHeight }}
    onClick={() => { choose(node.id) }}>
    <span className="node-heading"><NodeKind kind={node.kind} /><span>
      {split && <span className="visually-hidden">{node.id}</span>}
      <b aria-hidden={split}>{!split ? node.id : <>
        <span>{node.id.slice(0, labelStart)}</span>{node.id.slice(labelStart, labelEnd)}<span>{node.id.slice(labelEnd)}</span>
      </>}</b>
      <small>{kinds[node.kind][0]}{list && data?.duration && <span>· {data.duration}</span>}</small>
    </span></span>
    <span className="node-status"><NodeStatus data={data} />
      {!list && data?.duration && <span className="node-duration">{data.duration}</span>}
    </span>
    {!list && incoming.map((edge, index) => <i className="port input" key={edgeKey(edge)}
      style={{ top: nodeHeight / 2 - 1 + portOffset(index, incoming.length), scale: String(size / 8) }} />)}
    {!list && outgoing.some(edge => edge.target !== '$fail_attempt') && <i className="port output" />}
  </button>
}

function Connections({ layout, evidence, main }: Pick<Props, 'layout' | 'evidence'> & { main: boolean }) {
  const id = useId()
  const markers = new Map<string, { status: string; size: number }>()
  const labels = []
  const paths = []
  for (const { edge, secondary, path, label } of layout.wires) {
    if (main && secondary) continue
    const key = edgeKey(edge)
    const chosen = edge.kinds.includes('branch') ? evidence(edge.source)?.branch?.selected_targets?.includes(edge.target) : undefined
    const skipped = chosen === false && evidence(edge.target)?.state === 'skipped'
    const status = chosen ? 'chosen' : skipped ? 'skipped' : secondary ? 'extra' : 'normal'
    const size = portSize(layout.nodes.get(edge.target)?.incoming.length ?? 0)
    const marker = id + status + '-' + String(size)
    markers.set(marker, { status, size })
    paths.push(<path key={key} d={path} data-wire={status} markerEnd={`url(#${marker})`} />)
    const caption = chosen ? 'Chosen' : skipped ? 'Skipped' : edge.input
    if (label && caption) {
      labels.push(<span key={key} className="edge-label" data-wire={status}
        style={{ left: label.x, top: label.y }}>{caption}</span>)
    }
  }
  return <>
    <svg className="edges" width={layout.width} height={layout.height} aria-hidden="true">
      <defs>{Array.from(markers, ([marker, { status, size }]) =>
        <marker key={marker} id={marker} data-wire={status} viewBox="0 0 9 9" refX="13" refY="4.5"
          markerWidth={size} markerHeight={size} orient="auto" markerUnits="userSpaceOnUse">
          <polygon points="0 0,9 4.5,0 9" />
        </marker>)}</defs>{paths}
    </svg>{labels}
  </>
}

function fitScale(width: number, height: number, layout: Layout, margin: number) {
  if (!width || !height) return 1
  const extent = layout.height + margin * 2
  const available = Math.max(1, height - 108, Math.min(extent, height - 24))
  return Math.min(1.06, Math.max(1, width - 56) / layout.width, available / extent)
}

function centered(layout: Layout, id: string, zoom = 1) {
  const item = layout.nodes.get(id)
  return item && { zoom, x: ((layout.width - nodeWidth) / 2 - item.x) * zoom, y: ((layout.height - nodeHeight) / 2 - item.y) * zoom }
}

function openingView(layout: Layout, { selected, priority, initialView }: Pick<Props, 'selected' | 'priority' | 'initialView'>,
  bounds: { width: number; height: number }, fit: number) {
  if (initialView) {
    const zoom = initialView.zoom || fit
    const center = selected && centered(layout, selected, zoom)
    if (center && (Math.abs(center.x - initialView.x) * 2 + nodeWidth * zoom > bounds.width
      || Math.abs(center.y - initialView.y) * 2 + nodeHeight * zoom > bounds.height)) return center
    return initialView
  }
  if (fit >= .6) return initial
  const target = priority ?? selected ?? layout.nodes.keys().next().value
  return target ? centered(layout, target) ?? initial : initial
}

function Viewport({ ref, initialView, layout, evidence, selected, priority, choose }: Omit<Props, 'list'>) {
  const canvas = useRef<HTMLDivElement>(null)
  const plot = useRef<HTMLDivElement>(null)
  const revealing = useRef<HTMLElement | null>(null)
  const [bounds, resize] = useState({ width: 0, height: 0 })
  const [opening] = useState({ selected, priority, initialView })
  const [position, move] = useState<MapView>()
  const [main, simplify] = useState(false)
  const [full, expand] = useState(false)
  const [failed, warn] = useState(false)
  const drag = useRef<(Point & { pointer: number }) | null>(null)
  const margin = main ? layout.mainInset : layout.inset
  const fit = fitScale(bounds.width, bounds.height, layout, margin)
  const view = position ?? openingView(layout, opening, bounds, fit)
  useImperativeHandle(ref, () => view, [view])
  const scale = view.zoom || fit
  const percent = scale < .0001 ? '<0.01' : (100 * scale).toFixed(scale < .01 ? 2 : 0)
  const left = (bounds.width - layout.width * scale) / 2 + view.x
  const top = (bounds.height - layout.height * scale) / 2 + view.y
  const matrix = [scale, 0, 0, scale, left, top].join(',')
  useLayoutEffect(() => {
    const element = plot.current
    if (!element) return
    let width = 0, height = 0
    const measure = () => {
      if (width === element.clientWidth && height === element.clientHeight) return false
      width = element.clientWidth
      height = element.clientHeight
      resize({ width, height })
      return true
    }
    measure()
    const size = new ResizeObserver(measure)
    size.observe(element)
    function changed() {
      expand(document.fullscreenElement === canvas.current)
      move(initial)
    }
    function refit() {
      if (!measure()) return
      drag.current = null
      const active = document.activeElement
      const focused = active?.matches('.map-node') && element?.contains(active) ? active : null
      const position = focused && fitScale(width, height, layout, margin) < .6
        ? centered(layout, focused.id.slice('map-'.length)) : undefined
      move(position ?? initial)
    }
    window.addEventListener('resize', refit)
    document.addEventListener('fullscreenchange', changed)
    return () => {
      size.disconnect()
      window.removeEventListener('resize', refit)
      document.removeEventListener('fullscreenchange', changed)
    }
  }, [layout, margin])

  useLayoutEffect(() => {
    const target = revealing.current
    revealing.current = null
    if (target && target === document.activeElement) target.scrollIntoView({ block: 'nearest' })
  }, [matrix])

  function zoom(factor: number) {
    const next = Math.min(3, Math.max(Math.min(.05, fit), scale * factor))
    move({ x: view.x * next / scale, y: view.y * next / scale, zoom: next })
  }

  function actualSize(id?: string) {
    const position = id && centered(layout, id)
    if (position) move(position)
    else zoom(1 / scale)
  }

  function reveal(element: HTMLElement) {
    if (scale < .6) {
      revealing.current = element
      actualSize(element.id.slice('map-'.length))
      return
    }
    const viewport = plot.current?.getBoundingClientRect()
    if (!viewport) return
    const rect = element.getBoundingClientRect()
    if (rect.left < viewport.left + 10 || rect.right > viewport.right - 10
      || rect.top < viewport.top + 10 || rect.bottom > viewport.bottom - 10) {
      revealing.current = element
      move({ ...view, x: view.x + (viewport.left + viewport.right - rect.left - rect.right) / 2,
        y: view.y + (viewport.top + viewport.bottom - rect.top - rect.bottom) / 2 })
    }
  }

  const scene = useMemo(() => <>
    <Connections layout={layout} evidence={evidence} main={main} />
    {Array.from(layout.nodes, ([id, item]) => <NodeCard key={id} item={item} data={evidence(id)}
      active={selected === id} choose={id => {
        if (full) void document.exitFullscreen().then(() => { choose(id) }, () => { warn(true) })
        else choose(id)
      }} list={false} />)}
  </>, [layout, evidence, main, selected, full, choose])

  return <div className="map-canvas" ref={canvas} tabIndex={0} role="region" aria-label="Graph canvas"
    aria-description="Pan with arrow keys or drag. Use plus, minus and zero to zoom or fit."
    onKeyDown={event => {
      if (event.target !== event.currentTarget || event.ctrlKey || event.metaKey || event.altKey) return
      const deltas = new Map([['ArrowLeft', [50, 0]], ['ArrowRight', [-50, 0]], ['ArrowUp', [0, 50]], ['ArrowDown', [0, -50]]])
      const delta = deltas.get(event.key)
      if (delta) move({ ...view, x: view.x + (delta[0] ?? 0), y: view.y + (delta[1] ?? 0) })
      else if (event.key === '+' || event.key === '=') zoom(1.2)
      else if (event.key === '-') zoom(1 / 1.2)
      else if (event.key === '0') move(initial)
      else return
      event.preventDefault()
    }}
    onPointerDown={event => {
      if (!event.isPrimary || event.button !== 0) return
      if (event.target instanceof Element && event.target.closest('button, .map-toolbar, .map-hint')) {
        if (event.target.closest('.map-node')) event.preventDefault()
        return
      }
      drag.current = { x: event.clientX - view.x, y: event.clientY - view.y, pointer: event.pointerId }
      event.currentTarget.setPointerCapture(event.pointerId)
    }}
    onPointerMove={event => {
      const start = drag.current
      if (start?.pointer === event.pointerId) move({ ...view, x: event.clientX - start.x, y: event.clientY - start.y })
    }}
    onLostPointerCapture={() => { drag.current = null }}
    onFocus={event => { if (event.target.matches('.map-node')) reveal(event.target) }}>
    <div className="map-plot" ref={plot}>
      <div className="map-plane" style={{ transform: 'matrix(' + matrix + ')', width: layout.width, height: layout.height }}>
        {scene}
      </div>
    </div>
    <div className="map-toolbar">
      {layout.wires.some(wire => wire.secondary) && <label className="map-links"><Icon name="graph" />
        <select aria-label="Graph links" value={main ? 'main' : 'all'} onChange={event => {
          simplify(event.target.value === 'main')
          move(initial)
        }}>
          <option value="all">All links</option><option value="main">Main paths</option>
        </select>
      </label>}
      <div className="canvas-tools" role="group" aria-label="Graph zoom">
        <button type="button" aria-label="Zoom out" title="Zoom out" onClick={() => { zoom(1 / 1.2) }}><Icon name="minus" /></button>
        <button type="button" className="zoom-level" aria-label={`Actual size, current zoom ${percent}%`} title="Actual size" onClick={() => { actualSize(selected) }}>
          {percent}%
        </button>
        <button type="button" aria-label="Zoom in" title="Zoom in" onClick={() => { zoom(1.2) }}><Icon name="plus" /></button>
        <button type="button" aria-label="Fit graph" title="Fit graph" onClick={() => { move(initial) }}><Icon name="fit" /></button>
        {document.fullscreenEnabled && <button type="button" aria-label={full ? 'Exit full screen' : 'Full screen'}
          title={full ? 'Exit full screen' : 'Full screen'} onClick={() => {
            const operation = full ? document.exitFullscreen() : canvas.current?.requestFullscreen()
            void operation?.catch(() => { warn(true) })
          }}><Icon name="expand" /></button>}
      </div>
      {failed ? <span role="status" className="wire-key">Full screen unavailable</span>
        : layout.wires.some(wire => wire.edge.kinds.includes('branch')) && <div className="wire-key" aria-hidden="true">
          <span>Chosen path</span><span>Skipped</span>
        </div>}
    </div>
    {scale < .55 && <p className="map-hint">Zoom in or use Steps to read labels.</p>}
  </div>
}

export default function GraphCanvas(props: Props) {
  const { layout, selected, choose, evidence } = props
  if (props.list) return <div className="map-steps">
    {Array.from(layout.nodes, ([id, item]) => <NodeCard key={id} item={item} data={evidence(id)}
      active={selected === id} choose={choose} list />)}
  </div>
  return <Viewport {...props} />
}

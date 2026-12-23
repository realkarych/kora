import type { GraphBody } from './api/graphTopology'
import type { TopologyEdge, TopologyNode } from './api/generated/run-events'

export const nodeWidth = 196
export const nodeHeight = 96
const gap = 72
const failedAttempt = '$fail_attempt'

export type Edge = TopologyEdge & { input?: string | null }
export type Point = { x: number; y: number }
export type Position = Point & { node: TopologyNode; labelStart: number; incoming: Edge[]; outgoing: Edge[] }
export type Wire = { edge: Edge; secondary: boolean; path: string; label?: Point }
export type Layout = { nodes: Map<string, Position>; wires: Wire[]; width: number; height: number; inset: number; mainInset: number }

export function edgeKey(edge: Edge) {
  return edge.source + '/' + edge.target + '/' + (edge.input ?? '')
}

function portSpacing(count: number) {
  return Math.min(24, (nodeHeight - 24) / Math.max(1, count - 1))
}

export function portOffset(index: number, count: number) {
  return (index - (count - 1) / 2) * portSpacing(count)
}

export function portSize(count: number) {
  return Math.min(8, portSpacing(count) * .75)
}

export const labelLength = 7

function sharedPrefix(name: string, other?: string) {
  let length = 0
  while (length < name.length && name[length] === other?.[length]) length++
  return length
}

function distinguishNames(nodes: Map<string, Position>) {
  const groups = new Map<string, Position[]>()
  for (const item of nodes.values()) {
    const tail = item.node.id.slice(-labelLength)
    const group = groups.get(tail) ?? []
    group.push(item)
    groups.set(tail, group)
  }
  for (const group of groups.values()) {
    if (group.length < 2) continue
    group.sort((a, b) => a.node.id < b.node.id ? -1 : 1)
    const prefix = sharedPrefix(group[0]?.node.id ?? '', group.at(-1)?.node.id)
    const used = new Set<string>()
    for (const [index, item] of group.entries()) {
      const name = item.node.id
      const before = sharedPrefix(name, group[index - 1]?.node.id)
      const after = sharedPrefix(name, group[index + 1]?.node.id)
      const difference = Math.max(before, after)
      let start = Math.min(item.labelStart, Math.max(prefix, difference - labelLength + 1))
      while (start < item.labelStart && used.has(name.slice(start, start + labelLength))) start++
      item.labelStart = start
      used.add(name.slice(start, start + labelLength))
    }
  }
}

function curveLabel(x: number, y: number, end: number, bottom: number, bend: number, lift: number, t: number): Point {
  const progress = t * t * (3 - 2 * t)
  return {
    x: x + (end - x) * progress + 3 * bend * t * (1 - t) * (1 - 2 * t),
    y: y + (bottom - y) * progress + 3 * lift * t * (1 - t) ** 2,
  }
}

type CurveLabel = { point: Point; span: number; at: (t: number) => Point }
const labelHeight = 23
const trackSpacing = labelHeight + 3
const maxBacktracks = 256
const labelPositions = [.6, .4, .55, .45, .5, .575, .425, .525, .475]

function overlap(points: Point[]) {
  const rows = points.map(point => point.y).sort((a, b) => a - b)
  let total = 0
  for (const [index, y] of rows.entries()) {
    const previous = rows[index - 1]
    if (previous !== undefined) total += Math.max(0, labelHeight - (y - previous))
  }
  return total
}

function slot(y: number) {
  return Math.floor(y / labelHeight)
}

function placeLabels(crowded: CurveLabel[], occupied: Map<number, number>) {
  crowded.sort((a, b) => a.span - b.span)
  const placed: { row: number; choice: number }[] = []
  let backtracks = 0
  let choice = 0
  while (backtracks <= maxBacktracks) {
    const curve = crowded[placed.length]
    if (!curve) return true
    const t = labelPositions[choice]
    if (t === undefined) {
      const previous = placed.pop()
      if (!previous) return false
      backtracks++
      occupied.delete(previous.row)
      choice = previous.choice + 1
      continue
    }
    const candidate = curve.at(t)
    const row = slot(candidate.y)
    if ([row - 1, row, row + 1].some(key => Math.abs((occupied.get(key) ?? Infinity) - candidate.y) < labelHeight)) {
      choice++
      continue
    }
    Object.assign(curve.point, candidate)
    occupied.set(row, candidate.y)
    placed.push({ row, choice })
    choice = 0
  }
  return false
}

function staggerLabels(column: CurveLabel[]) {
  const occupied = new Map<number, number>()
  column.sort((a, b) => a.point.y - b.point.y)
  const crowded: CurveLabel[] = []
  for (const [index, curve] of column.entries()) {
    const y = curve.point.y
    const above = column[index - 1]?.point.y ?? -Infinity
    const below = column[index + 1]?.point.y ?? Infinity
    if (y - above < labelHeight || below - y < labelHeight) crowded.push(curve)
    else occupied.set(slot(y), y)
  }
  if (placeLabels(crowded, occupied)) return
  if (crowded.length < column.length && placeLabels(column, new Map())) return
  let minimum = overlap(column.map(curve => curve.point))
  for (const t of labelPositions) {
    const uniform = column.map(curve => curve.at(t))
    const score = overlap(uniform)
    if (score >= minimum) continue
    minimum = score
    column.forEach(({ point }, i) => Object.assign(point, uniform[i]))
    if (!minimum) break
  }
}

function rows(body: GraphBody) {
  const columns: TopologyNode[][] = []
  for (const node of body.nodes) {
    const level = body.layers.get(node.id) ?? 0
    const column = columns[level] ?? []
    column.push(node)
    columns[level] = column
  }
  return columns
}

function indirectLinks(nodes: Map<string, Position>) {
  const reachable = new Map<string, { index: number; descendants: bigint }>()
  const indirect = new Set<TopologyEdge>()
  for (const { node, outgoing } of Array.from(nodes.values()).reverse()) {
    let throughChildren = 0n
    for (const edge of outgoing) throughChildren |= reachable.get(edge.target)?.descendants ?? 0n
    let descendants = throughChildren
    for (const edge of outgoing) {
      const child = reachable.get(edge.target)
      if (!child) continue
      const bit = 1n << BigInt(child.index)
      if ((throughChildren & bit) !== 0n && !edge.kinds.includes('branch')) indirect.add(edge)
      descendants |= bit
    }
    reachable.set(node.id, { index: reachable.size, descendants })
  }
  return indirect
}

export function graphLayout(body: GraphBody): Layout {
  const columns = rows(body)
  const nodes = new Map<string, Position>()
  const wires: Wire[] = []
  const height = columns.reduce((size, col) => Math.max(size, col.length * (nodeHeight + gap) - gap), 0)
  let width = 0
  for (const column of columns) {
    column.forEach((node, index) => {
      const y = (height - nodeHeight) / 2 + (index - (column.length - 1) / 2) * (nodeHeight + gap)
      nodes.set(node.id, { node, x: width, y, labelStart: Math.max(0, node.id.length - labelLength), incoming: [], outgoing: [] })
    })
    width += nodeWidth + (column.some(node => node.kind === 'branch') ? 116 : 80)
  }
  distinguishNames(nodes)
  const edges: Edge[] = body.edges
  for (const edge of edges) {
    nodes.get(edge.source)?.outgoing.push(edge)
    nodes.get(edge.target)?.incoming.push(edge)
  }
  const ports = new Map<Edge, { offset: number; spread: number }>()
  const joins = new Set<string>()
  for (const { node, incoming } of nodes.values()) {
    if (incoming.filter(edge => edge.kinds.includes('input')).length > 1) joins.add(node.id)
    const producers = new Map<string, Edge[]>()
    for (const edge of incoming) {
      const group = producers.get(edge.source) ?? []
      group.push(edge)
      producers.set(edge.source, group)
    }
    const ordered = [...producers].sort(([a], [b]) => (nodes.get(a)?.y ?? 0) - (nodes.get(b)?.y ?? 0))
    let port = 0
    for (const [, group] of ordered) {
      for (const [index, edge] of group.entries()) {
        ports.set(edge, { offset: portOffset(port, incoming.length), spread: portOffset(index, group.length) })
        port++
      }
    }
  }
  const indirect = indirectLinks(nodes)
  let mainInset = 16
  const lanes = [0, 0]
  const labels = new Map<number, CurveLabel[]>()
  for (const edge of edges) {
    const from = nodes.get(edge.source), to = nodes.get(edge.target)
    if (!from || !to || edge.target === failedAttempt) continue
    const x = from.x + nodeWidth, y = from.y + nodeHeight / 2
    const { offset, spread } = ports.get(edge) ?? { offset: 0, spread: 0 }
    const end = to.x, bottom = to.y + nodeHeight / 2 + offset
    const labeled = edge.kinds.includes('branch') || (joins.has(edge.target) && edge.input)
    const entry = portSize(to.incoming.length) < 8 ? end - 12 : end
    const finish = entry === end ? [end, bottom] : [entry, bottom, 'L', end, bottom]
    if (end - x <= 116) {
      const bend = (entry - x) * .56
      const lift = 2.5 * spread
      const path = ['M', x, y, 'C', x + bend, y + lift, entry - bend, bottom, ...finish].join(' ')
      const at = (t: number) => curveLabel(x, y, entry, bottom, bend, lift, t)
      const label = labeled ? at(.5) : undefined
      if (label) {
        const column = labels.get(x) ?? []
        column.push({ point: label, span: Math.abs(bottom - y), at })
        labels.set(x, column)
      }
      wires.push({ edge, secondary: false, path, label })
      continue
    }
    const side = y + bottom < height ? 0 : 1
    const direction = side === 0 ? -1 : 1
    const count = lanes[side] ?? 0
    const lane = count % 6
    lanes[side] = count + 1
    const track = (side === 0 ? 0 : height) + direction * (22 + lane * trackSpacing)
    const startX = x + 22 + lane * 4, endX = end - 22 - lane * 4
    const r = direction * 14
    const path = [
      'M', x, y, 'Q', startX, y, startX, y + r, 'V', track - r, 'Q', startX, track, startX + 14, track,
      'H', endX - 14, 'Q', endX, track, endX, track - r, 'V', bottom + r, 'Q', endX, bottom, ...finish,
    ].join(' ')
    const secondary = indirect.has(edge)
    if (!secondary) mainInset = Math.max(mainInset, lane * trackSpacing + 36)
    wires.push({ edge, path, secondary,
      label: labeled ? { x: (startX + endX) / 2 + 3 * spread, y: track } : undefined })
  }
  for (const column of labels.values()) staggerLabels(column)
  const tracks = Math.min(6, Math.max(...lanes))
  const inset = tracks ? (tracks - 1) * trackSpacing + 36 : 16
  const last = columns.at(-1)
  width -= last?.some(node => node.kind === 'branch') ? 116 : 80
  return { nodes, wires, width, height, inset, mainInset }
}

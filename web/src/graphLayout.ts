import type { GraphBody } from './api/graphTopology'
import type { TopologyEdge, TopologyNode } from './api/generated/run-events'

export const nodeWidth = 196
export const nodeHeight = 96
const gap = 72
const failedAttempt = '$fail_attempt'

type Edge = TopologyEdge & { input?: string | null }
export type Point = { x: number; y: number }
export type Position = Point & { node: TopologyNode; labelStart: number; incoming: Edge[]; outgoing: Edge[] }
export type Wire = { edge: Edge; secondary: boolean; path: string; label?: Point }
export type Layout = { nodes: Map<string, Position>; wires: Wire[]; width: number; height: number; inset: number; mainInset: number }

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

function curveLabel(x: number, y: number, end: number, bottom: number, bend: number, t: number): Point {
  const progress = t * t * (3 - 2 * t)
  return {
    x: x + (end - x) * progress + 3 * bend * t * (1 - t) * (1 - 2 * t),
    y: y + (bottom - y) * progress,
  }
}

type CurveLabel = { point: Point; at: (t: number) => Point }

function staggerLabels(column: CurveLabel[]) {
  const labelHeight = 23
  const occupied = new Map<number, number>()
  const slot = (y: number) => Math.floor(y / labelHeight)
  column.sort((a, b) => a.point.y - b.point.y)
  const crowded: CurveLabel[] = []
  for (const [index, curve] of column.entries()) {
    const y = curve.point.y
    const above = column[index - 1]?.point.y ?? -Infinity
    const below = column[index + 1]?.point.y ?? Infinity
    if (y - above < labelHeight || below - y < labelHeight) crowded.push(curve)
    else occupied.set(slot(y), y)
  }
  for (const { point, at } of crowded) {
    for (const t of [.6, .4, .55, .45, .5]) {
      const candidate = at(t)
      const row = slot(candidate.y)
      if ([row - 1, row, row + 1].some(key => Math.abs((occupied.get(key) ?? Infinity) - candidate.y) < labelHeight)) continue
      Object.assign(point, candidate)
      occupied.set(row, point.y)
      break
    }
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
  const ports = new Map<TopologyEdge, number>()
  const joins = new Set<string>()
  for (const { node, incoming } of nodes.values()) {
    if (incoming.filter(edge => edge.kinds.includes('input')).length > 1) joins.add(node.id)
    const ordered = [...incoming].sort((a, b) => (nodes.get(a.source)?.y ?? 0) - (nodes.get(b.source)?.y ?? 0))
    ordered.forEach((edge, index) => ports.set(edge, portOffset(index, ordered.length)))
  }
  const indirect = indirectLinks(nodes)
  let mainInset = 16
  const lanes = [0, 0]
  const labels = new Map<number, CurveLabel[]>()
  for (const edge of edges) {
    const from = nodes.get(edge.source), to = nodes.get(edge.target)
    if (!from || !to || edge.target === failedAttempt) continue
    const x = from.x + nodeWidth, y = from.y + nodeHeight / 2
    const end = to.x, bottom = to.y + nodeHeight / 2 + (ports.get(edge) ?? 0)
    const labeled = edge.kinds.includes('branch') || (joins.has(edge.target) && edge.input)
    const entry = portSize(to.incoming.length) < 8 ? end - 12 : end
    const finish = entry === end ? [end, bottom] : [entry, bottom, 'L', end, bottom]
    if (end - x <= 116) {
      const bend = (entry - x) * .56
      const path = ['M', x, y, 'C', x + bend, y, entry - bend, bottom, ...finish].join(' ')
      const at = (t: number) => curveLabel(x, y, entry, bottom, bend, t)
      const label = labeled ? at(.5) : undefined
      if (label) {
        const column = labels.get(x) ?? []
        column.push({ point: label, at })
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
    const track = (side === 0 ? 0 : height) + direction * (22 + lane * 10)
    const startX = x + 22 + lane * 4, endX = end - 22 - lane * 4
    const r = direction * 14
    const path = [
      'M', x, y, 'Q', startX, y, startX, y + r, 'V', track - r, 'Q', startX, track, startX + 14, track,
      'H', endX - 14, 'Q', endX, track, endX, track - r, 'V', bottom + r, 'Q', endX, bottom, ...finish,
    ].join(' ')
    const secondary = indirect.has(edge)
    if (!secondary) mainInset = Math.max(mainInset, (lane + 1) * 10 + 16)
    wires.push({ edge, path, secondary,
      label: labeled ? { x: (startX + endX) / 2, y: track } : undefined })
  }
  for (const column of labels.values()) staggerLabels(column)
  const inset = Math.min(6, Math.max(...lanes)) * 10 + 16
  const last = columns.at(-1)
  width -= last?.some(node => node.kind === 'branch') ? 116 : 80
  return { nodes, wires, width, height, inset, mainInset }
}

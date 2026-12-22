import type { GraphBody } from './api/graphTopology'
import type { TopologyEdge, TopologyNode } from './api/generated/run-events'

export const nodeWidth = 196
export const nodeHeight = 96
const gap = 72
const failedAttempt = '$fail_attempt'

export type Point = { x: number; y: number }
export type Position = Point & { node: TopologyNode; incoming: TopologyEdge[]; outgoing: TopologyEdge[] }
export type Wire = { edge: TopologyEdge; secondary: boolean; path: string; label?: Point }
export type Layout = { nodes: Map<string, Position>; wires: Wire[]; width: number; height: number; inset: number; mainInset: number }

export function portOffset(index: number, count: number) {
  return (index - (count - 1) / 2) * Math.min(24, (nodeHeight - 24) / Math.max(1, count - 1))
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
      nodes.set(node.id, { node, x: width, y, incoming: [], outgoing: [] })
    })
    width += nodeWidth + (column.some(node => node.kind === 'branch') ? 116 : 80)
  }
  for (const edge of body.edges) {
    nodes.get(edge.source)?.outgoing.push(edge)
    nodes.get(edge.target)?.incoming.push(edge)
  }
  const ports = new Map<TopologyEdge, number>()
  for (const { incoming } of nodes.values()) {
    const ordered = [...incoming].sort((a, b) => (nodes.get(a.source)?.y ?? 0) - (nodes.get(b.source)?.y ?? 0))
    ordered.forEach((edge, index) => ports.set(edge, portOffset(index, ordered.length)))
  }
  const indirect = indirectLinks(nodes)
  let mainInset = 16
  const lanes = [0, 0]
  for (const edge of body.edges) {
    const from = nodes.get(edge.source), to = nodes.get(edge.target)
    if (!from || !to || edge.target === failedAttempt) continue
    const x = from.x + nodeWidth, y = from.y + nodeHeight / 2
    const end = to.x, bottom = to.y + nodeHeight / 2 + (ports.get(edge) ?? 0)
    const branch = edge.kinds.includes('branch')
    if (end - x <= 116) {
      const bend = (end - x) * .56
      const path = ['M', x, y, 'C', x + bend, y, end - bend, bottom, end, bottom].join(' ')
      wires.push({ edge, secondary: false, path, label: branch ? { x: (x + end) / 2, y: (y + bottom) / 2 } : undefined })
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
      'H', endX - 14, 'Q', endX, track, endX, track - r, 'V', bottom + r, 'Q', endX, bottom, end, bottom,
    ].join(' ')
    const secondary = indirect.has(edge)
    if (!secondary) mainInset = Math.max(mainInset, (lane + 1) * 10 + 16)
    wires.push({ edge, path, secondary,
      label: branch ? { x: (startX + endX) / 2, y: track } : undefined })
  }
  const inset = Math.min(6, Math.max(...lanes)) * 10 + 16
  const last = columns.at(-1)
  width -= last?.some(node => node.kind === 'branch') ? 116 : 80
  return { nodes, wires, width, height, inset, mainInset }
}

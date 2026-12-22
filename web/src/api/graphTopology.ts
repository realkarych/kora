import type { GraphTopology, TopologyBody, TopologyEdge, TopologyNode } from './generated/run-events'
import { requestInspection, type RunScope, type Task } from './artifacts'
import type { PinnedGraph } from './runInputs'
import { exactMatch, hasExactKeys, isRecord, namespacePattern } from './runEvents'

export type GraphDefinition = { root: GraphBody; subgraphs: Map<string, GraphBody> }
export type GraphBody = TopologyBody & { layers: Map<string, number> }

const fields = ['graph', 'graph_version_id', 'number', 'root', 'subgraphs'] satisfies (keyof GraphTopology)[]
const nodeKinds = new Set<string>(['agent', 'command', 'human_input', 'branch', 'fan_out', 'subgraph', 'timer', 'wait_event'] satisfies TopologyNode['kind'][])
const edgeKinds = new Set<string>(['branch', 'control', 'input'] satisfies TopologyEdge['kinds'])

function name(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(namespacePattern, value)
}

function validNode(value: unknown): value is TopologyNode {
  return isRecord(value) && hasExactKeys(value, ['id', 'kind', 'body'])
    && name(value.id) && typeof value.kind === 'string' && nodeKinds.has(value.kind)
    && (value.kind === 'fan_out' || value.kind === 'subgraph' ? name(value.body) : value.body === null)
}

function validEdge(value: unknown): value is TopologyEdge {
  return isRecord(value) && hasExactKeys(value, Object.hasOwn(value, 'input')
    ? ['source', 'target', 'kinds', 'input'] : ['source', 'target', 'kinds'])
    && name(value.source) && (name(value.target) || value.target === '$fail_attempt')
    && Array.isArray(value.kinds) && value.kinds.length > 0 && value.kinds.length <= edgeKinds.size
    && value.kinds.every((kind: unknown) => typeof kind === 'string' && edgeKinds.has(kind))
    && new Set(value.kinds).size === value.kinds.length
    && (value.input == null || (name(value.input) && value.kinds.includes('input')))
}

type Link = Pick<TopologyEdge, 'source' | 'target'>

function layers(ids: Iterable<string>, links: Link[]) {
  const incoming = new Map(Array.from(ids, id => [id, 0]))
  const outgoing = new Map<string, string[]>()
  for (const { source, target } of links) {
    if (!incoming.has(source) || !incoming.has(target)) return null
    const next = outgoing.get(source) ?? []
    next.push(target)
    outgoing.set(source, next)
    incoming.set(target, (incoming.get(target) ?? 0) + 1)
  }
  const depths = new Map<string, number>()
  for (const [id, count] of incoming) if (!count) depths.set(id, 0)
  for (const [id, depth] of depths) {
    for (const child of outgoing.get(id) ?? []) {
      const count = (incoming.get(child) ?? 0) - 1
      incoming.set(child, count)
      if (!count) depths.set(child, depth + 1)
    }
  }
  return depths.size === incoming.size ? depths : null
}

function body(value: unknown, nested: boolean): GraphBody | null {
  if (!isRecord(value) || !hasExactKeys(value, ['nodes', 'edges'])) return null
  const { nodes, edges } = value
  if (!Array.isArray(nodes) || !nodes.length || !nodes.every(validNode)
    || !Array.isArray(edges) || !edges.every(validEdge)) return null
  const index = new Map(nodes.map(node => [node.id, node]))
  if (index.size !== nodes.length) return null
  const seen = new Map<string, TopologyEdge>()
  const ports = new Set<string>()
  for (const edge of edges) {
    const { source, target, kinds, input } = edge
    const key = source + '/' + target
    const previous = seen.get(key)
    if (previous && (!previous.input || !input || previous.kinds.join() !== kinds.join())) return null
    seen.set(key, edge)
    if (input) {
      const port = target + '/' + input
      if (ports.has(port)) return null
      ports.add(port)
    }
    const branch = kinds.includes('branch')
    if (branch && index.get(source)?.kind !== 'branch') return null
    if (target === '$fail_attempt' ? !nested || !branch || kinds.length !== 1 : branch && !kinds.includes('control')) return null
  }
  const levels = layers(index.keys(), edges.filter(edge => edge.target !== '$fail_attempt'))
  return levels && { nodes, edges, layers: levels }
}

function decode(row: unknown, page: PinnedGraph): GraphDefinition | null {
  if (!isRecord(row) || !hasExactKeys(row, fields) || row.graph !== page.graph
    || row.graph_version_id !== page.graph_version_id || row.number !== page.graph_version_number
    || !isRecord(row.subgraphs)) return null
  const root = body(row.root, false)
  if (!root) return null
  const subgraphs = new Map<string, GraphBody>()
  const calls: Link[] = []
  for (const [id, definition] of Object.entries(row.subgraphs)) {
    const nested = body(definition, true)
    if (!name(id) || !nested) return null
    subgraphs.set(id, nested)
    for (const node of nested.nodes) if (node.body) calls.push({ source: id, target: node.body })
  }
  if (!layers(subgraphs.keys(), calls) || root.nodes.some(node => node.body && !subgraphs.has(node.body))) return null
  return { root, subgraphs }
}

export function readTopology(scope: RunScope, page: PinnedGraph): Task<GraphDefinition> {
  const path = 'launchable-graphs/' + encodeURIComponent(page.graph) + '/topology?graph_version=' + encodeURIComponent(page.graph_version_id)
  return requestInspection(scope, path, row => decode(row, page))
}

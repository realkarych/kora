import type { RunEvent, TopologyNode } from './api/generated/run-events'
import type { GraphDefinition } from './api/graphTopology'
import { attemptUpdate, reviewRequested } from './runStates'

export type Evidence = {
  events: RunEvent[]
  update?: RunEvent
  branch?: RunEvent
  state?: string
  observation?: RunEvent
  review: boolean
  duration?: string
}

export const kinds = {
  agent: ['Agent', 'agent'], command: ['Command', 'command'], human_input: ['Human input', 'human'],
  branch: ['Branch', 'branch'], subgraph: ['Subgraph', 'graphs'], fan_out: ['Fan out', 'graph'],
  timer: ['Timer', 'clock'], wait_event: ['Wait for event', 'inbox'],
} as const satisfies Record<TopologyNode['kind'], readonly [string, string]>

function duration(events: RunEvent[], end: RunEvent | undefined) {
  if (!end || !['node.succeeded', 'node.failed', 'node.cancelled'].includes(end.kind)) return
  const start = events.find(event => event.attempt_id === end.attempt_id &&
    (event.kind === 'node.running' || (event.attempt_id !== null && event.kind === 'attempt.claimed')))
  return start && elapsed(start, end)
}

export function elapsed(start: RunEvent, end: RunEvent) {
  if (start.id >= end.id || start.at > end.at) return
  const ms = Date.parse(end.at) - Date.parse(start.at)
  if (!Number.isFinite(ms) || ms < 0) return
  return ms ? formatElapsed(ms) : '<1 ms'
}

export function formatElapsed(ms: number) {
  if (ms < 1000) return String(ms) + ' ms'
  const seconds = Math.round(ms / 100) / 10
  if (seconds < 60) return seconds.toFixed(1) + ' s'
  const minutes = Math.round(ms / 6000) / 10
  if (minutes < 60) return minutes.toFixed(1) + ' min'
  return (ms / 3600000).toFixed(1) + ' h'
}

export function stepEvidence(events: RunEvent[], finished: boolean) {
  const instances = new Map<string, RunEvent[]>()
  for (const event of events) {
    const node = event.node_instance_id
    if (!node) continue
    const history = instances.get(node) ?? []
    history.push(event)
    instances.set(node, history)
  }
  const result = new Map<string, Evidence | null>()
  for (const history of instances.values()) {
    const paths = new Set(history.flatMap(item => item.node_path ? [item.node_path] : []))
    const [path] = paths
    if (!path || paths.size !== 1) continue
    if (result.has(path)) {
      result.set(path, null)
      continue
    }
    const update = history.find(event => event.kind.startsWith('node.'))
    const attempt = update && attemptUpdate(history, update)
    const branch = history.find(event => event.kind === 'branch.selected')
    result.set(path, {
      events: history, update, branch, duration: duration(history, update),
      state: attempt?.state ?? update?.kind.slice(5), observation: attempt?.observation ? attempt.event : undefined,
      review: !!update && !finished && reviewRequested(events, update),
    })
  }
  return result
}

export function stepKind(definition: GraphDefinition | undefined, nodePath: string | null | undefined): TopologyNode['kind'] | null {
  if (!definition || !nodePath) return null
  let body = definition.root
  const segments = nodePath.split('.')
  for (let index = 0; index < segments.length; index++) {
    const segment = segments[index]
    if (!segment) return null
    const id = segment.split('@')[0]
    const node = body.nodes.find(item => item.id === id)
    if (!node) return null
    if (index === segments.length - 1) return node.kind
    if (!node.body) return null
    const nested = definition.subgraphs.get(node.body)
    if (!nested) return null
    body = nested
  }
  return null
}

function callChoice(definition: GraphDefinition, call: string) {
  if (!call.includes('@')) return
  const owner = definition.root.nodes.find(node => node.id === call.split('@')[0])
  if (!owner?.body) return
  const body = definition.subgraphs.get(owner.body)
  return body && { body, prefix: call + '.', label: owner.body + ' · ' + call }
}

export function bodyChoices(definition: GraphDefinition, evidence: Map<string, Evidence | null>, selected?: string) {
  const choices = new Map([['', { body: definition.root, prefix: '', label: 'Root graph' }]])
  for (const [name, body] of definition.subgraphs) choices.set(name, { body, prefix: '', label: name + ' · definition' })
  for (const path of evidence.keys()) {
    const [call] = path.split('.')
    if (!call || choices.has(call)) continue
    const entry = callChoice(definition, call)
    if (entry) choices.set(call, entry)
  }
  if (selected && !choices.has(selected)) {
    const entry = callChoice(definition, selected)
    if (entry) choices.set(selected, entry)
  }
  return choices
}

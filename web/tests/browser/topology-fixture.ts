import type { Page } from 'playwright'
import { origin, root } from './run-list.ts'
import { eventGraph, saved } from './run-result.ts'

export function button(page: Page, name: string) {
  return page.getByRole('button', { name, exact: true })
}

export const run = saved.run_id
export const url = origin + '/console/runs/default/' + run
export const pin = { ...eventGraph, graph: 'route_ticket', graph_version_number: 2 }
export const version = origin + root + 'launchable-graphs/route_ticket/topology?graph_version=' + pin.graph_version_id
export const recorded = '2026-12-16T09:00:00.123456Z'
export const pagePath = origin + root + 'runs/' + run + '/events?**'
export const rootBody = {
  nodes: [
    { id: 'match', kind: 'agent', body: null }, { id: 'route', kind: 'branch', body: null },
    { id: 'link', kind: 'command', body: null }, { id: 'manual', kind: 'command', body: null },
  ],
  edges: [
    { source: 'match', target: 'route', kinds: ['input'] },
    { source: 'route', target: 'manual', kinds: ['branch', 'control'] },
    { source: 'route', target: 'link', kinds: ['branch', 'control'] },
    { source: 'match', target: 'manual', kinds: ['input'] },
  ],
}
export const topology = {
  graph: pin.graph, graph_version_id: pin.graph_version_id, number: pin.graph_version_number,
  root: rootBody, subgraphs: {},
}

export const extended = { ...topology, root: {
  nodes: [...rootBody.nodes, { id: 'done', kind: 'command', body: null }],
  edges: [...rootBody.edges, { source: 'manual', target: 'done', kinds: ['input'] },
    { source: 'match', target: 'done', kinds: ['control'] }],
} }

export function chain(names: string[]) {
  return {
    nodes: names.map(id => ({ id, kind: 'agent', body: null })),
    edges: names.slice(1).map((target, i) => ({ source: names[i], target, kinds: ['input'] })),
  }
}

export function row(index: number, kind: string, path?: string, n = 0) {
  return {
    id: 'event_' + String(index).padStart(26, '0'), run_id: run, at: recorded, kind,
    node_path: path ?? null, node_instance_id: path ? 'node_' + String(n).padStart(26, '0') : null,
    attempt_id: path === 'manual' ? saved.attempt_id : null, actor: { kind: 'system', component: 'scheduler' },
  }
}
export const history = {
  ...pin, observed_at: recorded, next_cursor: null,
  items: [
    row(10, 'run.failed'), { ...row(9, 'node.failed', 'manual', 4), reason: 'unknown_candidate_id' },
    { ...row(8, 'node.running', 'manual', 4), at: '2026-12-16T08:59:59.381456Z' },
    row(7, 'node.skipped', 'link', 3), row(6, 'node.succeeded', 'route', 2),
    { ...row(5, 'branch.selected', 'route', 2), selected_targets: ['manual'] },
    row(4, 'node.succeeded', 'match', 1), row(3, 'run.started'),
  ],
}

import type { ListRunEventsResponse, RunEvent } from './api/generated/run-events'
import type { PinnedGraph } from './api/runInputs'
import type { Selection } from './runNavigation'

export type Inspection = Selection & {
  stepId?: string
  marker?: Pick<Selection, 'event' | 'recorded'>
  exact?: { opener?: string; path: RunEvent['node_path']; kind: string; at: string; pin: PinnedGraph }
}

export function sameGraph(page: PinnedGraph, pin: PinnedGraph) {
  return page.graph === pin.graph && page.graph_version_id === pin.graph_version_id
    && page.graph_version_number === pin.graph_version_number
}

export function exactEvent(event: RunEvent, page: PinnedGraph, opener?: string): Inspection {
  const { graph, graph_version_id, graph_version_number } = page
  return {
    event: event.id, node: event.node_instance_id, recorded: event.attempt_id, attempt: event.attempt_id,
    exact: { opener, path: event.node_path, kind: event.kind, at: event.at, pin: { graph, graph_version_id, graph_version_number } },
  }
}

export function checkedSelection(page: ListRunEventsResponse, selection: Inspection | null) {
  if (!selection) return null
  const opening = page.items.find(item => item.id === selection.event)
  if (!opening || opening.node_instance_id !== selection.node || opening.attempt_id !== selection.recorded) return null
  const exact = selection.exact
  if (exact && (!sameGraph(page, exact.pin) || opening.node_path !== exact.path
    || opening.kind !== exact.kind || opening.at !== exact.at)) return null
  const marker = selection.marker
  const source = marker ? page.items.find(item => item.id === marker.event) : opening
  if (!source || source.node_instance_id !== selection.node || (marker && source.attempt_id !== marker.recorded)) return null
  if (selection.stepId && source.kind !== 'branch.selected') {
    const latest = page.items.find(item => item.node_instance_id === selection.node && item.kind.startsWith('node.'))
    if (latest !== source) {
      if (!latest || !source.node_instance_id || !['node.waiting', 'node.queued', 'node.running', 'node.started'].includes(source.kind)
        || latest.id <= source.id || (source.node_path && latest.node_path && source.node_path !== latest.node_path)
        || (source.attempt_id && latest.attempt_id !== source.attempt_id)
        || (selection.attempt && selection.attempt !== latest.attempt_id)) return null
      return { ...selection, marker: { event: latest.id, recorded: latest.attempt_id } }
    }
  }
  if (selection.attempt === null || source.attempt_id === selection.attempt) return selection
  return source.node_instance_id !== null && page.items.some(item => item.node_instance_id === source.node_instance_id
    && item.attempt_id === selection.attempt) ? selection : null
}

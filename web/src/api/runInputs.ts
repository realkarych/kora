import { objectText, requestInspection, type RunScope, type Task } from './artifacts'
import type { LaunchableGraphDetails, RunInputs } from './generated/run-events'
import { hasExactKeys, isRecord } from './runEvents'

export type PinnedGraph = Pick<RunInputs, 'graph' | 'graph_version_id' | 'graph_version_number'>
const fields = ['run_id', 'graph', 'graph_version_id', 'graph_version_number', 'params', 'truncated'] satisfies (keyof RunInputs)[]
const schemaFields = ['graph', 'graph_version_id', 'number', 'params_schema'] satisfies (keyof LaunchableGraphDetails)[]

export function readInputs(scope: RunScope, page: PinnedGraph): Task<{ json: string | null }> {
  return requestInspection(scope, 'runs/' + scope.run + '/inputs', row => {
    if (!isRecord(row) || !hasExactKeys(row, fields) || row.run_id !== scope.run || row.graph !== page.graph
      || row.graph_version_id !== page.graph_version_id || row.graph_version_number !== page.graph_version_number) return null
    if (row.truncated === true && row.params === null) return { json: null }
    if (row.truncated !== false) return null
    const json = objectText(row.params)
    return json !== null && new TextEncoder().encode(json).length <= 16384 ? { json: objectText(row.params, true) } : null
  })
}

export function readPinnedSchema(scope: RunScope, page: PinnedGraph): Task<string> {
  const path = 'launchable-graphs/' + encodeURIComponent(page.graph) + '?graph_version=' + encodeURIComponent(page.graph_version_id)
  return requestInspection(scope, path, row => {
    if (!isRecord(row) || !hasExactKeys(row, schemaFields) || row.graph !== page.graph
      || row.graph_version_id !== page.graph_version_id || row.number !== page.graph_version_number) return null
    return objectText(row.params_schema, true)
  })
}

import { count, digest, identity, requestInspection, type RunScope, type Task } from './artifacts'
import { hasExactKeys, isRecord } from './runEvents'

export type Preview = {
  run_id: string
  run_status: 'pending' | 'running' | 'succeeded' | 'failed' | 'cancelled'
  revision: string
  cancellable: boolean
  affected_nodes: number
  affected_attempts: number
  outstanding_attempts: number
  offset: number
  node_ids: string[]
  attempt_ids: string[]
  next_cursor: string | null
}

export type Receipt = {
  run_id: string
  status: 'cancelled' | 'cancellation_requested'
  outstanding_attempts: number
}

const fields = ['run_id', 'run_status', 'revision', 'cancellable', 'affected_nodes', 'affected_attempts',
  'outstanding_attempts', 'offset', 'node_ids', 'attempt_ids', 'next_cursor']
const statuses = ['pending', 'running', 'succeeded', 'failed', 'cancelled']

function ids(values: unknown, size: number, prefix: string, previous = '') {
  if (!Array.isArray(values) || values.length !== size) return false
  for (const value of values as unknown[]) {
    if (!identity(value, prefix) || value <= previous) return false
    previous = value
  }
  return true
}

function preview(row: unknown, run: string, prior?: Preview): row is Preview {
  if (!isRecord(row) || !hasExactKeys(row, fields) || row.run_id !== run || !digest(row.revision)
    || typeof row.run_status !== 'string' || !statuses.includes(row.run_status)
    || typeof row.cancellable !== 'boolean' || !count(row.affected_nodes) || !count(row.affected_attempts)
    || !count(row.outstanding_attempts) || row.affected_attempts > row.outstanding_attempts
    || (row.cancellable && !['pending', 'running'].includes(row.run_status))) return false
  const offset = prior ? prior.offset + 50 : 0
  const total = row.affected_nodes + row.affected_attempts
  const end = Math.min(offset + 50, total)
  const nodes = Math.max(0, Math.min(end, row.affected_nodes) - offset)
  return count(total) && row.offset === offset && (!offset || offset < total)
    && (!total || (row.cancellable && row.run_status === 'running'))
    && (!prior || (prior.revision === row.revision && prior.run_status === row.run_status
      && prior.affected_nodes === row.affected_nodes && prior.affected_attempts === row.affected_attempts
      && prior.outstanding_attempts === row.outstanding_attempts))
    && ids(row.node_ids, nodes, 'node_', prior?.node_ids.at(-1))
    && ids(row.attempt_ids, end - offset - nodes, 'att_', prior?.attempt_ids.at(-1))
    && row.next_cursor === (end < total ? row.revision + '.' + String(end) : null)
}

export function previewCancellation(scope: RunScope, prior?: Preview): Task<Preview> {
  const query = prior?.next_cursor ? '?cursor=' + encodeURIComponent(prior.next_cursor) : ''
  return requestInspection(scope, 'runs/' + scope.run + '/cancel-preview' + query,
    row => preview(row, scope.run, prior) ? row : null)
}

export function cancelRun(scope: RunScope, revision: string): Task<Receipt> {
  return requestInspection(scope, 'runs/' + scope.run + '/cancel', row => {
    if (!isRecord(row) || !hasExactKeys(row, ['run_id', 'status', 'outstanding_attempts'])
      || row.run_id !== scope.run || !count(row.outstanding_attempts)
      || (row.status !== 'cancelled' && row.status !== 'cancellation_requested')
      || (row.status === 'cancelled') !== (row.outstanding_attempts === 0)) return null
    return { run_id: scope.run, status: row.status, outstanding_attempts: row.outstanding_attempts }
  }, revision)
}

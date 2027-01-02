import { benchmarkKind, earliestExpiry, reconcileMatrixRun, reconcileReviewReceipt, reconcileStop, type BenchmarkKind, type Review, type ReviewScope } from './api/runReview'
import { isRecord } from './api/runEvents'

type Entry = Record<string, unknown>
type Receipt = { expires: number | null } & (
  | { action: 'stop'; entry: Entry | null; expectedKind?: BenchmarkKind }
  | { action: 'matrix_run'; entry: Entry }
)
type Receipts = ReadonlyMap<string, Receipt>

function evidence(view: Review, receipts: Receipts) {
  const settledKeys = new Set(receipts.keys())
  for (const report of view.matrices) {
    if (report.state !== 'running') settledKeys.add(report.key)
  }
  return { view, receipts, settledKeys }
}

export type Evidence = ReturnType<typeof evidence>

function remember(receipts: Map<string, Receipt>, key: string, receipt: Receipt) {
  receipts.set(key, receipt)
  if (receipts.size > 32) {
    const oldest = receipts.keys().next().value
    if (oldest !== undefined) receipts.delete(oldest)
  }
}

function stopped(previous: Evidence, view: Review, key: string, entry: Entry, expectedKind?: BenchmarkKind) {
  const receipts = new Map(previous.receipts)
  remember(receipts, key, { action: 'stop', expectedKind, entry, expires: earliestExpiry(null, entry) })
  return evidence(view, receipts)
}

export function matrixStopped(previous: Evidence, key: string, entry: Entry) {
  const view = reconcileStop(previous.view, key, entry, undefined, 'matrix')
  return stopped(previous, view, key, entry, 'matrix')
}

export function savedEvidence(scope: ReviewScope, previous: Evidence, action: string, operation: object, response: Entry) {
  const view = reconcileReviewReceipt(scope, previous.view, action, operation, response)
  if (!view) throw new Error()
  if (action !== 'stop') return { ...previous, view }
  if (!isRecord(operation) || typeof operation.benchmark_key !== 'string' || !isRecord(response.entry)) throw new Error()
  const key = operation.benchmark_key
  return stopped(previous, view, key, response.entry, benchmarkKind(previous.view, key) ?? undefined)
}

export function matrixResult(previous: Evidence, entry: Entry) {
  const key = entry.key
  if (typeof key !== 'string') throw new Error()
  const settled = previous.receipts.has(key)
  const view = reconcileMatrixRun(previous.view, key, entry, undefined, settled)
  if (settled || !isRecord(entry.matrix) || entry.matrix.state === 'running'
    || !view.matrices.some(report => report.key === key && report.state !== 'running')) {
    return evidence(view, previous.receipts)
  }
  const receipts = new Map(previous.receipts)
  remember(receipts, key, { action: 'matrix_run', entry, expires: earliestExpiry(null, entry) })
  return evidence(view, receipts)
}

function cancelledKeys(view: Review) {
  return [
    ...view.matrices.filter(item => item.state === 'cancelled').map(item => item.key),
    ...view.unscored.filter(item => item.state === 'cancelled').map(item => item.key),
    ...view.comparisons.filter(item => /^Manual release · cancelled · /u.test(item.decision)).map(item => item.key),
  ]
}

export function refreshedEvidence(view: Review, atStart?: Receipts, current?: Receipts) {
  if (!view.operator) return evidence(view, new Map())
  const receipts = new Map(current)
  const now = Date.now()
  for (const [key, receipt] of receipts) {
    if (receipt.expires !== null && receipt.expires <= now) {
      receipts.delete(key)
      continue
    }
    const missing = benchmarkKind(view, key) === null
    if (missing && atStart?.get(key) === receipt) {
      receipts.delete(key)
      continue
    }
    if (!missing && !view.running.includes(key)) continue
    if (receipt.action === 'matrix_run') view = reconcileMatrixRun(view, key, receipt.entry)
    else if (receipt.entry) view = reconcileStop(view, key, receipt.entry, undefined, receipt.expectedKind)
  }
  for (const key of cancelledKeys(view)) {
    if (!receipts.has(key)) remember(receipts, key, { action: 'stop', entry: null, expires: view.expires })
  }
  return evidence(view, receipts)
}

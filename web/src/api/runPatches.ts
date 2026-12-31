import { count, digest, identity, requestInspection, type RunScope, type Task } from './artifacts'
import { csrfToken, readAuthMode } from './currentSession'
import { exactMatch, hasExactKeys, isRecord, nodePath } from './runEvents'

export type PatchSummary = {
  attempt_id: string
  node_path: string
  base_rev: string
  size_bytes: number
  sha256: string
  empty: boolean
  availability: 'available' | 'worker_only' | 'expired' | 'restricted'
}

const emptyDigest = 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
const invalid = { kind: 'failed' as const, code: 'CLT003', requestId: null, errorRequestId: null }
const pageBytes = 196608
const fields = ['attempt_id', 'node_path', 'base_rev', 'size_bytes', 'sha256', 'empty', 'availability'] as const

function summary(item: unknown): item is PatchSummary {
  return isRecord(item) && hasExactKeys(item, fields) && identity(item.attempt_id, 'att_')
    && nodePath(item.node_path) && typeof item.base_rev === 'string'
    && exactMatch(/^[a-f0-9]{40}(?:[a-f0-9]{24})?$/u, item.base_rev)
    && count(item.size_bytes) && item.size_bytes <= 8388608 && digest(item.sha256)
    && item.empty === (item.size_bytes === 0) && item.empty === (item.sha256 === emptyDigest)
    && (item.availability === 'available' || item.availability === 'worker_only'
      || item.availability === 'expired' || item.availability === 'restricted')
}

function envelope(row: unknown, scope: RunScope): row is { items: PatchSummary[]; chunk: unknown } {
  if (!isRecord(row) || !hasExactKeys(row, ['namespace', 'run_id', 'items', 'chunk'])
    || row.namespace !== scope.namespace || row.run_id !== scope.run
    || !Array.isArray(row.items) || row.items.length > 512) return false
  let previous = ''
  for (const item of row.items) {
    if (!summary(item) || item.attempt_id <= previous) return false
    previous = item.attempt_id
  }
  return true
}

export function readRunPatches(scope: RunScope): Task<PatchSummary[]> {
  if (readAuthMode() !== 'oidc') return () => Promise.resolve(invalid)
  return requestInspection(scope, 'runs/' + scope.run + '/patches', row =>
    envelope(row, scope) && row.chunk === null ? row.items : null)
}

function page(row: unknown, scope: RunScope, patch: PatchSummary, offset: number) {
  if (!envelope(row, scope) || row.items.length !== 1) return null
  const { items: [item], chunk } = row
  const end = Math.min(offset + pageBytes, patch.size_bytes)
  const next = end === patch.size_bytes ? null : end
  if (!item || !fields.every(key => item[key] === patch[key]) || !isRecord(chunk)
    || !hasExactKeys(chunk, ['offset', 'data_base64', 'next_offset'])
    || chunk.offset !== offset || chunk.next_offset !== next || typeof chunk.data_base64 !== 'string'
    || chunk.data_base64.length !== 4 * Math.ceil((end - offset) / 3)) return null
  const binary = atob(chunk.data_base64)
  if (binary.length !== end - offset || btoa(binary) !== chunk.data_base64) return null
  return { binary, next }
}

export function readPatchFile(scope: RunScope, patch: PatchSummary): Task<Blob> {
  return async signal => {
    const cancelled = () => signal.aborted || csrfToken() !== scope.marker
    if (readAuthMode() !== 'oidc' || !summary(patch) || patch.availability !== 'available') return invalid
    const bytes = new Uint8Array(patch.size_bytes)
    const path = 'runs/' + scope.run + '/patches?attempt_id=' + patch.attempt_id + '&offset='
    let offset = 0
    for (;;) {
      const result = await requestInspection(scope, path + String(offset), row => page(row, scope, patch, offset))(signal)
      if (result.kind === 'failed') return result
      if (cancelled()) return invalid
      const { binary, next } = result.value
      for (let i = 0; i < binary.length; i++) bytes[offset + i] = binary.charCodeAt(i)
      if (next === null) break
      offset = next
    }
    const hash = await crypto.subtle.digest('SHA-256', bytes)
    const hex = Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('')
    if (cancelled() || patch.sha256 !== hex) return invalid
    return { kind: 'ready', value: new Blob([bytes], { type: 'application/octet-stream' }) }
  }
}

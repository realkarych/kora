import { count, digest, identity, jsonText, requestInspection, type RunScope, type Task } from './artifacts'
import { exactMatch, hasExactKeys, instant, isRecord, nodePath } from './runEvents'

export const sections = ['prompt', 'validation', 'raw_output', 'turns'] as const
type Section = typeof sections[number]
type View = 'outline' | Section
type RequestState = 'prepared' | 'dispatched' | 'unknown'
type Availability = 'present' | 'truncated' | 'masked'
type SectionStatus = {
  availability: Availability | 'unavailable' | 'expired' | 'missing'
  source_bytes: number | null
  retained_bytes: number | null
  digest: string | null
}
const jsonTypes = ['string', 'number', 'integer', 'boolean', 'null', 'array', 'object'] as const
const rules = [
  'invalid_json', 'type', 'required', 'enum', 'const', 'maxLength', 'minLength', 'minimum', 'maximum',
  'exclusiveMaximum', 'exclusiveMinimum', 'multipleOf', 'minItems', 'maxItems', 'uniqueItems', 'minProperties',
  'maxProperties', 'anyOf', 'oneOf', 'additionalProperties', 'missing_input', 'size_limit', 'depth_limit',
  'schema_mismatch', 'missing_output', 'expected_one_active_input',
] as const
export type Diagnosis = {
  stage: 'input_selection' | 'parse' | 'schema' | 'projection' | 'policy' | 'harness'
  rule: typeof rules[number]
  instance_path: string | null
  expected: string | null
  actual: typeof jsonTypes[number] | null
  line: number | null
  column: number | null
}
type Span = {
  span_id: string
  parent_span_id: string | null
  kind: 'attempt' | 'request_prepare' | 'model_turn' | 'tool_call' | 'validation'
  name: string
  status: 'ok' | 'error' | 'cancelled' | 'unknown'
  started_at: string | null
  ended_at: string | null
  duration_ms: number | null
}
export type Turn = {
  seq: number
  role: 'user' | 'assistant' | 'tool'
  kind: 'message' | 'tool_call' | 'tool_result' | 'candidate'
  call_id: string | null
  tool_name: string | null
  is_error: boolean
  text: string
  truncated: boolean
  masked: boolean
  timestamp: string | null
}
type Header = {
  namespace: string
  run_id: string
  attempt_id: string
  node_path: string
  node_kind: string
  attempt_number: number
  subgraph_attempt: number
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled'
  error_class: string | null
}
type RequestInfo = { instruction_digest: string | null; schema_digest: string | null; harness_wrapper_note: string | null }
type Page = { truncated: boolean; next_cursor: string | null }
type Chunk = Page & { offset_bytes: number; total_bytes: number }
export type Outline = Header & RequestInfo & {
  view: 'outline'
  request_state: RequestState | 'unavailable'
  harness: string | null
  model: string | null
  sections: Record<Section, SectionStatus>
  validation_diagnosis: Diagnosis | null
  spans: Span[]
  turn_count: number | null
  tool_call_count: number | null
  next_recommended_view: Section | null
}
export type Prompt = Header & RequestInfo & Chunk & {
  view: 'prompt'
  request_state: RequestState
  render_profile: string
  prompt_chunk: string
  resolved_inputs: string | null
  resolved_inputs_truncated: boolean
}
export type Trace = Outline | Prompt
  | Header & { view: 'validation'; diagnosis: Diagnosis | null; candidate_index: number | null; schema_digest: string | null }
  | Header & Chunk & { view: 'raw_output'; availability: Availability; candidate_index: number; content_chunk: string; masked: boolean }
  | Header & Page & { view: 'turns'; availability: Availability; turns: Turn[] }

export type Query = { view: View; cursor?: string; limit?: number; max_bytes?: number }

const header = ['namespace', 'run_id', 'attempt_id', 'node_path', 'node_kind', 'attempt_number', 'subgraph_attempt',
  'status', 'error_class', 'view']
const requestInfo = ['request_state', 'instruction_digest', 'schema_digest', 'harness_wrapper_note']
const page = ['truncated', 'next_cursor']
const chunk = [...page, 'offset_bytes', 'total_bytes']
const fields: Record<View, string[]> = {
  outline: [...requestInfo, 'harness', 'model', 'sections', 'validation_diagnosis', 'spans', 'turn_count',
    'tool_call_count', 'next_recommended_view'],
  prompt: [...requestInfo, ...chunk, 'render_profile', 'prompt_chunk', 'resolved_inputs', 'resolved_inputs_truncated'],
  validation: ['diagnosis', 'candidate_index', 'schema_digest'],
  raw_output: [...chunk, 'availability', 'candidate_index', 'content_chunk', 'masked'],
  turns: [...page, 'availability', 'turns'],
}
const available = ['present', 'truncated', 'masked']
const states = ['prepared', 'dispatched', 'unknown']

function oneOf(value: unknown, options: readonly string[]) {
  return typeof value === 'string' && options.includes(value)
}

function optionalText(value: unknown) {
  return value === null || typeof value === 'string'
}

function optionalCount(value: unknown) {
  return value === null || count(value)
}

function positive(value: unknown) {
  return count(value) && value > 0
}

function optionalDigest(value: unknown) {
  return value === null || digest(value)
}

function status(value: unknown) {
  return isRecord(value) && hasExactKeys(value, ['availability', 'source_bytes', 'retained_bytes', 'digest'])
    && oneOf(value.availability, [...available, 'unavailable', 'expired', 'missing'])
    && optionalCount(value.source_bytes) && optionalCount(value.retained_bytes) && optionalDigest(value.digest)
}

const expectedPattern = /^(?:string|number|integer|boolean|null|array|object)(?: \((?:maxLength|minLength|minimum|maximum|exclusiveMinimum|exclusiveMaximum|multipleOf|minItems|maxItems|minProperties|maxProperties) -?[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?\))?$/u

function position(value: unknown) {
  return value === null || (count(value) && value >= 1 && value <= 1048577)
}

function diagnosis(value: unknown) {
  return value === null || (isRecord(value)
    && hasExactKeys(value, ['stage', 'rule', 'instance_path', 'expected', 'actual', 'line', 'column'])
    && oneOf(value.stage, ['input_selection', 'parse', 'schema', 'projection', 'policy', 'harness'])
    && oneOf(value.rule, rules)
    && (value.instance_path === null || (typeof value.instance_path === 'string' && value.instance_path.length <= 256
      && exactMatch(/^(?:\/(?:[ -.0-}]|~[01])*)*$/u, value.instance_path)))
    && (value.expected === null || (typeof value.expected === 'string' && value.expected.length <= 128
      && exactMatch(expectedPattern, value.expected)))
    && (value.actual === null || oneOf(value.actual, jsonTypes))
    && position(value.line) && position(value.column))
}

function timestamp(value: unknown) {
  if (value === null) return true
  if (typeof value !== 'string') return false
  const parts = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?(?:Z|\+00:00)$/u.exec(value)
  return parts?.[1] !== undefined && instant(parts[1] + '.' + (parts[2] ?? '').padEnd(6, '0') + 'Z')
}

function span(value: unknown) {
  return isRecord(value) && hasExactKeys(value, ['span_id', 'parent_span_id', 'kind', 'name', 'status',
    'started_at', 'ended_at', 'duration_ms'])
    && typeof value.span_id === 'string' && optionalText(value.parent_span_id) && typeof value.name === 'string'
    && value.name.length > 0 && Array.from(value.name).length <= 256
    && oneOf(value.kind, ['attempt', 'request_prepare', 'model_turn', 'tool_call', 'validation'])
    && oneOf(value.status, ['ok', 'error', 'cancelled', 'unknown'])
    && timestamp(value.started_at) && timestamp(value.ended_at) && optionalCount(value.duration_ms)
}

function turn(value: unknown) {
  return isRecord(value) && hasExactKeys(value, ['seq', 'role', 'kind', 'call_id', 'tool_name', 'is_error', 'text',
    'truncated', 'masked', 'timestamp']) && count(value.seq) && oneOf(value.role, ['user', 'assistant', 'tool'])
    && oneOf(value.kind, ['message', 'tool_call', 'tool_result', 'candidate'])
    && optionalText(value.call_id) && optionalText(value.tool_name) && typeof value.is_error === 'boolean'
    && typeof value.text === 'string' && typeof value.truncated === 'boolean' && typeof value.masked === 'boolean'
    && timestamp(value.timestamp)
}

function validCursor(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(/^[!-~]{1,256}$/u, value)
}

type Wire = Exclude<Trace, Prompt> | Omit<Prompt, 'resolved_inputs'> & { resolved_inputs: unknown }

function validTrace(row: unknown, scope: RunScope, attempt: string, query: Query): row is Wire {
  const { view, cursor, limit, max_bytes } = query
  if (!isRecord(row) || row.view !== view || !hasExactKeys(row, [...header, ...fields[view]])
    || row.namespace !== scope.namespace || row.run_id !== scope.run || row.attempt_id !== attempt
    || !nodePath(row.node_path) || typeof row.node_kind !== 'string' || !positive(row.attempt_number)
    || !count(row.subgraph_attempt) || !oneOf(row.status, ['queued', 'running', 'succeeded', 'failed', 'cancelled'])
    || !optionalText(row.error_class)) return false
  if (view === 'validation') return diagnosis(row.diagnosis) && optionalCount(row.candidate_index) && optionalDigest(row.schema_digest)
  if ((view === 'outline' || view === 'prompt') && (!optionalDigest(row.instruction_digest)
    || !optionalDigest(row.schema_digest) || !optionalText(row.harness_wrapper_note))) return false
  if (view === 'outline') {
    const parts = row.sections
    return oneOf(row.request_state, [...states, 'unavailable']) && optionalText(row.harness) && optionalText(row.model)
      && isRecord(parts) && hasExactKeys(parts, sections) && sections.every(key => status(parts[key]))
      && diagnosis(row.validation_diagnosis) && (row.validation_diagnosis === null
        || (isRecord(parts.validation) && oneOf(parts.validation.availability, available)))
      && Array.isArray(row.spans) && row.spans.every(span)
      && optionalCount(row.turn_count) && optionalCount(row.tool_call_count)
      && (row.next_recommended_view === null || oneOf(row.next_recommended_view, sections))
  }
  if (typeof row.truncated !== 'boolean' || (row.next_cursor !== null
    && (!validCursor(row.next_cursor) || row.next_cursor === cursor))) return false
  if (view === 'turns') return oneOf(row.availability, available) && Array.isArray(row.turns)
    && row.turns.length > 0 && row.turns.length <= (limit ?? 20) && row.turns.every(turn)
    && row.turns.reduce((sum: number, item: Turn) => sum + new TextEncoder().encode(item.text).length, 0) <= (max_bytes ?? 65536)
  const text = view === 'prompt' ? row.prompt_chunk : row.content_chunk
  if (typeof text !== 'string' || !count(row.offset_bytes) || !count(row.total_bytes)) return false
  const bytes = new TextEncoder().encode(text).length
  const end = row.offset_bytes + bytes
  if ((!cursor && row.offset_bytes !== 0) || bytes > (max_bytes ?? 65536) || end > row.total_bytes
    || (row.next_cursor !== null && ((!bytes && end < row.total_bytes) || (view === 'prompt' && end === row.total_bytes)))
    || (end < row.total_bytes && row.next_cursor === null && !row.truncated)) return false
  if (view === 'raw_output') return oneOf(row.availability, available) && count(row.candidate_index) && typeof row.masked === 'boolean'
  return oneOf(row.request_state, states) && typeof row.render_profile === 'string'
    && typeof row.resolved_inputs_truncated === 'boolean'
    && (row.resolved_inputs === null || (!cursor && !row.resolved_inputs_truncated))
}

export function readAttemptTrace(scope: RunScope, attempt: string, query: Query): Task<Trace> {
  const { view, cursor, limit, max_bytes } = query
  if (!identity(attempt, 'att_') || !Object.hasOwn(fields, view)
    || (cursor !== undefined && (!validCursor(cursor) || view === 'outline' || view === 'validation'))
    || (limit !== undefined && (view !== 'turns' || !positive(limit) || limit > 50))
    || (max_bytes !== undefined && (!count(max_bytes) || max_bytes < 1024 || max_bytes > 262144))) {
    return () => Promise.resolve({ kind: 'failed', code: 'API003', requestId: null, errorRequestId: null })
  }
  const params = new URLSearchParams({ view })
  if (cursor !== undefined) params.set('cursor', cursor)
  if (limit !== undefined) params.set('limit', String(limit))
  if (max_bytes !== undefined) params.set('max_bytes', String(max_bytes))
  return requestInspection(scope, 'runs/' + scope.run + '/attempts/' + attempt + '/trace?' + params.toString(), row => {
    if (!validTrace(row, scope, attempt, query)) return null
    if (row.view !== 'prompt') return row
    return { ...row, resolved_inputs: row.resolved_inputs === null ? null : jsonText(row.resolved_inputs, 0, true) }
  })
}

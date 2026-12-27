import { diffLines, type Change } from 'diff'
import type { Diagnosis, Outline, Prompt, Trace, Turn } from './api/attemptTrace'

type Raw = Extract<Trace, { view: 'raw_output' }>
type Turns = Extract<Trace, { view: 'turns' }>
export type Candidate = Raw & { loaded: number; startCursor?: string }
export type Evidence = {
  outline: Outline
  prompt?: Prompt & { loaded: number }
  diagnosis?: Diagnosis | null
  candidateIndex?: number | null
  raw_output?: Candidate[]
  turns?: Turns
  comparison?: { index: number; lines?: Change[] }
}

export function visible(text: string) {
  return text.replace(/[\p{Cc}\p{Bidi_Control}\p{Zl}\p{Zp}]/gu, character => character === '\n' || character === '\t'
    ? character : '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'))
}

function bytes(text: string) {
  return new TextEncoder().encode(text).length
}

function appendTurns(previous: Turn[], page: Turn[]) {
  const turns = previous.slice()
  for (const [index, item] of page.entries()) {
    const last = turns.at(-1)
    if (item.seq === turns.length) turns.push(item)
    else if (index === 0 && last && item.seq === last.seq && item.text && last.text
      && item.role === last.role && item.kind === last.kind && item.call_id === last.call_id
      && item.tool_name === last.tool_name && item.is_error === last.is_error && item.timestamp === last.timestamp
      && item.truncated === last.truncated && item.masked === last.masked) {
      turns[item.seq] = { ...item, text: last.text + item.text }
    } else return
  }
  return turns
}

function appendRaw(previous: Candidate[], page: Raw) {
  const last = previous.at(-1)
  const loaded = page.offset_bytes + bytes(page.content_chunk)
  if (page.candidate_index === previous.length && page.offset_bytes === 0 && (!last || last.loaded === last.total_bytes)) {
    return [...previous, { ...page, loaded, startCursor: last?.next_cursor ?? undefined }]
  }
  if (!last || page.candidate_index !== last.candidate_index || last.loaded !== page.offset_bytes
    || last.loaded >= last.total_bytes || last.total_bytes !== page.total_bytes
    || last.masked !== page.masked || last.truncated !== page.truncated) return
  return [...previous.slice(0, -1), { ...page, loaded, startCursor: last.startCursor,
    content_chunk: last.content_chunk + page.content_chunk }]
}

function matches(outline: Outline, value: Trace) {
  return value.node_path === outline.node_path && value.node_kind === outline.node_kind
    && value.attempt_number === outline.attempt_number && value.subgraph_attempt === outline.subgraph_attempt
}

export function update(previous: Evidence | undefined, value: Trace): Evidence | undefined {
  if (value.view === 'outline') return { outline: value, diagnosis: value.validation_diagnosis ?? undefined }
  if (!previous || !matches(previous.outline, value)) return
  const { outline, prompt } = previous
  if (value.view === 'turns') {
    if (value.availability !== outline.sections.turns.availability) return
    const turns = appendTurns(previous.turns?.turns ?? [], value.turns)
    if (!turns || (outline.turn_count !== null && (turns.length > outline.turn_count
      || (!value.next_cursor && turns.length !== outline.turn_count)))) return
    return { ...previous, turns: { ...value, turns } }
  }
  if (value.view === 'raw_output') {
    if (value.availability !== outline.sections.raw_output.availability) return
    const candidates = appendRaw(previous.raw_output ?? [], value)
    if (!candidates) return
    return { ...previous, raw_output: candidates }
  }
  if (value.schema_digest !== outline.schema_digest) return
  if (value.view === 'validation') return { ...previous, diagnosis: value.diagnosis, candidateIndex: value.candidate_index }
  if (value.instruction_digest !== outline.instruction_digest || (prompt && (prompt.total_bytes !== value.total_bytes
    || prompt.render_profile !== value.render_profile || prompt.loaded !== value.offset_bytes))) return
  return { ...previous, prompt: {
    ...value,
    loaded: value.offset_bytes + bytes(value.prompt_chunk),
    prompt_chunk: (prompt?.prompt_chunk ?? '') + value.prompt_chunk,
    resolved_inputs: prompt ? prompt.resolved_inputs : value.resolved_inputs,
    resolved_inputs_truncated: prompt ? prompt.resolved_inputs_truncated : value.resolved_inputs_truncated,
  } }
}

function tooLarge(text: string) {
  if (text.length > 65536 || bytes(text) > 65536) return true
  return text.split('\n', 2002).length > (text.endsWith('\n') ? 2001 : 2000)
}

export function comparisonLimit({ outline, prompt }: Evidence, candidate: Candidate) {
  if (outline.sections.prompt.availability !== 'present' || candidate.availability !== 'present'
    || candidate.masked || candidate.truncated || candidate.loaded !== candidate.total_bytes
    || (prompt && (prompt.next_cursor || prompt.truncated || prompt.loaded !== prompt.total_bytes))) {
    return 'Comparison requires complete, unmasked text on both sides.'
  }
  if (!prompt) return 'Open the prompt to compare it with this candidate.'
  if (tooLarge(prompt.prompt_chunk) || tooLarge(candidate.content_chunk)) {
    return 'Comparison is limited to 64 KiB and 2,000 lines per side.'
  }
}

export function matchesPrompt({ outline, prompt }: Evidence, fresh: Trace): fresh is Prompt {
  return prompt !== undefined && fresh.view === 'prompt' && matches(outline, fresh)
    && fresh.schema_digest === prompt.schema_digest && fresh.instruction_digest === prompt.instruction_digest
    && fresh.render_profile === prompt.render_profile && !fresh.truncated && fresh.next_cursor === null
    && fresh.offset_bytes === 0 && fresh.total_bytes === prompt.loaded && fresh.prompt_chunk === prompt.prompt_chunk
}

export function compare(evidence: Evidence, candidate: Candidate, prompt: Trace, output: Trace): Evidence | undefined {
  if (comparisonLimit(evidence, candidate) || !matchesPrompt(evidence, prompt)
    || output.view !== 'raw_output' || !matches(evidence.outline, output)
    || output.candidate_index !== candidate.candidate_index || output.masked || output.truncated || output.availability !== 'present'
    || output.offset_bytes !== 0 || output.total_bytes !== candidate.loaded || output.content_chunk !== candidate.content_chunk) return
  const lines = diffLines(prompt.prompt_chunk, output.content_chunk, {
    maxEditLength: 2000, timeout: 150, oneChangePerToken: true,
  })
  return { ...evidence, comparison: { index: candidate.candidate_index, lines } }
}

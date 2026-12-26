import { useId, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { readAttemptTrace, sections, type Diagnosis, type Outline, type Prompt, type Trace } from './api/attemptTrace'
import type { InspectionFailure, RunScope } from './api/artifacts'
import { csrfToken } from './api/currentSession'
import { JsonEvidence } from './Inbox'
import { restoreFocus } from './runNavigation'

type Evidence = { outline: Outline; prompt?: Prompt & { loaded: number }; diagnosis?: Diagnosis | null }
type Read = 'outline' | 'prompt' | 'validation'
const labels = { prompt: 'Prompt', validation: 'Validation', raw_output: 'Raw output', turns: 'Turns' } as const

function readable(section: Outline['sections']['prompt']) {
  return ['present', 'truncated', 'masked'].includes(section.availability)
}

function visible(text: string) {
  return text.replace(/[\p{Cc}\p{Bidi_Control}\p{Zl}\p{Zp}]/gu, character => character === '\n' || character === '\t'
    ? character : '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'))
}

function Validation({ issue }: { issue: Diagnosis }) {
  return <section className="trace-validation">
    <h3>Validation diagnosis</h3>
    <dl>
      <dt>Stage</dt><dd>{issue.stage.replaceAll('_', ' ')}</dd>
      <dt>Rule</dt><dd><code>{issue.rule}</code></dd>
      {issue.instance_path !== null && <><dt>JSON Pointer</dt><dd><code>{visible(issue.instance_path) || 'Document root'}</code></dd></>}
      {issue.expected !== null && <><dt>Expected</dt><dd>{visible(issue.expected)}</dd></>}
      {issue.actual !== null && <><dt>Actual</dt><dd>{visible(issue.actual)}</dd></>}
      {issue.line !== null && <><dt>Line</dt><dd>{issue.line}</dd></>}
      {issue.column !== null && <><dt>Column</dt><dd>{issue.column}</dd></>}
    </dl>
  </section>
}

function failureMessage(failure: InspectionFailure) {
  if (failure.status === 404) {
    if (failure.reason === 'trace_expired') return 'This trace has expired.'
    if (failure.reason === 'trace_unavailable') return 'No trace data is available for this request.'
    return 'Attempt trace not found.'
  }
  if (failure.status === 503) return 'The trace service is unavailable. Try again later.'
  if (failure.code === 'CLT003') return 'The trace response was invalid.'
  return 'Could not read the attempt trace. Try again.'
}

function update(previous: Evidence | undefined, value: Trace): Evidence | undefined {
  if (value.view === 'outline') return { outline: value, diagnosis: value.validation_diagnosis ?? undefined }
  if (!previous || value.view === 'raw_output' || value.view === 'turns') return
  const { outline, prompt } = previous
  if (value.node_path !== outline.node_path || value.node_kind !== outline.node_kind
    || value.attempt_number !== outline.attempt_number || value.subgraph_attempt !== outline.subgraph_attempt
    || value.schema_digest !== outline.schema_digest) return
  if (value.view === 'validation') return { ...previous, diagnosis: value.diagnosis }
  if (value.instruction_digest !== outline.instruction_digest || (prompt && (prompt.total_bytes !== value.total_bytes
    || prompt.render_profile !== value.render_profile || prompt.loaded !== value.offset_bytes))) return
  return { ...previous, prompt: {
    ...value,
    loaded: value.offset_bytes + new TextEncoder().encode(value.prompt_chunk).length,
    prompt_chunk: (prompt?.prompt_chunk ?? '') + visible(value.prompt_chunk),
    resolved_inputs: prompt ? prompt.resolved_inputs : value.resolved_inputs,
    resolved_inputs_truncated: prompt ? prompt.resolved_inputs_truncated : value.resolved_inputs_truncated,
  } }
}

type Props = { scope: RunScope; attempt: string; denied: () => void }

export default function AttemptTrace({ scope, attempt, denied }: Props) {
  const id = useId()
  const [busy, setBusy] = useState<Read>()
  const [evidence, show] = useState<Evidence>()
  const [failure, fail] = useState<InspectionFailure>()
  const pending = useRef<AbortController | null>(null)
  const toggle = useRef<HTMLButtonElement>(null)
  const promptRegion = useRef<HTMLPreElement>(null)
  const prompt = evidence?.prompt
  const outline = evidence?.outline
  const open = !!busy || !!evidence || !!failure

  useLayoutEffect(() => () => { pending.current?.abort() }, [])

  function close() {
    pending.current?.abort()
    pending.current = null
    setBusy(undefined)
    show(undefined)
    fail(undefined)
  }

  async function load(view: Read) {
    if (pending.current) return
    if (scope.marker !== csrfToken()) { scope.expire(); return }
    const active = document.activeElement
    const request = new AbortController()
    pending.current = request
    setBusy(view)
    fail(undefined)
    const onAccessLost = (status: 401 | 403) => {
      const focused = active === document.activeElement
      flushSync(() => {
        if (status === 401 || scope.marker !== csrfToken()) scope.expire()
        else denied()
      })
      if (focused) restoreFocus(document.getElementById('trace-denied'))
    }
    const result = await readAttemptTrace({ ...scope, onAccessLost }, attempt,
      { view, cursor: view === 'prompt' ? prompt?.next_cursor ?? undefined : undefined })(request.signal)
    if (request.signal.aborted) return
    pending.current = null
    if (scope.marker !== csrfToken()) { scope.expire(); return }
    const next = result.kind === 'ready' ? update(evidence, result.value) : undefined
    const focused = active === document.activeElement
    flushSync(() => {
      setBusy(undefined)
      show(next)
      if (!next) fail(result.kind === 'failed' ? result : { kind: 'failed', code: 'CLT003', requestId: null, errorRequestId: null })
    })
    if (!focused) return
    if (view === 'prompt' && next?.prompt) {
      if (!prompt || !next.prompt.next_cursor) restoreFocus(promptRegion.current)
    } else {
      toggle.current?.focus({ preventScroll: true })
      toggle.current?.scrollIntoView({ block: 'start' })
    }
  }

  return <div className="attempt-trace">
    <button type="button" ref={toggle} aria-expanded={open} aria-controls={id}
      onClick={() => { if (open) close(); else void load('outline') }}>
      {open ? 'Hide attempt trace' : 'Show attempt trace'}
    </button>
    <div id={id} hidden={!open}>
      {failure && <>
        <p role="alert"><code>{failure.code}</code> {failureMessage(failure)}</p>
        {failure.status !== 404 && <button type="button" onClick={() => { void load('outline') }}>Retry trace</button>}
      </>}
      {outline && <>
        <div className="trace-step">
          <strong>{outline.node_path}</strong>
          <span>Step attempt {outline.attempt_number}{outline.attempt_number > 1 && ' (retry)'}
            {outline.node_path.includes('@') && <> · Round {outline.subgraph_attempt}</>} · {outline.status}</span>
        </div>
        {evidence.diagnosis && <Validation issue={evidence.diagnosis} />}
        {evidence.diagnosis === undefined && readable(outline.sections.validation) &&
          <button type="button" aria-disabled={!!busy} onClick={() => { void load('validation') }}>Show validation diagnosis</button>}
        {evidence.diagnosis === null && <p>No validation diagnosis was recorded.</p>}
        <h3>Kora request</h3>
        <dl>
          <dt>State</dt><dd>{outline.request_state}</dd>
          <dt>Harness</dt><dd>{outline.harness === null ? 'Unavailable' : visible(outline.harness)}</dd>
          <dt>Model</dt><dd>{outline.model === null ? 'Unavailable' : visible(outline.model)}</dd>
        </dl>
        {outline.request_state === 'prepared' && <p>Kora prepared the request. Dispatch is unconfirmed.</p>}
        {outline.harness_wrapper_note && <p>{visible(outline.harness_wrapper_note)}</p>}
        <details>
          <summary>Request digests</summary>
          <dl>
            <dt>Instruction</dt><dd><code>{outline.instruction_digest ?? 'Unavailable'}</code></dd>
            <dt>Schema</dt><dd><code>{outline.schema_digest ?? 'Unavailable'}</code></dd>
          </dl>
        </details>
        <dl className="trace-sections">{sections.map(key =>
          <div key={key}><dt>{labels[key]}</dt><dd>{outline.sections[key].availability}</dd></div>)}</dl>
        {readable(outline.sections.prompt) && <button type="button" aria-expanded={!!prompt} aria-disabled={!!busy}
          onClick={() => {
            if (busy) return
            if (prompt) show({ ...evidence, prompt: undefined })
            else void load('prompt')
          }}>{prompt ? 'Hide prompt & inputs' : 'Show prompt & inputs'}</button>}
      </>}
      {prompt && <>
        <h3>Rendered Kora prompt</h3>
        <pre ref={promptRegion} role="region" aria-label="Rendered Kora prompt" tabIndex={0}>{prompt.prompt_chunk}</pre>
        <p aria-live="polite">Offset {prompt.offset_bytes} · {prompt.loaded} of {prompt.total_bytes} bytes
          {prompt.truncated && ' · Truncated'}</p>
        {prompt.next_cursor && <button type="button" aria-disabled={!!busy} onClick={() => { void load('prompt') }}>Load more</button>}
        <h3>Resolved inputs</h3>
        {prompt.resolved_inputs_truncated ? <p>Resolved inputs were truncated and omitted.</p>
          : prompt.resolved_inputs === null ? <p>Resolved inputs unavailable.</p>
            : <JsonEvidence title="Resolved inputs" json={prompt.resolved_inputs} />}
      </>}
      {busy && <p role="status">Loading {busy === 'outline' ? 'attempt trace' : busy}…</p>}
    </div>
  </div>
}

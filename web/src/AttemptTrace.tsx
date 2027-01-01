import { useId, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { readAttemptTrace, sections, type Diagnosis, type Outline, type Query, type Trace } from './api/attemptTrace'
import type { Inspection, InspectionFailure, RunScope } from './api/artifacts'
import { csrfToken, readAuthMode } from './api/currentSession'
import { JsonEvidence } from './Inbox'
import { restoreFocus } from './runNavigation'
import { CaptureFlags, Comparison, TurnList, Waterfall } from './TraceDetails'
import { compare, comparisonLimit, matchesPrompt, update, visible, type Candidate, type Evidence } from './traceEvidence'

type Read = Trace['view'] | 'comparison'
const labels = { prompt: 'Prompt', validation: 'Validation', raw_output: 'Raw output', turns: 'Turns' } as const

function readable(section: Outline['sections']['prompt']) {
  return ['present', 'truncated', 'masked'].includes(section.availability)
}

function activeOutline(outline: Outline) {
  return outline.status === 'queued' || outline.status === 'running'
}

function plainCommandOutline(outline: Outline) {
  return outline.node_kind === 'command'
    && outline.request_state === 'unavailable'
    && outline.harness === null
    && outline.model === null
    && outline.instruction_digest === null
    && outline.schema_digest === null
    && outline.harness_wrapper_note === null
    && outline.validation_diagnosis === null
    && outline.turn_count === null
    && outline.tool_call_count === null
    && outline.next_recommended_view === null
    && sections.every(key => {
      const section = outline.sections[key]
      return section.availability === 'unavailable'
        && section.source_bytes === null
        && section.retained_bytes === null
        && section.digest === null
    })
}

function Validation({ issue, candidate, id }: { issue: Diagnosis; candidate?: number | null; id?: string }) {
  return <section className="trace-validation" id={id}>
    <h3>Validation diagnosis</h3>
    <dl>
      {candidate != null && <><dt>Candidate</dt><dd>{candidate}</dd></>}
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

const invalid: InspectionFailure = { kind: 'failed', code: 'CLT003', requestId: null, errorRequestId: null }

async function read(scope: RunScope, attempt: string, signal: AbortSignal, view: Read,
  evidence?: Evidence, candidate?: Candidate): Promise<Inspection<Evidence>> {
  const active = () => !signal.aborted && scope.marker === csrfToken()
  const fetchPage = (query: Query) => readAttemptTrace(scope, attempt, query)(signal)
  if (view === 'comparison') {
    if (!evidence || !candidate || comparisonLimit(evidence, candidate)) return invalid
    const prompt = await fetchPage({ view: 'prompt' })
    if (prompt.kind === 'failed') return prompt
    if (!active() || !matchesPrompt(evidence, prompt.value)) return invalid
    const output = await fetchPage({ view: 'raw_output', cursor: candidate.startCursor })
    if (output.kind === 'failed') return output
    if (!active()) return invalid
    const value = compare(evidence, candidate, prompt.value, output.value)
    return value ? { kind: 'ready', value } : invalid
  }
  if (view === 'raw_output' && evidence && evidence.candidateIndex === undefined && readable(evidence.outline.sections.validation)) {
    const validation = await fetchPage({ view: 'validation' })
    if (validation.kind === 'failed') return validation
    evidence = update(evidence, validation.value)
    if (!evidence || !active()) return invalid
  }
  const previous = view === 'raw_output' ? evidence?.raw_output?.at(-1)
    : view === 'prompt' || view === 'turns' ? evidence?.[view] : undefined
  const page = await fetchPage({ view, cursor: previous?.next_cursor ?? undefined, limit: view === 'turns' ? 20 : undefined })
  if (page.kind === 'failed') return page
  const value = update(evidence, page.value)
  return value ? { kind: 'ready', value } : invalid
}

type Props = { scope: RunScope; attempt: string; denied: () => void }

export default function AttemptTrace({ scope, attempt, denied }: Props) {
  const id = useId()
  const [authMode] = useState(readAuthMode)
  const [busy, setBusy] = useState<Read>()
  const [evidence, show] = useState<Evidence>()
  const [failure, fail] = useState<InspectionFailure>()
  const pending = useRef<AbortController | null>(null)
  const toggle = useRef<HTMLButtonElement>(null)
  const stepHeader = useRef<HTMLDivElement>(null)
  const refreshButton = useRef<HTMLButtonElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const promptRegion = useRef<HTMLPreElement>(null)
  const prompt = evidence?.prompt
  const outline = evidence?.outline
  const candidates = evidence?.raw_output
  const turns = evidence?.turns
  const open = !!busy || !!evidence || !!failure

  useLayoutEffect(() => () => { pending.current?.abort() }, [])

  function close() {
    pending.current?.abort()
    pending.current = null
    setBusy(undefined)
    show(undefined)
    fail(undefined)
  }

  async function load(view: Read, candidate?: Candidate) {
    if (pending.current) return
    if (scope.marker !== csrfToken()) { scope.expire(); return }
    const active = document.activeElement
    const refreshed = view === 'outline' && active === refreshButton.current
    const request = new AbortController()
    pending.current = request
    const current = evidence && { ...evidence, comparison: undefined }
    show(current)
    setBusy(view)
    fail(undefined)
    const traceElement = (element: Element | null) =>
      element !== null && (element === toggle.current || !!content.current?.contains(element))
    const onAccessLost = (status: 401 | 403) => {
      const currentFocus = document.activeElement
      const restore = active === currentFocus || traceElement(currentFocus)
      flushSync(() => {
        if (status === 401 || scope.marker !== csrfToken()) scope.expire()
        else denied()
      })
      if (restore && !currentFocus?.isConnected) restoreFocus(document.getElementById('trace-denied'))
    }
    const onNotFound = () => {
      const currentFocus = document.activeElement
      const focused = active === currentFocus
      const wasInContent = currentFocus !== null && !!content.current?.contains(currentFocus)
      flushSync(() => { show(undefined) })
      if (focused || (wasInContent && !currentFocus.isConnected)) restoreFocus(toggle.current)
    }
    const result = await read({ ...scope, onAccessLost, onNotFound }, attempt, request.signal, view, current, candidate)
    if (request.signal.aborted) return
    pending.current = null
    if (scope.marker !== csrfToken()) { scope.expire(); return }
    const next = result.kind === 'ready' ? result.value : undefined
    const currentFocus = document.activeElement
    const focused = active === currentFocus
    const wasInContent = currentFocus !== null && !!content.current?.contains(currentFocus)
    flushSync(() => {
      setBusy(undefined)
      show(next)
      if (result.kind === 'failed') fail(result)
    })
    const dropped = wasInContent && !currentFocus.isConnected
    if (!focused && !dropped) return
    if (dropped && !focused) {
      restoreFocus(next ? stepHeader.current : toggle.current)
    } else if (refreshed) {
      restoreFocus(next ? (activeOutline(next.outline) ? refreshButton.current : stepHeader.current) : toggle.current)
    } else if (view === 'prompt' && next?.prompt) {
      if (!prompt || !next.prompt.next_cursor) restoreFocus(promptRegion.current)
    } else if (next && (view === 'raw_output' || view === 'turns' || view === 'comparison')) {
      const position = turns?.turns.length ?? 0
      const rows = view === 'turns' ? content.current?.querySelectorAll<HTMLElement>('.trace-turns li') : undefined
      const row = rows?.[position] ?? rows?.[position - 1]
      const target = view === 'turns' ? row?.querySelector('pre') ?? row
        : view === 'raw_output' ? content.current?.querySelector<HTMLElement>('.trace-candidate:last-of-type pre')
          : content.current?.querySelector<HTMLElement>('.trace-diff')
      restoreFocus(target ?? null)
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
    <div ref={content} id={id} hidden={!open}>
      {failure && <>
        <p role="alert"><code>{failure.code}</code> {failureMessage(failure)}</p>
        {failure.status !== 404 && <button type="button" onClick={() => { void load('outline') }}>Retry trace</button>}
      </>}
      {outline && <>
        <div className="trace-step" ref={stepHeader} tabIndex={-1}>
          <strong>{outline.node_path}</strong>
          <span>Step attempt {outline.attempt_number}{outline.attempt_number > 1 && ' (retry)'}
            {outline.node_path.includes('@') && <> · Round {outline.subgraph_attempt}</>} · {outline.status}</span>
        </div>
        {activeOutline(outline) && <>
          <p className="trace-snapshot">
            This view does not update automatically. Refresh to check for new details.
          </p>
          <button type="button" ref={refreshButton} aria-disabled={!!busy}
            onClick={() => { if (!busy) void load('outline') }}>Refresh trace</button>
        </>}
        {evidence.diagnosis && !candidates &&
          <Validation issue={evidence.diagnosis} candidate={evidence.candidateIndex} />}
        {evidence.diagnosis === undefined && readable(outline.sections.validation) &&
          <button type="button" aria-disabled={!!busy} onClick={() => { void load('validation') }}>Show validation diagnosis</button>}
        {evidence.diagnosis === null && <p>No validation diagnosis was recorded.</p>}
        <Waterfall spans={outline.spans} />
        {plainCommandOutline(outline) ? <>
          <h3>Command step</h3>
          <p>{outline.spans.length
            ? 'This trace shows status and timing.'
            : 'No timing spans were recorded.'} Look for saved command output in the artifacts
            for this attempt or run.</p>
        </> : <>
          <h3>Kora request</h3>
          <dl>
            <dt>State</dt><dd>{outline.request_state}</dd>
            <dt>Harness</dt><dd>{outline.harness === null ? 'Unavailable' : visible(outline.harness)}</dd>
            <dt>Model</dt><dd>{outline.model === null ? 'Unavailable' : visible(outline.model)}</dd>
          </dl>
          {outline.request_state === 'prepared' && <p>Kora prepared the request. Dispatch is unconfirmed.</p>}
          {authMode === 'local' && outline.harness === 'claude' && (outline.error_class === 'config_error'
            || (outline.error_class === 'harness_error' && outline.request_state === 'unknown')) &&
            <p>Check Claude Code sign-in with <code>claude auth status</code> using the same executable, user and
              home directory as the service. Keep the output private.</p>}
          {outline.harness_wrapper_note && <p>{visible(outline.harness_wrapper_note)}</p>}
          <details>
            <summary>Request digests</summary>
            <dl>
              <dt>Instruction</dt><dd><code>{outline.instruction_digest ?? 'Unavailable'}</code></dd>
              <dt>Schema</dt><dd><code>{outline.schema_digest ?? 'Unavailable'}</code></dd>
            </dl>
          </details>
          <dl className="trace-sections">{sections.map(key => {
            const { availability } = outline.sections[key]
            const reasonUnknown = (key === 'validation' || key === 'raw_output')
              && (availability === 'unavailable' || availability === 'missing')
            return <div key={key}>
              <dt>{labels[key]}</dt>
              <dd>{availability}{reasonUnknown && ' (reason\u00a0unknown)'}</dd>
            </div>
          })}</dl>
          <div className="trace-actions">
            {(['prompt', 'raw_output', 'turns'] as const).map(view => readable(outline.sections[view]) &&
              <button key={view} type="button" aria-expanded={!!evidence[view]} aria-disabled={!!busy}
                onClick={() => {
                  if (busy) return
                  if (evidence[view]) show({ ...evidence, [view]: undefined, comparison: undefined })
                  else void load(view)
                }}>{evidence[view] ? 'Hide' : 'Show'} {view === 'prompt' ? 'prompt & inputs' : labels[view].toLowerCase()}</button>)}
          </div>
          {(outline.turn_count !== null || outline.tool_call_count !== null) && <p className="trace-row">
            {outline.turn_count !== null && <span>Turns {outline.turn_count}</span>}
            {outline.tool_call_count !== null && <span>Tool calls {outline.tool_call_count}</span>}
          </p>}
        </>}
      </>}
      {prompt && <>
        <h3>Rendered Kora prompt</h3>
        <pre ref={promptRegion} role="region" aria-label="Rendered Kora prompt" tabIndex={0}>{visible(prompt.prompt_chunk)}</pre>
        <p aria-live="polite">Offset {prompt.offset_bytes} · {prompt.loaded} of {prompt.total_bytes} bytes
          {prompt.truncated && ' · Truncated'}</p>
        {prompt.next_cursor && <button type="button" aria-disabled={!!busy} aria-description="Continue the prompt"
          onClick={() => { void load('prompt') }}>Load more</button>}
        <h3>Resolved inputs</h3>
        {prompt.resolved_inputs_truncated ? <p>Resolved inputs were truncated and omitted.</p>
          : prompt.resolved_inputs === null ? <p>Resolved inputs unavailable.</p>
            : <JsonEvidence title="Resolved inputs" json={prompt.resolved_inputs} />}
      </>}
      {evidence && candidates && <div className="trace-raw">
        <h3>Raw output · {evidence.outline.sections.raw_output.availability}</h3>
        {evidence.diagnosis && (evidence.candidateIndex == null || !candidates[evidence.candidateIndex]) && <>
          <Validation issue={evidence.diagnosis} candidate={evidence.candidateIndex} />
          <p>{evidence.candidateIndex == null ? 'No candidate was identified for this diagnosis.'
            : 'The identified candidate has not been loaded.'}</p>
        </>}
        {candidates.map(candidate => {
          const index = candidate.candidate_index
          const limit = comparisonLimit(evidence, candidate)
          const result = evidence.comparison?.index === index ? evidence.comparison : undefined
          const issue = index === evidence.candidateIndex && evidence.diagnosis
          return <section className="trace-candidate" key={index} aria-label={'Candidate ' + String(index)}>
            <div className="trace-row">
              <strong>Candidate {index}</strong>
              <CaptureFlags {...candidate} />
            </div>
            {issue && <Validation id={id + '-diagnosis'} issue={issue} candidate={index} />}
            <pre role="region" tabIndex={0} aria-label={'Candidate ' + String(index) + ' raw output'}
              aria-describedby={issue ? id + '-diagnosis' : undefined}>{visible(candidate.content_chunk)}</pre>
            <p aria-live="polite">Offset {candidate.offset_bytes} · {candidate.loaded} of {candidate.total_bytes} bytes</p>
            {limit ? <p>{limit}</p> : <button type="button" aria-disabled={!!busy} aria-expanded={!!result}
              onClick={() => {
                if (busy) return
                if (result) show({ ...evidence, comparison: undefined })
                else void load('comparison', candidate)
              }}>{result ? 'Close comparison' : 'Compare with prompt'}</button>}
            {result && <Comparison result={result} />}
          </section>
        })}
        {candidates.at(-1)?.next_cursor && <button type="button" aria-disabled={!!busy} aria-description="Continue raw output"
          onClick={() => { void load('raw_output') }}>Load more</button>}
      </div>}
      {turns && <div className="trace-turns">
        <TurnList page={turns} />
        {turns.next_cursor && <button type="button" aria-disabled={!!busy} aria-description="Continue recorded turns"
          onClick={() => { void load('turns') }}>Load more</button>}
      </div>}
      {busy && <p role="status">{busy === 'outline' && outline ? 'Refreshing attempt trace' : 'Loading '
        + (busy === 'outline' ? 'attempt trace' : busy.replaceAll('_', ' '))}…</p>}
    </div>
  </div>
}

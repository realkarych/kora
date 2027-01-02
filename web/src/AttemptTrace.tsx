import { useId, useState } from 'react'
import { sections, type Diagnosis, type Outline } from './api/attemptTrace'
import type { InspectionFailure, RunScope } from './api/artifacts'
import { readAuthMode } from './api/currentSession'
import { JsonEvidence } from './Inbox'
import { CaptureFlags, Comparison, TurnList, Waterfall } from './TraceDetails'
import { comparisonLimit, visible, type Evidence } from './traceEvidence'
import { activeOutline, readable, useAttemptTrace } from './useAttemptTrace'

type TraceControls = {
  evidence: Evidence
  busy: boolean
  toggleSection: ReturnType<typeof useAttemptTrace>['toggleSection']
}
const labels = { prompt: 'Prompt', validation: 'Validation', raw_output: 'Raw output', turns: 'Turns' } as const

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

function RequestDetails({ evidence, busy, toggleSection, local }: TraceControls & { local: boolean }) {
  const { outline } = evidence
  if (plainCommandOutline(outline)) return <>
    <h3>Command step</h3>
    <p>{outline.spans.length
      ? 'This trace shows status and timing.'
      : 'No timing spans were recorded.'} Look for saved command output in the artifacts
      for this attempt or run.</p>
  </>
  return <>
    <h3>Kora request</h3>
    <dl>
      <dt>State</dt><dd>{outline.request_state}</dd>
      <dt>Harness</dt><dd>{outline.harness === null ? 'Unavailable' : visible(outline.harness)}</dd>
      <dt>Model</dt><dd>{outline.model === null ? 'Unavailable' : visible(outline.model)}</dd>
    </dl>
    {outline.request_state === 'prepared' && <p>Kora prepared the request. Dispatch is unconfirmed.</p>}
    {local && outline.harness === 'claude' && (outline.error_class === 'config_error'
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
        <button key={view} type="button" aria-expanded={!!evidence[view]} aria-disabled={busy}
          onClick={() => { toggleSection(view) }}>
          {evidence[view] ? 'Hide' : 'Show'} {view === 'prompt' ? 'prompt & inputs' : labels[view].toLowerCase()}
        </button>)}
    </div>
    {(outline.turn_count !== null || outline.tool_call_count !== null) && <p className="trace-row">
      {outline.turn_count !== null && <span>Turns {outline.turn_count}</span>}
      {outline.tool_call_count !== null && <span>Tool calls {outline.tool_call_count}</span>}
    </p>}
  </>
}

function RawOutput({ evidence, busy, toggleSection, id, more }: TraceControls & { id: string; more: () => void }) {
  const candidates = evidence.raw_output
  if (!candidates) return null
  return <div className="trace-raw">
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
        {limit ? <p>{limit}</p> : <button type="button" aria-disabled={busy} aria-expanded={!!result}
          onClick={() => { toggleSection(candidate) }}>{result ? 'Close comparison' : 'Compare with prompt'}</button>}
        {result && <Comparison result={result} />}
      </section>
    })}
    {candidates.at(-1)?.next_cursor && <button type="button" aria-disabled={busy} aria-description="Continue raw output"
      onClick={more}>Load more</button>}
  </div>
}

type Props = { scope: RunScope; attempt: string; denied: () => void }

export default function AttemptTrace({ scope, attempt, denied }: Props) {
  const id = useId()
  const [authMode] = useState(readAuthMode)
  const { focus, open, busy, evidence, failure, load, close, toggleSection } = useAttemptTrace(scope, attempt, denied)
  const { toggle, stepHeader, refreshButton, content, promptRegion } = focus
  const outline = evidence?.outline
  const prompt = evidence?.prompt
  const turns = evidence?.turns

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
        {evidence.diagnosis && !evidence.raw_output &&
          <Validation issue={evidence.diagnosis} candidate={evidence.candidateIndex} />}
        {evidence.diagnosis === undefined && readable(outline.sections.validation) &&
          <button type="button" aria-disabled={!!busy} onClick={() => { void load('validation') }}>Show validation diagnosis</button>}
        {evidence.diagnosis === null && <p>No validation diagnosis was recorded.</p>}
        <Waterfall spans={outline.spans} />
        <RequestDetails evidence={evidence} busy={!!busy} toggleSection={toggleSection} local={authMode === 'local'} />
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
      {evidence && <RawOutput evidence={evidence} busy={!!busy} toggleSection={toggleSection} id={id}
        more={() => { void load('raw_output') }} />}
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

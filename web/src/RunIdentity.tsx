import { useState, type ReactNode, type Ref } from 'react'
import type { ListRunEventsResponse } from './api/generated/run-events'
import Icon from './Icon'
import RunState from './RunState'
import { EventKind, HistoryTime } from './EventInspector'
import { shortId } from './identifiers'
import { reviewRequested, runEvent, type terminal } from './runStates'
import { elapsed } from './stepEvidence'

export function CopyId({ label, value, command = false }: { label: string; value: string; command?: boolean }) {
  const [message, show] = useState('')
  const fallback = command ? 'Select the command to copy it manually.' : 'Select the ID to copy it manually.'
  return <span className="copy-id">
    <button type="button" aria-label={label} title={label} onClick={() => {
      const browser: { clipboard?: Partial<Clipboard> | null } = navigator
      if (!browser.clipboard?.writeText) { show(fallback); return }
      void browser.clipboard.writeText(value).then(() => { show('Copied') }, () => { show(fallback) })
    }}><Icon name={message === 'Copied' ? 'check' : 'copy'} size={14} />{command && label}</button>
    {!command && message === fallback && <code>{value}</code>}
    <span aria-live="polite">{message}</span>
  </span>
}

export default function RunIdentity({ run, page, historical, observedEnd, finalAttempt, heading, back, inspect }: {
  run: string
  page?: ListRunEventsResponse
  historical: boolean
  observedEnd: ReturnType<typeof terminal>
  finalAttempt?: string
  heading: Ref<HTMLHeadingElement>
  back: ReactNode
  inspect?: () => void
}) {
  const events = page?.items ?? []
  const status = runEvent(events)
  const started = events.find(event => event.kind === 'run.started' && !event.node_instance_id && !event.attempt_id)
  const duration = started && status && ['run.succeeded', 'run.failed', 'run.cancelled'].includes(status.kind)
    ? elapsed(started, status) : undefined
  const reviews = observedEnd || historical ? 0 : events.filter(event => reviewRequested(events, event)).length
  const previous = !historical && !status && observedEnd
  const state = previous || status?.kind || (finalAttempt && 'run.succeeded')
  return <div className="run-identity">
    <div className="run-version">
      {back}
      <h1 tabIndex={-1} ref={heading}>{page ? <>
        <span className="visually-hidden">Run history · </span>{page.graph}{!inspect && <> v{page.graph_version_number}</>}
      </> : 'Run history'}
        {page && inspect && <button type="button" aria-label={'Inspect version v' + String(page.graph_version_number)}
          title="Inspect version" aria-haspopup="dialog" onClick={inspect}>v{page.graph_version_number}</button>}
      </h1>
      {page && <>
        {historical && <b>Earlier page</b>}
        {state ? <RunState state={state.slice(4)}>{status && <EventKind event={status} />}</RunState>
          : !reviews && <strong>No run state on this page</strong>}
        {previous && <span>Observed earlier</span>}
        {reviews > 1 ? <strong className="run-state" data-shape="person">
          <Icon name="wait" />{reviews} steps waiting for review on this page
        </strong> : reviews === 1 && <RunState review state="waiting" />}
      </>}
    </div>
    <div className="run-meta">
      <span><code className="run-id" title={run}>{shortId(run)}</code><CopyId label="Copy run ID" value={run} /></span>
      {started && <span><Icon name="calendar" size={14} />Start time <HistoryTime timestamp={started.at} /></span>}
      {duration && <span><Icon name="clock" size={14} />{duration}</span>}
      <details className="run-ids">
        <summary aria-label="Run identifiers">IDs</summary>
        <dl>
          <dt>Run</dt><dd><code>{run}</code></dd>
          {page && <><dt>Graph version</dt><dd><code>{page.graph_version_id}</code>
            <CopyId label="Copy version ID" value={page.graph_version_id} /></dd></>}
          {finalAttempt && <><dt>Final attempt</dt><dd><code>{finalAttempt}</code>
            <CopyId label="Copy final attempt ID" value={finalAttempt} /></dd></>}
        </dl>
      </details>
    </div>
  </div>
}

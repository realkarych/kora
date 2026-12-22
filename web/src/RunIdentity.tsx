import { useState } from 'react'
import type { ListRunEventsResponse } from './api/generated/run-events'
import Icon from './Icon'
import RunState from './RunState'
import { EventKind, HistoryTime } from './EventInspector'
import { reviewRequested } from './runStates'
import { elapsed } from './stepEvidence'

export function CopyId({ label, value }: { label: string; value: string }) {
  const [message, show] = useState('')
  const fallback = 'Select the ID to copy it manually.'
  return <span className="copy-id">
    <button type="button" aria-label={label} title={label} onClick={() => {
      const browser: { clipboard?: Partial<Clipboard> | null } = navigator
      if (!browser.clipboard?.writeText) { show(fallback); return }
      void browser.clipboard.writeText(value).then(() => { show('Copied') }, () => { show(fallback) })
    }}><Icon name={message === 'Copied' ? 'check' : 'copy'} size={14} /></button>
    <span aria-live="polite">{message}</span>
  </span>
}

export default function RunIdentity({ run, page, historical, finished }: {
  run: string; page?: ListRunEventsResponse; historical: boolean; finished: boolean
}) {
  const events = page?.items ?? []
  const status = events.find(event => !event.node_instance_id && !event.attempt_id && event.kind.startsWith('run.'))
  const started = events.find(event => event.kind === 'run.started' && !event.node_instance_id && !event.attempt_id)
  const duration = started && status && ['run.succeeded', 'run.failed', 'run.cancelled'].includes(status.kind)
    ? elapsed(started, status) : undefined
  const reviews = finished || historical ? 0 : events.filter(event => reviewRequested(events, event)).length
  return <div className="run-identity">
    {page && <div className="run-version">
      <strong>{page.graph} v{page.graph_version_number}</strong>
      <code>{page.graph_version_id}</code>
      {historical ? <b>Earlier page</b>
        : reviews > 1 ? <strong className="run-state" data-shape="person">
          <Icon name="wait" />{reviews} steps waiting for review on this page
        </strong> : reviews === 1 ? <RunState review state="waiting" />
        : status && <RunState state={status.kind.slice(4)}><EventKind event={status} /></RunState>}
    </div>}
    <div className="run-meta">
      <span><code className="run-id">{run}</code><CopyId label="Copy run ID" value={run} /></span>
      {started && <span><Icon name="calendar" size={14} />Started <HistoryTime timestamp={started.at} /></span>}
      {duration && <span><Icon name="clock" size={14} />{duration}</span>}
    </div>
  </div>
}

import { useState } from 'react'
import { actionKey, readActions, type Action } from './api/actionStatus'
import type { RunScope } from './api/artifacts'
import { HistoryTime } from './EventInspector'
import Icon from './Icon'
import { isConfirmedPublication, mentionOutcome, publicationBadge } from './publicationReceipts'
import { RunPanel } from './RunArtifacts'

const labels = {
  pending_dispatch: 'Pending dispatch',
  created: 'Created',
  observed: 'Observed',
  refused: 'Refused',
  unknown: 'Unknown outcome',
  reconciled: 'Reconciled',
}

function Draft({ item }: { item: Action }) {
  if (item.action_kind === 'dry_run') return <li>
    <h3><code>{item.step}</code> · {item.destination}</h3>
    <strong className="draft-state" data-outcome={item.status}>Dry run · {labels[item.status]}</strong>
    <p>No external request was sent.</p>
    <dl>
      <dt>Intent digest</dt><dd><code>{item.intent_digest}</code></dd>
      <dt>Node</dt><dd><code>{item.node_instance_id}</code></dd>
    </dl>
  </li>
  if (item.action_kind !== 'draft_change_request') {
    const publication = item.personal_direct && item.publication_status
      ? publicationBadge(item.publication_status, item.action_kind) : null
    const confirmedPublication = item.status !== 'refused' && item.status !== 'unknown'
      && isConfirmedPublication(item.publication_status)
    const uncertainPublication = item.status === 'unknown'
      || (item.status !== 'refused' && item.publication_status === 'uncertain')
    const mention = item.personal_direct
      ? mentionOutcome(item.notification_status, item.notification_detail, confirmedPublication) : null
    const extraDetail = item.personal_direct && confirmedPublication && !mention && item.notification_detail?.trim()
      ? item.notification_detail.trim() : null
    return <li>
      <h3><code>{item.step}</code> · {item.destination}</h3>
      <strong className="draft-state" data-outcome={item.status}>{labels[item.status]}</strong>
      {uncertainPublication && <p>
        Check the destination before starting another run. Refreshing this panel only reads Kora’s saved records.
      </p>}
      {item.url && <a href={item.url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
        Open {item.action_kind === 'github_issue' ? 'GitHub issue'
          : item.personal_direct && item.action_kind === 'github' ? 'draft PR' : item.action_kind} #{item.number}</a>}
      <dl>
        <dt>Recorded</dt><dd><HistoryTime timestamp={item.observed_at} /></dd>
        <dt>Approval</dt><dd>{item.personal_direct ? 'Personal direct' : item.approval_id ?? 'Informational message'}</dd>
        {publication && <><dt>Publication</dt><dd>
          <span className="run-state" data-shape={publication.shape}>
            <Icon name={publication.icon} />{publication.label}
          </span>
        </dd></>}
        {mention && <><dt>Mentions</dt><dd>
          <span className="run-state" data-shape={mention.shape}>
            <Icon name={mention.icon} />{mention.label}
          </span>
          {mention.details.map((text, index) => <span key={index} className="draft-detail"><bdi>{text}</bdi></span>)}
        </dd></>}
        {extraDetail && <><dt>Mentions</dt><dd><span className="draft-detail"><bdi>{extraDetail}</bdi></span></dd></>}
        {item.reason && <><dt>Reason</dt><dd><code>{item.reason}</code></dd></>}
        <dt>Artifact</dt><dd><code>{item.artifact_digest}</code></dd>
        {item.bound_commit_sha && <><dt>{item.personal_direct ? 'Bound commit' : 'Approved commit'}</dt>
          <dd><code>{item.bound_commit_sha}</code></dd></>}
        {item.observed_head_sha && item.observed_head_sha !== item.bound_commit_sha
          && <><dt>Observed head</dt><dd><code>{item.observed_head_sha}</code></dd></>}
        {item.number && !item.url && <><dt>External number</dt><dd>{item.number}</dd></>}
      </dl>
    </li>
  }
  return <li>
    <h3><code>{item.step}</code></h3>
    <strong className="draft-state" data-outcome={item.status}>
      <span aria-hidden="true">{item.confirmed_draft ? '✓' : item.status === 'refused' ? '×'
        : item.status === 'unknown' ? '◇' : '–'}</span> {labels[item.status]}
    </strong>
    <p>{item.confirmed_draft ? 'Draft confirmed at observation.' : 'No confirmed draft.'}</p>
    {item.url ? <a href={item.url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
      Open draft PR #{item.number} on GitHub</a> : <p>No verified PR link available.</p>}
    <dl>
      <dt>Recorded</dt><dd><HistoryTime timestamp={item.observed_at} /></dd>
      {item.reason && <><dt>Reason</dt><dd><code>{item.reason}</code></dd></>}
      {item.error_class && <><dt>Error</dt><dd><code>{item.error_class}</code></dd></>}
      {item.external_id && <><dt>Repository ID</dt><dd><code>{item.external_id}</code></dd></>}
      {item.number && !item.url && <><dt>PR number</dt><dd>{item.number}</dd></>}
      <dt>Approved commit</dt><dd><code>{item.bound_commit_sha}</code></dd>
      <dt>Observed head</dt><dd><code>{item.observed_head_sha ?? 'Not recorded'}</code></dd>
      <dt>Approval</dt><dd><code>{item.approval_id}</code></dd>
      <dt>Node</dt><dd><code>{item.node_instance_id}</code></dd>
    </dl>
  </li>
}

export default function ActionStatus(scope: RunScope) {
  const [cursors, setCursors] = useState<string[]>([])
  const initial = readActions(scope, { limit: 100, cursors: [] })
  return <RunPanel scope={scope} shortcut="Actions" label="Show external actions" title="External actions"
    initial={initial} reset={() => { setCursors([]) }}>
    {(page, load) => <>
      <code>{scope.run}</code>
      <p className="inspection-caption">Recorded actions as of <HistoryTime timestamp={page.observed_at} />. This view uses saved receipts.</p>
      <div className="inspection-controls">
        <button type="button" onClick={() => { setCursors([]); load(initial) }}>
          {cursors.length ? 'First page' : 'Refresh actions'}</button>
        {page.next_cursor && <button type="button" onClick={() => {
          if (!page.next_cursor) return
          const next = [...cursors, page.next_cursor]
          setCursors(next)
          const last = page.items.at(-1)
          load(readActions(scope, { limit: 100, cursors: next }, last && actionKey(last)))
        }}>Next page</button>}
      </div>
      {page.items.length ? <ul className="draft-list" role="list">
        {page.items.map(item => <Draft key={actionKey(item)} item={item} />)}
      </ul> : <p role="status">No external actions recorded on this page.</p>}
    </>}
  </RunPanel>
}

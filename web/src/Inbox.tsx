import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { csrfToken } from './api/currentSession'
import { request, type Action, type Review, type View } from './api/inbox'
import Usage from './Usage'

type Props = { namespace: string; marker: string; expire: () => void; close: () => void; initial?: string }

function Deadline({ deadline, now }: { deadline: string; now: number }) {
  const minutes = Math.ceil((Date.parse(deadline) - now) / 60000)
  return <time dateTime={deadline}>{minutes > 0 ? `${String(minutes)} min left` : 'Expired'}
    {' · '}{new Date(deadline).toLocaleString()}</time>
}

function Evidence({ review, now, send, comments, write }: {
  review: Review; now: number; send: (action: Action) => void; comments: string; write: (value: string) => void
}) {
  const { item, result, cost, json, revision } = review
  const answer = (decision: 'approve' | 'reject') => { send({ kind: 'submit', id: item.id, revision, decision, comments }) }
  return <article>
    <div className="review-heading">
      <span className="waiting-label">Waiting for review</span>
      <Deadline deadline={item.deadline} now={now} />
    </div>
    <h2><bdi>{item.question}</bdi></h2>
    <p><code>{item.graph} / {item.step}</code> · <code>{item.run_id}</code></p>
    <div className="review-columns">
      <div>
        <h3>Saved result · <code>{item.agent}</code></h3>
        <pre tabIndex={0}>{json}</pre>
        <details><summary>Versions and SHA-256 digests</summary>
          <dl>{Object.entries({
            'Graph version': item.graph_version_id, Graph: item.graph_digest, Attempt: item.attempt_id,
            Source: item.source_digest, Schema: item.schema_digest, 'Result version': item.result_id,
            Result: item.result_digest, 'Session version': item.session_id, Session: item.session_digest,
            Cost: item.cost_digest, Revision: revision,
          }).map(([label, value]) => <div key={label}><dt>{label}</dt><dd><code>{value}</code></dd></div>)}</dl>
        </details>
      </div>
      <div className="review-decision">
        <h3>Evidence</h3>
        <p>Kora verified the output schema and saved result and session digests. No independent quality check was supplied.</p>
        <p>Estimated cost <strong>{cost.usd_estimate === null ? cost.pricing_status.replaceAll('_', ' ')
          : '$' + cost.usd_estimate}</strong> · {cost.completeness} coverage</p>
        <Usage result={result} />
        <h3>Decision</h3>
        <p>Approval completes this run. Rejection fails it. Neither sends or publishes the result.</p>
        <label>Feedback (optional)
          <textarea rows={4} maxLength={2048} value={comments} onChange={event => { write(event.target.value) }} />
        </label>
        {Date.parse(item.deadline) <= now ? <p role="alert">The deadline has passed.</p>
          : <div className="graph-pages">
            <button className="approve-review" type="button" onClick={() => { answer('approve') }}>Approve and finish</button>
            <button type="button" onClick={() => { answer('reject') }}>Reject</button>
          </div>}
      </div>
    </div>
  </article>
}

export default function Inbox({ namespace, marker, initial, expire, close }: Props) {
  const [view, show] = useState<View | null>(null)
  const [draft, save] = useState<{ revision: string; comments: string } | null>(null)
  const [now, tick] = useState(Date.now)
  const current = useRef<AbortController | null>(null)
  const selected = useRef<Action | null>(null)
  const send = useCallback((action: Action) => {
    if (current.current) return
    if (marker !== csrfToken()) { expire(); return }
    const controller = new AbortController()
    current.current = controller
    selected.current = action.kind === 'submit' ? null : action
    show(null)
    void request(namespace, action, marker, controller.signal).then(result => {
      if (controller !== current.current) return
      current.current = null
      if (result.kind === 'expired' || marker !== csrfToken()) { expire(); return }
      tick(Date.now())
      save(previous => result.kind === 'review' && previous?.revision === result.revision ? previous : null)
      show(result)
    })
  }, [namespace, marker, expire])
  useLayoutEffect(() => {
    let active = true
    queueMicrotask(() => { if (active) send(initial ? { kind: 'read', id: initial } : { kind: 'list' }) })
    const check = () => {
      if (marker !== csrfToken()) expire()
      else tick(Date.now())
    }
    const timer = window.setInterval(check, 1000)
    const focus = () => {
      check()
      if (selected.current && marker === csrfToken()) send(selected.current)
    }
    window.addEventListener('focus', focus)
    return () => {
      active = false
      window.clearInterval(timer)
      window.removeEventListener('focus', focus)
      current.current?.abort()
      current.current = null
    }
  }, [initial, send, marker, expire])
  return <section className="graph-catalog inbox" data-personal="" aria-label="Inbox" aria-busy={!view}>
    <div className="graph-toolbar">
      <button type="button" onClick={close}>{initial ? 'Close review' : 'Back to session'}</button>
      <button type="button" disabled={!view} onClick={() => { send({ kind: 'list' }) }}>
        {view?.kind === 'page' ? 'Refresh Inbox' : 'All questions'}
      </button>
    </div>
    {!view && <p role="status">Checking Inbox…</p>}
    {view?.kind === 'error' && <p role="alert">{view.message}</p>}
    {view?.kind === 'finished' && <p role="status">{view.status === 'succeeded'
      ? 'Result approved. Run succeeded.' : 'Result rejected. Run failed.'}</p>}
    {view?.kind === 'page' && <>
      <h2>Waiting for review</h2>
      {!view.items.length && <p role="status">No pending questions on this page.</p>}
      <ul>{view.items.map(entry => <li key={entry.id}>
        <button type="button" onClick={() => { send({ kind: 'read', id: entry.id }) }}>
          <strong><bdi>{entry.question}</bdi></strong>
          <Deadline deadline={entry.deadline} now={now} />
          <code>{entry.graph} / {entry.step} · {entry.run_id}</code>
        </button>
      </li>)}</ul>
      {view.next && <button type="button" onClick={() => { if (view.next) send({ kind: 'list', cursor: view.next }) }}>
        Next page
      </button>}
    </>}
    {view?.kind === 'review' && <Evidence review={view} now={now} send={send}
      comments={draft?.comments ?? ''} write={comments => { save({ revision: view.revision, comments }) }} />}
  </section>
}

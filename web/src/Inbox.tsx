import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { csrfToken } from './api/currentSession'
import { request, type Action, type Review, type View } from './api/inbox'
import Usage from './Usage'

type Question = { id: string; run: string }
type Selection = Extract<Action, { kind: 'list' }> | ({ kind: 'read' } & Question)
type Decision = Extract<Action, { kind: 'submit' }>
type Props = {
  namespace: string; marker: string; expire: () => void; close: () => void; initial?: Question; checking?: boolean
}

function Deadline({ deadline, now }: { deadline: string; now: number }) {
  const minutes = Math.ceil((Date.parse(deadline) - now) / 60000)
  return <time dateTime={deadline}>{minutes > 0 ? `${String(minutes)} min left` : 'Expired'}
    {' · '}{new Date(deadline).toLocaleString()}</time>
}

function Evidence({ review, now, send, comments, write }: {
  review: Review; now: number; send: (action: Decision) => void; comments: string; write: (value: string) => void
}) {
  const { item, result, cost, json, revision } = review
  const answer = (decision: 'approve' | 'reject') => {
    if (Date.now() < Date.parse(item.deadline)) send({ kind: 'submit', id: item.id, revision, decision, comments })
  }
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
        <div className="graph-pages">
          <button className="approve-review" type="button" onClick={() => { answer('approve') }}>Approve and finish</button>
          <button type="button" onClick={() => { answer('reject') }}>Reject</button>
        </div>
      </div>
    </div>
  </article>
}

export default function Inbox({ namespace, marker, initial, checking, expire, close }: Props) {
  const [view, show] = useState<View | null>(null)
  const [draft, save] = useState<{ revision: string; comments: string } | null>(null)
  const [now, tick] = useState(Date.now)
  const current = useRef<AbortController | null>(null)
  const selected = useRef<Selection | null>(initial ? { kind: 'read', ...initial } : { kind: 'list' })
  const abort = useCallback(() => {
    current.current?.abort()
    current.current = null
  }, [])
  const send = useCallback((action: Selection | Decision) => {
    if (checking || current.current) return
    if (marker !== csrfToken()) { expire(); return }
    const controller = new AbortController()
    current.current = controller
    selected.current = action.kind === 'submit' ? null : action
    if (action.kind !== 'read') save(null)
    show(null)
    void request(namespace, action, marker, controller.signal).then(result => {
      if (controller !== current.current) return
      current.current = null
      if (result.kind === 'expired' || marker !== csrfToken()) { expire(); return }
      tick(Date.now())
      if (result.kind === 'review' && (action.kind !== 'read' || action.run !== result.item.run_id)) {
        save(null)
        show({ kind: 'error', message: 'The question no longer matches this run.' })
        return
      }
      save(previous => result.kind === 'review' && previous?.revision === result.revision ? previous : null)
      show(result)
    })
  }, [namespace, marker, expire, checking])
  const standalone = !initial
  useLayoutEffect(() => {
    if (checking) return
    let active = true
    const focus = () => {
      if (marker !== csrfToken()) { flushSync(expire); return }
      if (!selected.current) return
      abort()
      flushSync(() => { show(null) })
      if (standalone) send(selected.current)
    }
    queueMicrotask(() => { if (active && selected.current) send(selected.current) })
    window.addEventListener('focus', focus)
    return () => {
      active = false
      window.removeEventListener('focus', focus)
      if (selected.current) abort()
    }
  }, [checking, standalone, send, abort, marker, expire])
  useLayoutEffect(() => {
    const check = () => {
      if (marker !== csrfToken()) expire()
      else tick(Date.now())
    }
    const timer = window.setInterval(check, 1000)
    return () => {
      window.clearInterval(timer)
      abort()
    }
  }, [marker, expire, abort])
  if (checking) {
    if (view?.kind === 'review' || view?.kind === 'page') show(null)
    return null
  }
  if (view?.kind === 'review' && Date.parse(view.item.deadline) <= now) {
    save(null)
    show({ kind: 'error', message: 'The deadline has passed.' })
  }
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
        <button type="button" onClick={() => { send({ kind: 'read', id: entry.id, run: entry.run_id }) }}>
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

import { shortId } from './identifiers'
import { QuoteEvidence } from './QuoteEvidence'
import Icon from './Icon'
import { useNavigationLock } from './navigationLock'
import { useCallback, useId, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { csrfToken } from './api/currentSession'
import { request, type Action, type Review, type View } from './api/inbox'
import RunState from './RunState'
import Usage from './Usage'

type Question = { id: string; run: string; graphVersion: string; checkedGraph?: string }
type Selection = Extract<Action, { kind: 'list' }> | ({ kind: 'read' } & Question)
type Decision = Extract<Action, { kind: 'submit' }>
type Props = {
  namespace: string; marker: string; expire: () => void; close: () => void; initial?: Question; checking?: boolean
}

export function JsonEvidence({ title, json, disclosures, copy }: {
  title: string; json: string; copy?: boolean; disclosures?: ReadonlyMap<string, boolean>
}) {
  const [copied, setCopied] = useState<{ json: string; message: string } | null>(null)
  if (copied && copied.json !== json) setCopied(null)
  const region = useRef<HTMLPreElement>(null)
  const toggle = useRef<HTMLButtonElement>(null)
  const key = 'expand-' + title
  const [expanded, expand] = useState(disclosures?.get(key) ?? false)
  const [overflow, measure] = useState(disclosures?.has(key) ?? false)
  const id = useId()
  useLayoutEffect(() => {
    const button = toggle.current
    if (button?.matches(':focus-visible')) button.scrollIntoView({ block: 'nearest' })
  }, [expanded])
  useLayoutEffect(() => {
    const element = region.current
    if (!element || expanded) return
    const observer = new ResizeObserver(() => {
      const overflowing = element.scrollHeight > element.clientHeight + 1
      if (!overflowing && toggle.current === document.activeElement) element.focus({ preventScroll: true })
      measure(overflowing)
    })
    observer.observe(element)
    return () => { observer.disconnect() }
  }, [json, expanded])
  const clipped = overflow && !expanded
  return <div className="json-evidence" data-clipped={clipped || undefined}>
    <pre ref={region} id={id + 'json'} role="region" tabIndex={0} aria-label={title}
      aria-describedby={clipped ? id + 'cue' : undefined} data-expanded={expanded || undefined}>
      {json.replace(/[\p{Bidi_Control}\p{Zl}\p{Zp}]/gu,
        character => '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'))}
    </pre>
    {copy && <div className="copy-json">
      <button type="button" onClick={() => {
        const fallback = 'Select the JSON and copy it manually.'
        const browser: { clipboard?: Partial<Clipboard> | null } = navigator
        if (!browser.clipboard?.writeText) { setCopied({ json, message: fallback }); return }
        void browser.clipboard.writeText(region.current?.textContent ?? '').then(
          () => { setCopied({ json, message: 'Copied' }) }, () => { setCopied({ json, message: fallback }) })
      }}>Copy</button>
      <span aria-live="polite">{copied?.message}</span>
    </div>}
    {(clipped || expanded) && <div className="json-overflow">
      <p id={id + 'cue'}>{expanded ? 'Showing the full JSON.' : 'More JSON continues below. Scroll this region or expand it.'}</p>
      <button ref={toggle} type="button" aria-controls={id + 'json'} aria-expanded={expanded} data-focus={key}
        onClick={() => { expand(!expanded) }}>{expanded ? 'Collapse JSON' : 'Expand full JSON'}</button>
    </div>}
  </div>
}

function Deadline({ deadline, now }: { deadline: string; now: number }) {
  const minutes = Math.ceil((Date.parse(deadline) - now) / 60000)
  return <time dateTime={deadline}>{minutes > 0 ? `${String(minutes)} min left` : 'Expired'}
    {' · '}{new Date(deadline).toLocaleString()}</time>
}

function Evidence({ namespace, review, now, send, comments, write }: {
  namespace: string; review: Review; now: number; send: (action: Decision) => void; comments: string; write: (value: string) => void
}) {
  const { item, result, cost, json, revision } = review
  const answer = (decision: 'approve' | 'reject') => {
    if (Date.now() < Date.parse(item.deadline)) send({ kind: 'submit', id: item.id, run: item.run_id, revision, decision, comments })
  }
  return <article>
    <div className="review-heading">
      <RunState state="waiting" review />
      <Deadline deadline={item.deadline} now={now} />
    </div>
    <h2 tabIndex={-1}><bdi>{item.question}</bdi></h2>
    <p><code>{item.graph} / {item.step}</code> · <code>{item.run_id}</code></p>
    <div className="review-columns">
      <div>
        <h3>Saved result · <code>{item.agent}</code></h3>
        {review.checked ? <>
          <QuoteEvidence {...review.checked} namespace={namespace} run={item.run_id} attempt={result.attempt_id} />
          <details><summary>Saved result JSON</summary><JsonEvidence title="Saved result JSON" json={json} /></details>
        </> : <JsonEvidence title="Saved result JSON" json={json} />}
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
        {review.checked ? <p>Kora found the exact quote in the saved input. Check whether the full message supports the topic.</p>
          : <>
            <p>Kora verified the output schema and saved result and session digests. No independent quality check was supplied.</p>
            <a className="inbox-run" target="_blank" rel="noreferrer" href={`/console/runs/${namespace}/${item.run_id}`}>Open run (new tab)</a>
            <p>Choose <strong>Show run inputs</strong> to check the original messages when available.</p>
          </>}
        <p>Estimated cost <strong>{cost.usd_estimate === null ? cost.pricing_status.replaceAll('_', ' ')
          : '$' + cost.usd_estimate}</strong> · {cost.completeness} coverage</p>
        <Usage result={result} />
        <h3>Decision</h3>
        <p id="decision-effects">Approval completes this run. Rejection fails it. Neither sends or publishes the result.
          Closing the review discards unsent feedback.</p>
        <label>Feedback (optional)
          <textarea aria-describedby="decision-effects" rows={4} maxLength={2048} value={comments} onChange={event => { write(event.target.value) }} />
        </label>
        <div className="graph-pages">
          <button className="approve-review primary" type="button" onClick={() => { answer('approve') }}><Icon name="check" />Approve and finish</button>
          <button type="button" onClick={() => { answer('reject') }}>Reject</button>
        </div>
      </div>
    </div>
  </article>
}

export default function Inbox({ namespace, marker, initial, checking, expire, close }: Props) {
  const [view, show] = useState<View | { kind: 'sending' } | null>(null)
  const [draft, save] = useState<{ revision: string; comments: string } | null>(null)
  const [now, tick] = useState(Date.now)
  const region = useRef<HTMLElement>(null)
  const origin = useRef<{ id: string; offset: number; cursor?: string } | null>(null)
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
    if (action.kind === 'read' && selected.current?.kind === 'list') {
      origin.current = { id: action.id, offset: window.scrollY, cursor: selected.current.cursor }
    }
    selected.current = action.kind === 'submit' ? null : action
    if (action.kind !== 'read') save(null)
    show(action.kind === 'submit' ? { kind: 'sending' } : null)
    void request(namespace, action, marker, controller.signal).then(result => {
      if (controller !== current.current) return
      current.current = null
      if (result.kind === 'expired' || marker !== csrfToken()) { expire(); return }
      tick(Date.now())
      if (result.kind === 'review' && (action.kind !== 'read' || action.run !== result.item.run_id
        || action.graphVersion !== result.item.graph_version_id
        || (action.checkedGraph !== undefined && (result.item.version !== 3 || action.checkedGraph !== result.item.graph)))) {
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
  useLayoutEffect(() => {
    const panel = region.current
    const position = view?.kind === 'page' ? origin.current : null
    if (position) origin.current = null
    if (!panel || document.querySelector('dialog[open]')) return
    const active = document.activeElement
    if (active !== document.body && !panel.contains(active)) return
    if (position) {
      const row = panel.querySelector<HTMLButtonElement>(`[data-question="${position.id}"]`)
      if (row) {
        window.scrollTo(0, position.offset)
        row.focus({ preventScroll: true })
        const bounds = row.getBoundingClientRect()
        if (bounds.bottom <= 0 || bounds.top >= window.innerHeight) row.scrollIntoView({ block: 'nearest' })
        return
      }
    }
    panel.querySelector<HTMLElement>('h2, .inbox-error, p[tabindex]')?.focus()
  }, [view])
  useLayoutEffect(() => {
    const panel = region.current
    return () => {
      if (!panel?.contains(document.activeElement)) return
      queueMicrotask(() => {
        if (document.activeElement === document.body) document.querySelector<HTMLElement>('.run-header h1')?.focus()
      })
    }
  }, [])
  if (checking && (view?.kind === 'review' || view?.kind === 'page')) show(null)
  if (view?.kind === 'review' && Date.parse(view.item.deadline) <= now) {
    save(null)
    show({ kind: 'error', message: 'The deadline has passed.' })
  }
  const refresh = () => {
    send(initial ? { kind: 'read', ...initial } : { kind: 'list', cursor: origin.current?.cursor })
  }
  const sending = view?.kind === 'sending'
  useNavigationLock(sending)
  const back = () => {
    if (sending) return
    if (view?.kind === 'page' || initial) close()
    else if (view) refresh()
  }
  return <section className="graph-catalog inbox" ref={region} data-personal="" aria-label="Inbox"
    onKeyDown={event => {
      if (event.key === 'Escape' && !event.defaultPrevented && !event.nativeEvent.isComposing) {
        event.preventDefault()
        back()
      }
    }}>
    <div className="graph-toolbar">
      {initial && <button type="button" disabled={sending} onClick={close}><Icon name="back" />Close review</button>}
      {(!initial || view?.kind !== 'finished') && <button type="button" disabled={!view || sending || checking} onClick={refresh}>
        {initial ? 'Refresh question' : view?.kind === 'page' ? 'Refresh Inbox' : 'All questions'}
      </button>}
    </div>
    {!view && <p tabIndex={-1}>Checking Inbox…</p>}
    {sending && <p role="status" tabIndex={-1}>Sending decision…</p>}
    {view?.kind === 'error' && <div className="inbox-error" role="alert" tabIndex={-1}>
      <p>{view.message}</p>
      {view.run && !initial && <a className="inbox-run" href={`/console/runs/${namespace}/${view.run}`}>
        Open run <code>{view.run}</code>
      </a>}
      {view.code && <code>{view.code}</code>}
      {view.requestId && <p>Request <code>{view.requestId}</code></p>}
      {view.errorRequestId && view.errorRequestId !== view.requestId && <p>Error request <code>{view.errorRequestId}</code></p>}
    </div>}
    {view?.kind === 'finished' && <p role="status" tabIndex={-1}>{view.status === 'succeeded'
      ? 'Result approved. Run succeeded.' : 'Result rejected. Run failed.'}</p>}
    {view?.kind === 'page' && <>
      <h2 tabIndex={-1}>Waiting for review</h2>
      {!view.items.length && <p role="status">No pending questions on this page.</p>}
      <ul>{view.items.map(entry => <li key={entry.id}>
        <button type="button" data-question={entry.id} onClick={() => {
          send({ kind: 'read', id: entry.id, run: entry.run_id, graphVersion: entry.graph_version_id,
            checkedGraph: entry.version === 3 ? entry.graph : undefined })
        }}>
          <strong><bdi>{entry.question}</bdi></strong>
          <Deadline deadline={entry.deadline} now={now} />
          <code title={entry.run_id}>{entry.graph} / {entry.step} · {shortId(entry.run_id, view.items.map(row => row.run_id))}</code>
        </button>
      </li>)}</ul>
      {view.next && <button type="button" onClick={() => { if (view.next) send({ kind: 'list', cursor: view.next }) }}>
        Next page
      </button>}
    </>}
    {view?.kind === 'review' && <Evidence namespace={namespace} review={view} now={now} send={send}
      comments={draft?.comments ?? ''} write={comments => { save({ revision: view.revision, comments }) }} />}
  </section>
}

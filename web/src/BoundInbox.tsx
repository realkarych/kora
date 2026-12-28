import { shortId } from './identifiers'
import Icon from './Icon'
import { useNavigationLock } from './navigationLock'
import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { actionable, localRepair, requestBound, statuses, type Decision, type Page, type Review, type Selection } from './api/boundInbox'
import { csrfToken } from './api/currentSession'
import type { Problem } from './api/runList'
import { rememberRecheck } from './runNavigation'
import BoundEvidence, { BoundStatus, CommitTarget } from './BoundEvidence'
import './boundInbox.css'

type Props = { namespace: string; marker: string; expire: () => void; close: () => void }
type List = Extract<Selection, { kind: 'list' }>
type Draft = { review: Review; comments: string }
type Notice = { message: string; problem?: Problem }
type BoundResult = Awaited<ReturnType<typeof requestBound>>
type View = Page | Review | Problem
type Position = { offset: number; focus: string | undefined }
type Recheck = { restore: () => void; disclosures: ReadonlyMap<string, boolean> }
const initial: List = { kind: 'list', status: 'pending' }

function sameReview(previous: Review, next: Review) {
  if (previous.raw !== null || next.raw !== null) return previous.raw === next.raw
  return previous.revision === next.revision && JSON.stringify(previous.item) === JSON.stringify(next.item)
    && JSON.stringify(previous.cost) === JSON.stringify(next.cost)
}

function readError(problem: Problem) {
  if (problem.status === 403) return 'Commit reviews require Viewer, transcript and approval access in this namespace.'
  if (problem.status === 404) return 'This request is unavailable. Check the queue again.'
  if (problem.status === 409 || problem.status === 422) return 'This selection is unavailable. Start at the first page.'
  return problem.message
}

function outcome(problem: Problem) {
  if (problem.status === 409) return 'The decision was refused. Check the current status and revision below.'
  if (problem.status === 404 || problem.status === 405) return 'This server could not accept a decision. The request or response route is unavailable.'
  if (problem.status === 503) return 'The service could not confirm the decision. Check the request before trying again.'
  return 'Delivery is uncertain. Check the current request before trying again.'
}

function decisionNotice(receipt: BoundResult): Notice | null {
  if (receipt.kind === 'receipt') {
    return { message: receipt.status === 'approved' ? 'Commit approved. The step succeeded. The run may continue.'
      : 'Commit rejected. The step failed.' }
  }
  if (receipt.kind === 'problem') return { message: outcome(receipt), problem: receipt }
  return null
}

function Diagnostic({ problem }: { problem: Problem }) {
  return <div><code>{problem.code}</code>{problem.ids.map(id => <code key={id}>Request {id}</code>)}</div>
}

export default function BoundInbox({ namespace, marker, expire, close }: Props) {
  const [list, setList] = useState<List>(initial)
  const [view, show] = useState<View | null>(null)
  const [notice, inform] = useState<Notice | null>(null)
  const [now, tick] = useState(Date.now)
  const [draft, save] = useState<Draft | null>(null)
  const current = useRef<AbortController | null>(null)
  const selected = useRef<Selection>(initial)
  const section = useRef<HTMLElement>(null)
  const [origin, setOrigin] = useState<Position | null>(null)
  const restore = useRef<Position | null>(null)
  const recheck = useRef<Recheck | null>(null)
  const [disclosures, setDisclosures] = useState<ReadonlyMap<string, boolean>>()
  const posting = useRef(false)
  const [sending, setSending] = useState(false)
  useNavigationLock(sending)

  const load = useCallback(async (selection: Selection, answer?: { review: Review; decision: Decision; comments: string }) => {
    if (current.current) return
    if (marker !== csrfToken()) { expire(); return }
    selected.current = selection
    const controller = new AbortController()
    current.current = controller
    if (selection.kind === 'list') {
      save(null)
      setList(selection)
    }
    show(null)
    inform(null)
    const valid = (result: BoundResult) => {
      if (controller.signal.aborted) return false
      if (marker !== csrfToken() || (result.kind === 'problem' && result.status === 401)) { expire(); return false }
      return true
    }
    let result = await requestBound(namespace, selection, marker, controller.signal)
    if (!valid(result)) return
    let note: Notice | null = null
    if (answer && result.kind === 'review') {
      save(null)
      if (!actionable(result, Date.now()) || !sameReview(answer.review, result)) {
        note = { message: 'The request changed. No decision was sent. Review the current evidence.' }
      } else {
        posting.current = true
        setSending(true)
        const receipt = await requestBound(namespace, { kind: 'submit', ...answer }, marker, controller.signal)
        if (!valid(receipt)) return
        if (receipt.kind === 'problem' && receipt.status === 403) {
          result = receipt
        } else {
          note = decisionNotice(receipt)
          result = await requestBound(namespace, selection, marker, controller.signal)
          if (!valid(result)) return
        }
      }
    }
    posting.current = false
    setSending(false)
    current.current = null
    const next = result
    const time = Date.now()
    tick(time)
    if (next.kind === 'receipt') return
    save(previous => previous && next.kind === 'review' && actionable(next, time)
      && sameReview(previous.review, next) ? previous : null)
    inform(note)
    setDisclosures(next.kind === 'review' ? recheck.current?.disclosures : undefined)
    show(next)
  }, [namespace, marker, expire])

  useLayoutEffect(() => {
    const timer = window.setTimeout(() => { void load(initial) }, 0)
    const focus = () => {
      window.clearTimeout(timer)
      if (marker !== csrfToken()) { flushSync(expire); return }
      if (posting.current) return
      current.current?.abort()
      current.current = null
      const panel = section.current
      if (panel && !recheck.current) {
        const toggles = panel.querySelectorAll('.json-overflow button[data-focus]')
        recheck.current = {
          restore: rememberRecheck(panel),
          disclosures: new Map(Array.from(toggles, button =>
            [button.getAttribute('data-focus') ?? '', button.getAttribute('aria-expanded') === 'true'])),
        }
      }
      flushSync(() => { void load(selected.current) })
    }
    const clock = window.setInterval(() => {
      if (marker !== csrfToken()) expire()
    }, 1000)
    window.addEventListener('focus', focus)
    return () => {
      window.clearTimeout(timer)
      window.clearInterval(clock)
      window.removeEventListener('focus', focus)
      current.current?.abort()
      current.current = null
    }
  }, [marker, expire, load])

  useLayoutEffect(() => {
    const panel = section.current
    if (!panel) return
    if (recheck.current) {
      if (view) {
        recheck.current.restore()
        recheck.current = null
        restore.current = null
      }
      return
    }
    const position = view && restore.current
    if (view) restore.current = null
    const active = document.activeElement
    if (active !== document.body && !panel.contains(active)) return
    if (!view && active !== document.body) return
    if (view && !position && active !== document.body && !active?.matches('[role="status"]')) return
    const row = position?.focus && panel.querySelector<HTMLElement>(`[data-focus="${position.focus}"]`)
    if (position && row) {
      window.scrollTo(0, position.offset)
      row.focus({ preventScroll: true })
      const box = row.getBoundingClientRect()
      if (box.bottom <= 0 || box.top >= innerHeight) row.scrollIntoView({ block: 'nearest' })
    } else {
      panel.querySelector<HTMLElement>('.bound-notice, h2, [role="alert"], [role="status"]')?.focus()
    }
  }, [view])

  const deadline = view?.kind === 'review' && view.item.status === 'pending' ? view.item.deadline : null
  const expired = deadline !== null && Date.parse(deadline) <= now
  useLayoutEffect(() => {
    if (!deadline || expired) return
    const timer = window.setTimeout(() => {
      const time = Date.now()
      tick(time)
      if (time >= Date.parse(deadline)) {
        save(null)
        if (section.current?.querySelector('.bound-decision')?.contains(document.activeElement)) {
          section.current.querySelector('h2')?.focus()
        }
      }
    }, Math.min(2147483647, Math.max(0, Date.parse(deadline) - Date.now())))
    return () => { window.clearTimeout(timer) }
  }, [deadline, expired, now])
  const back = () => {
    if (posting.current) return
    if (selected.current.kind === 'list') { close(); return }
    current.current?.abort()
    current.current = null
    recheck.current = null
    restore.current = origin
    setOrigin(null)
    void load(list)
  }
  const answer = (decision: Decision) => {
    if (view?.kind !== 'review' || !actionable(view, Date.now())) return
    void load(selected.current, { decision, review: view, comments: draft?.comments ?? '' })
  }

  const destination = view?.kind === 'review' ? localRepair(view.item)?.destination : null
  const publishing = view?.kind === 'review' && view.item.form.kind === 'publication'
  return <section ref={section} className="bound-inbox" aria-label="Commit-bound Inbox" data-personal=""
    onKeyDown={event => {
      if (event.key === 'Escape' && !event.defaultPrevented && !event.nativeEvent.isComposing) back()
    }}>
    <div className="bound-toolbar">
      {origin && <button type="button" disabled={sending} onClick={back}><Icon name="back" />Back to queue</button>}
      <button type="button" aria-disabled={!view} onClick={() => { if (view) void load(selected.current) }}>Refresh</button>
    </div>
    {notice && <div className="bound-notice" role="status" tabIndex={-1}>
      {notice.message}{notice.problem && <Diagnostic problem={notice.problem} />}
    </div>}
    {!view && <p role="status" tabIndex={-1}>{sending ? 'Confirming decision…' : 'Checking commit reviews…'}</p>}
    {view?.kind === 'problem' && <div role="alert" tabIndex={-1}>
      <p>{readError(view)}</p><Diagnostic problem={view} />
      {list.cursor && <button type="button" onClick={() => { setOrigin(null); void load({ ...list, cursor: undefined }) }}>First page</button>}
    </div>}
    {view?.kind === 'page' && <>
      <h2 tabIndex={-1}>Commit-bound approvals</h2>
      <div className="bound-filters" role="group" aria-label="Review status">
        {([...statuses, 'all'] as const).map(status => <button type="button" key={status}
          data-focus={status} aria-pressed={list.status === status} onClick={() => {
            restore.current = { offset: window.scrollY, focus: status }
            void load({ kind: 'list', status })
          }}>
          {status.charAt(0).toUpperCase() + status.slice(1)}
        </button>)}
      </div>
      {!view.items.length && <p role="status">No commit reviews on this page.</p>}
      <ol>{view.items.map(item => <li key={item.id}>
        <button type="button" data-focus={item.id} onClick={() => {
          setOrigin({ focus: item.id, offset: window.scrollY })
          void load({ kind: 'read', id: item.id, run: item.run_id, graphVersion: item.graph_version_id, commit: item.bound_commit_sha })
        }}>
          <BoundStatus status={item.status} />
          <strong>{item.step}</strong>
          <span className="bound-deadline">{item.deadline ? <time dateTime={item.deadline}>Deadline {item.deadline}</time> : 'No deadline'}</span>
          <CommitTarget item={item} />
          <code title={item.run_id}>{shortId(item.run_id, view.items.map(row => row.run_id))}</code>
        </button>
      </li>)}</ol>
      <div className="graph-pages">
        {view.next && <button type="button" data-focus="next" onClick={() => { if (view.next) void load({ ...list, cursor: view.next }) }}>Next page</button>}
        {list.cursor && <button type="button" data-focus="first" onClick={() => { void load({ kind: 'list', status: list.status }) }}>First page</button>}
      </div>
    </>}
    {view?.kind === 'review' && <BoundEvidence namespace={namespace} review={view} disclosures={disclosures}>
      {view.item.status === 'pending' && (expired ? <p>The deadline has passed. Refresh to check the recorded status.</p>
        : !actionable(view, now) ? <p>No decision is available for this target.</p>
          : notice ? <p>Refresh and review the evidence before responding.</p> : <div className="bound-decision">
            <h3>Decision</h3>
            <p id="bound-effects">Approval lets this step succeed for the bound commit. The run can continue.
              Rejection fails the step. Neither outcome confirms publication.</p>
            <label>Feedback (optional)
              <textarea data-focus="feedback" rows={3} maxLength={2048} aria-describedby="bound-effects"
                value={draft?.comments ?? ''} onChange={event => { save({ review: view, comments: event.target.value }) }} />
            </label>
            <div className="graph-pages">
              <button type="button" className="bound-approve primary" data-focus="approve" onClick={() => { answer('approve') }}><Icon name="check" />
                {publishing ? 'Approve publication'
                  : destination ? destination.mode === 'github' ? 'Approve draft PR' : 'Approve simulation' : 'Approve commit'}
              </button>
              <button type="button" data-focus="reject" onClick={() => { answer('reject') }}>Reject</button>
            </div>
          </div>)}
    </BoundEvidence>}
  </section>
}

import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { csrfToken } from './api/currentSession'
import { externalLink, externalLinkLabel, requestPersonal, type Action, type Filter, type Page, type PersonalItem } from './api/personalInbox'
import type { Problem } from './api/runList'
import { HistoryTime } from './EventInspector'
import Icon from './Icon'
import { useNavigationLock } from './navigationLock'
import { mentionOutcome, publicationBadge } from './publicationReceipts'
import { rememberRecheck } from './runNavigation'
import './personalInbox.css'

type Props = {
  namespace: string; marker: string; expire: () => void; close: () => void
  visit: (run: string) => boolean; checking: boolean
}

const SHORT_SUMMARY_CHARS = 220
const PREVIEW_CHARS = 140

function summaryPreview(text: string): string | null {
  const lineBreak = /\r\n?|\n/u
  if (text.length <= 2 * SHORT_SUMMARY_CHARS && text.split(lineBreak, 3).length <= 2
    && Array.from(text).length <= SHORT_SUMMARY_CHARS) return null

  const firstLine = text.trimStart().split(lineBreak, 1)[0]?.trimEnd() ?? ''
  const characters = Array.from(firstLine.slice(0, 2 * PREVIEW_CHARS + 1))
  if (characters.length <= PREVIEW_CHARS) return firstLine
  return characters.slice(0, PREVIEW_CHARS).join('').trimEnd() + '…'
}

function Summary({ item }: { item: PersonalItem }) {
  const text = item.summary
  const id = 'summary-' + item.item_id
  const preview = summaryPreview(text)
  if (preview === null) return <p><bdi>{text}</bdi></p>
  return <div className="personal-summary">
    {preview && <p><bdi>{preview}</bdi></p>}
    <details className="personal-full-summary" data-disclosure={id}>
      <summary data-focus={id}>Full summary</summary>
      <p><bdi>{text}</bdi></p>
    </details>
  </div>
}

function Outcomes({ item }: { item: PersonalItem }) {
  const publication = publicationBadge(item.publication_status)
  const mention = mentionOutcome(item.notification_status, item.notification_detail)
  const details = mention ? mention.details : item.notification_detail?.trim() ? [item.notification_detail.trim()] : []
  return <>
    <div className="personal-outcomes">
      <span className="run-state" data-shape={publication.shape}>
        <Icon name={publication.icon} />{publication.label}
      </span>
      {mention && <span className="run-state" data-shape={mention.shape}>
        <Icon name={mention.icon} />{mention.label}
      </span>}
    </div>
    {details.map((text, index) => <p key={index} className="personal-detail"><bdi>{text}</bdi></p>)}
  </>
}

const empty = { all: 'Your inbox is empty.', unread: 'No unread items.', read: 'No read items.' }

export default function PersonalInbox({ namespace, marker, expire, close, visit, checking }: Props) {
  const [filter, select] = useState<Filter>('all')
  const [page, show] = useState<Page | null>(null)
  const [pending, setPending] = useState<Action | null>(null)
  const [problem, warn] = useState<Problem | null>(null)
  const active = useRef<{ kind: Action['kind']; controller: AbortController } | null>(null)
  const section = useRef<HTMLElement>(null)
  const restore = useRef<(() => void) | null>(null)
  const focusRow = useRef<number | null>(null)
  const sending = pending?.kind === 'ack'
  useNavigationLock(sending)

  const send = useCallback((action: Action, index?: number) => {
    if (checking || active.current) return
    if (marker !== csrfToken()) { expire(); return }
    const controller = new AbortController()
    active.current = { kind: action.kind, controller }
    if (action.kind === 'list' && !action.position) show(null)
    warn(null)
    setPending(action)
    void requestPersonal(namespace, action, marker, controller.signal).then(result => {
      if (controller.signal.aborted) return
      active.current = null
      if (marker !== csrfToken() || (result.kind === 'problem' && result.status === 401)) { expire(); return }
      setPending(null)
      if (result.kind === 'problem') {
        if (result.status === 403) show(null)
        warn(action.kind === 'ack' && result.status !== 403
          ? { ...result, message: 'Could not confirm the read status. Refresh the inbox before trying again.' } : result)
        return
      }
      focusRow.current = index ?? null
      if (result.kind === 'page') {
        show(previous => {
          if (!previous) return result
          const seen = new Set(previous.items.map(item => item.item_id))
          return { ...result, items: [...previous.items, ...result.items.filter(item => !seen.has(item.item_id))] }
        })
      } else {
        show(previous => previous && { ...previous, items: filter === 'unread'
          ? previous.items.filter(item => item.item_id !== result.item.item_id)
          : previous.items.map(item => item.item_id === result.item.item_id ? result.item : item) })
      }
    })
  }, [checking, namespace, marker, expire, filter])

  useLayoutEffect(() => {
    const timer = window.setTimeout(() => { send({ kind: 'list', status: filter, position: null }) }, 0)
    const cancel = () => {
      window.clearTimeout(timer)
      active.current?.controller.abort()
      active.current = null
      setPending(null)
    }
    const focus = () => {
      if (active.current?.kind === 'ack') return
      if (section.current) restore.current ??= rememberRecheck(section.current)
      flushSync(() => { cancel(); show(null); warn(null) })
    }
    window.addEventListener('focus', focus)
    return () => {
      window.removeEventListener('focus', focus)
      cancel()
    }
  }, [filter, send])

  useLayoutEffect(() => {
    if (!page && !problem) return
    const index = focusRow.current
    focusRow.current = null
    if (restore.current) {
      restore.current()
      restore.current = null
    } else if (document.activeElement === document.body) {
      const panel = section.current
      const row = index === null ? null : panel?.querySelectorAll('h3').item(index)
      const target = row ?? panel?.querySelector<HTMLElement>(problem ? '[role="alert"]' : 'h2')
      target?.focus()
    }
  }, [page, problem])

  return <section ref={section} className="personal-inbox" aria-label="Personal inbox" data-personal=""
    onKeyDown={event => {
      if (!sending && event.key === 'Escape' && !event.defaultPrevented && !event.nativeEvent.isComposing) {
        event.preventDefault()
        close()
      }
    }}>
    <div className="personal-toolbar">
      <h2 tabIndex={-1}>Personal inbox</h2>
      <label>Status
        <select value={filter} disabled={sending} onChange={event => {
          const status = event.target.value
          if (status === 'all' || status === 'unread' || status === 'read') {
            show(null)
            warn(null)
            select(status)
          }
        }}>
          <option value="all">All</option>
          <option value="unread">Unread</option>
          <option value="read">Read</option>
        </select>
      </label>
      <button type="button" data-focus="refresh" disabled={checking || !!pending} onClick={() => {
        if (page && section.current) restore.current ??= rememberRecheck(section.current)
        send({ kind: 'list', status: filter, position: null })
      }}><Icon name="refresh" />Refresh Inbox</button>
    </div>
    {problem && <div role="alert" tabIndex={-1}>
      <p>{problem.status === 403 ? 'You no longer have access to this inbox.' : problem.message}</p>
      <code>{problem.code}</code>{problem.ids.map(id => <code key={id}>Request {id}</code>)}
    </div>}
    {!page && !problem && <p role="status">Loading inbox…</p>}
    {page && !page.items.length && !page.next && <p role="status">{empty[filter]}</p>}
    {page && <ol>{page.items.map((item, index) => {
      const url = externalLink(item.external_url)
      const unread = item.status === 'unread'
      return <li key={item.item_id}>
        <div className="personal-heading">
          <span className="run-state" data-shape={unread ? 'active' : 'inactive'}>
            <Icon name={unread ? 'run' : 'check'} />{unread ? 'Unread' : 'Read'}
          </span>
          <HistoryTime timestamp={item.created_at} />
        </div>
        <h3 tabIndex={-1}><bdi>{item.title}</bdi></h3>
        <Summary item={item} />
        <Outcomes item={item} />
        <div className="personal-actions">
          <button type="button" data-focus={'run-' + item.item_id} disabled={sending} onClick={() => {
            if (marker !== csrfToken()) expire()
            else visit(item.run_id)
          }}><Icon name="runs" />Open run</button>
          {unread && <button type="button" data-focus={'read-' + item.item_id} disabled={!!pending || checking}
            onClick={() => { send({ kind: 'ack', item }, index) }}>
            <Icon name="check" />{sending && pending.item.item_id === item.item_id ? 'Marking read…' : 'Mark read'}
          </button>}
          {url && <a href={url.href} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer"
            data-focus={'link-' + item.item_id}>
            <bdi>{externalLinkLabel(url, item)}</bdi><Icon name="actions" /><span className="visually-hidden"> (new tab)</span>
          </a>}
        </div>
      </li>
    })}</ol>}
    {page?.next && <button type="button" disabled={!!pending || checking} onClick={() => {
      send({ kind: 'list', status: filter, position: page.next }, page.items.length)
    }}>{pending?.kind === 'list' ? 'Loading…' : 'Load more'}</button>}
  </section>
}

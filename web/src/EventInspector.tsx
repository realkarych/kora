import { useLayoutEffect, useRef, type ReactNode } from 'react'
import type { RunEvent } from './api/generated/run-events'

function displayText(value: string): string {
  return Array.from(value, character => /[\p{Cc}\p{Bidi_Control}\p{Zl}\p{Zp}]/u.test(character)
    ? '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0') : character).join('')
}

const timeFormat: Intl.DateTimeFormatOptions = {
  year: 'numeric',
  month: 'short',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
  timeZoneName: 'shortOffset',
}
const localTime = new Intl.DateTimeFormat('en-GB', timeFormat)
const localTimeWithEra = new Intl.DateTimeFormat('en-GB', { ...timeFormat, era: 'short' })

export function HistoryTime({ timestamp }: { timestamp: string }) {
  const instant = new Date(timestamp.slice(0, 23) + 'Z')
  const formatter = instant.getFullYear() < 1 ? localTimeWithEra : localTime
  return <time dateTime={timestamp}>{formatter.format(instant)}</time>
}

export function EventKind({ event }: { event: RunEvent }) {
  return <bdi>{displayText(event.kind)}</bdi>
}

export function Actor({ event: { actor } }: { event: RunEvent }) {
  return <div className="event-actor">{actor.kind === 'system'
    ? <span>{actor.component} (system)</span>
    : <><bdi>{displayText(actor.owner)}</bdi> ({actor.kind})<code>{actor.token_id}</code></>}</div>
}

type InspectorProps = {
  children: ReactNode
  source: RunEvent
  events: RunEvent[]
  attempt: string | null
  busy: boolean
  choose: (attempt: string | null) => void
  close: () => void
}

export default function EventInspector({ source, events, attempt, busy, choose, close, children }: InspectorProps) {
  const panel = useRef<HTMLDialogElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const node = source.node_instance_id
  const related = events.filter(event => attempt !== null
    ? event.attempt_id === attempt
    : node !== null && event.node_instance_id === node)
  const attempts = new Set(related.flatMap(event => event.attempt_id === null ? [] : [event.attempt_id]))

  useLayoutEffect(() => {
    const dialog = panel.current
    if (!dialog) return
    const opener = document.getElementById(source.id)
    const fallback = document.querySelector<HTMLElement>('.run-header h1')
    const compact = window.matchMedia('(max-width: 1279px)')
    const display = () => {
      dialog.close()
      if (compact.matches) dialog.showModal()
      else dialog.show()
      heading.current?.focus({ preventScroll: true })
    }
    let escaped = false
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        escaped = true
        close()
      }
    }
    display()
    compact.addEventListener('change', display)
    window.addEventListener('keydown', escape)
    return () => {
      compact.removeEventListener('change', display)
      window.removeEventListener('keydown', escape)
      const restore = escaped || dialog.contains(document.activeElement)
      dialog.close()
      if (restore) queueMicrotask(() => {
        if (document.querySelector('#event-inspector')) return
        if (opener?.isConnected) opener.focus({ preventScroll: true })
        else fallback?.focus()
      })
    }
  }, [source.id, close])

  useLayoutEffect(() => {
    heading.current?.focus({ preventScroll: true })
    if (panel.current) panel.current.scrollTop = 0
  }, [attempt])

  return <dialog id="event-inspector" aria-labelledby="inspector-heading" ref={panel}
    onCancel={close} onClick={event => {
      if (event.target === event.currentTarget) close()
    }}>
    <div className="inspector-content">
      <div className="inspector-heading">
        <h2 id="inspector-heading" ref={heading} tabIndex={-1}>
          {attempt === null ? 'Node instance' : 'Attempt'}
        </h2>
        <button type="button" aria-label="Close details" onClick={close}>×</button>
      </div>
      <code className="inspected-id">{attempt ?? node}</code>
      {attempt !== null && node !== null && <button type="button" className="relation"
        aria-disabled={busy} onClick={() => { if (!busy) choose(null) }}>← Node instance<code>{node}</code></button>}
      {attempt !== null && source.attempt_id !== attempt && <>
        <h3>Selected event</h3>
        <strong><EventKind event={source} /></strong>
        <code>{source.id}</code>
        <Actor event={source} />
      </>}
      <h3>Events on this page</h3>
      <ol aria-label="Related events" role="list">
        {related.map(event => <li key={event.id}>
          <strong><EventKind event={event} /></strong>
          {source.id === event.id && <span className="source-marker">Selected</span>}
          <HistoryTime timestamp={event.at} />
          <code>{event.id}</code>
          <Actor event={event} />
        </li>)}
      </ol>
      {attempt === null && attempts.size > 0 && <>
        <h3>Attempts on this page</h3>
        {Array.from(attempts, id => <button key={id} type="button" className="relation"
          aria-disabled={busy} onClick={() => { if (!busy) choose(id) }}>Inspect attempt →<code>{id}</code></button>)}
      </>}
      {children}
    </div>
  </dialog>
}

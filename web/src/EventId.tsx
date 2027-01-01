import { useLayoutEffect, useRef, useState } from 'react'
import Icon from './Icon'
import { shortId } from './identifiers'
import './eventId.css'

function Abbreviation({ id, peers }: { id: string; peers: string[] }) {
  const [prefix, suffix] = shortId(id, peers).split('…')
  if (!prefix || !suffix) return id
  return <span title={id}>
    {prefix}<span className="visually-hidden">{id.slice(prefix.length, -suffix.length)}</span><span>{suffix}</span>
  </span>
}

function CopyEventId({ id }: { id: string }) {
  const [status, setStatus] = useState<'idle' | 'copying' | 'copied' | 'manual'>('idle')
  const value = useRef<HTMLSpanElement>(null)
  const button = useRef<HTMLButtonElement>(null)

  useLayoutEffect(() => {
    if (status === 'manual' && value.current && document.activeElement === button.current) {
      window.getSelection()?.selectAllChildren(value.current)
    }
  }, [status])

  async function copy() {
    if (status === 'copying') return
    setStatus('copying')
    try {
      await navigator.clipboard.writeText(id)
      setStatus('copied')
    } catch {
      setStatus('manual')
    }
  }

  return <>
    <span ref={value} className="event-id-value">{id}</span>
    <button type="button" ref={button} title="Copy event ID" aria-label={'Copy event ID ' + id}
      aria-disabled={status === 'copying'} onClick={() => { void copy() }}>
      <Icon name={status === 'copied' ? 'check' : 'copy'} size={14} />
    </button>
    <span aria-live="polite" aria-atomic="true">
      {status === 'copied' && 'Copied'}
      {status === 'manual' && 'Copy the full event ID manually.'}
    </span>
  </>
}

export default function EventId({ id, peers }: { id: string; peers: string[] }) {
  const [expanded, setExpanded] = useState(false)
  const toggle = expanded ? 'Collapse event ID' : 'Show full event ID'
  return <code className="event-id">
    <button type="button" aria-label={toggle + ' ' + id} title={toggle} aria-expanded={expanded}
      onClick={() => { setExpanded(!expanded) }}>
      <Icon name={expanded ? 'down' : 'right'} size={14} />
      {!expanded && <Abbreviation id={id} peers={peers} />}
    </button>
    {expanded && <CopyEventId id={id} />}
  </code>
}

import Icon from './Icon'
import { useLayoutEffect, useRef, useState } from 'react'
import { restoreFocus } from './runNavigation'
import { validRunEventsScope } from './api/runEvents'

type Props = {
  namespace: string
  run?: string
  busy: boolean
  visit: (run: string, offset: number) => boolean
}

export default function RunDestination({ namespace, run, busy, visit }: Props) {
  const [editing, setEditing] = useState(false)
  const opener = useRef<HTMLButtonElement>(null)
  const offset = useRef(0)

  if (!editing) return <button type="button" className="open-run" ref={opener}
    aria-disabled={busy} onClick={() => {
      if (busy) return
      offset.current = window.scrollY
      setEditing(true)
    }}><Icon name="search" />Open run by ID</button>

  return <RunIdForm namespace={namespace} run={run} busy={busy} submitRun={id => visit(id, offset.current)}
    cancel={() => {
      setEditing(false)
      queueMicrotask(() => { restoreFocus(opener.current) })
    }} />
}

type FormProps = {
  namespace: string
  run?: string
  busy?: boolean
  submitRun: (run: string) => boolean
  cancel: () => void
}

export function RunIdForm({ namespace, run, busy, submitRun, cancel }: FormProps) {
  const [error, setError] = useState('')
  const input = useRef<HTMLTextAreaElement>(null)

  useLayoutEffect(() => { input.current?.focus() }, [])

  useLayoutEffect(() => {
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing) return
      event.preventDefault()
      event.stopPropagation()
      cancel()
    }
    window.addEventListener('keydown', escape, true)
    return () => { window.removeEventListener('keydown', escape, true) }
  }, [cancel])

  function submit() {
    const value = input.current?.value
    if (busy || value === undefined) return
    if (!validRunEventsScope(namespace, value)) {
      setError('Enter the full run ID, starting with run_ and followed by 26 characters.')
    } else if (value === run) {
      setError('This run is already open. Enter another run ID.')
    } else if (submitRun(value)) {
      return
    } else {
      setError('Could not open this run. Try again or cancel.')
    }
    input.current?.focus()
  }

  return <form className="run-destination" autoComplete="off" aria-label="Open run by ID"
    onSubmit={event => { event.preventDefault(); submit() }}>
    <label htmlFor="destination-id">Run ID in <code>{namespace}</code></label>
    <textarea id="destination-id" ref={input} rows={1} wrap="off" spellCheck={false}
      autoCapitalize="none" autoComplete="off" enterKeyHint="go" aria-invalid={!!error}
      aria-describedby={error ? 'destination-error' : undefined}
      onChange={() => { setError('') }}
      onKeyDown={event => {
        if (event.key !== 'Enter' || event.nativeEvent.isComposing) return
        event.preventDefault()
        submit()
      }} />
    <div>
      <button type="submit" className="primary" aria-disabled={busy}>Open run</button>
      <button type="button" onClick={cancel}>Cancel</button>
    </div>
    <p id="destination-error" role="alert">{error}</p>
  </form>
}

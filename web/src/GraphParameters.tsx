import Icon from './Icon'
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import type { LaunchableGraphDetails } from './api/generated/run-events'
import { isRecord, validJsonUnicode } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'
import { restoreFocus } from './runNavigation'

export type Draft = Map<string | null, string>
type Field = { name: string; required: boolean; type: string; description: string }
type Props = {
  details: LaunchableGraphDetails
  draft: Draft
  change: (draft: Draft) => void
  submit: (body: string) => void
  locked: boolean
  pending: boolean
  failure?: { field?: string; alert: ReactNode }
  canStart: boolean
  switchVersion?: { number: number; open: (button: HTMLButtonElement) => void }
}

const maximum = 4 * 1024 * 1024

function fields(schema: Record<string, unknown>): Field[] {
  const properties = isRecord(schema.properties) ? schema.properties : {}
  const required = new Set(Array.isArray(schema.required)
    ? schema.required.filter((name: unknown): name is string => typeof name === 'string') : [])
  const names = new Set([...required, ...Object.keys(properties)])
  if (names.size > 32) return []
  return Array.from(names, name => {
    const entry = properties[name]
    const property = isRecord(entry) ? entry : {}
    return {
      name, required: required.has(name),
      type: typeof property.type === 'string' ? property.type : 'JSON',
      description: typeof property.description === 'string' ? property.description : '',
    }
  })
}

function valid(text: string, object = false) {
  try {
    if (text.length > maximum || !boundedJsonStructure(text)) return false
    const value: unknown = JSON.parse(text)
    return (!object || isRecord(value)) && validJsonUnicode(value)
  } catch (error) {
    if (error instanceof SyntaxError) return false
    throw error
  }
}

function jsonError(text: string, fallback: string) {
  let quoted = false
  for (let index = 0; index < text.length; index++) {
    const character = text[index]
    if (quoted && text.charCodeAt(index) < 32) {
      return 'Escape control characters inside JSON strings. Use \\n for line breaks and \\t for tabs.'
    }
    if (character === '"') quoted = !quoted
    else if (quoted && character === '\\' && text.charCodeAt(index + 1) >= 32) index++
  }
  return fallback
}

export default function GraphParameters({ details, draft, change, submit, locked, pending, failure, canStart, switchVersion }: Props) {
  const [error, setError] = useState<{ name: string | null; message: string } | null>(null)
  const form = useRef<HTMLFormElement>(null)
  const schema = details.params_schema
  const inputs = fields(schema)
  const rejected = inputs.find(field => field.name === failure?.field)?.name
  const invalid = error ? error.name : rejected
  const extra = !inputs.length || schema.additionalProperties !== false

  useLayoutEffect(() => {
    if (!error) return
    form.current?.querySelector('#input-error')?.scrollIntoView({ block: 'nearest' })
    if (form.current) restoreFocus(form.current.querySelector('[aria-invalid="true"], #input-error'))
  }, [error])

  function send() {
    if (locked || !canStart) return
    const entries = []
    for (const field of inputs) {
      const text = draft.get(field.name) ?? ''
      if (!text.trim() && !field.required) continue
      if (!valid(text)) {
        setError({ name: field.name, message: jsonError(text, 'Enter a JSON value for this parameter. Put strings in double quotes.') })
        return
      }
      entries.push(`${JSON.stringify(field.name)}:${text}`)
    }
    const other = draft.get(null)?.trim()
    if (other) {
      if (!valid(other, true)) {
        setError({ name: null, message: jsonError(other, 'Enter one JSON object with unique keys. Use \\n for line breaks.') + ' For example, {"key": "value"}' })
        return
      }
      const contents = other.slice(1, -1).trim()
      if (contents) entries.push(contents)
    }
    const params = `{${entries.join(',')}}`
    const body = `{"graph_version":"${details.graph_version_id}","params":${params}}`
    if (new TextEncoder().encode(body).length > maximum) {
      setError({ name: null, message: 'Reduce the request to 4 MiB or less.' })
    } else if (!valid(params, true)) {
      setError({ name: null, message: 'Supply each parameter only once.' })
    } else {
      setError(null)
      submit(body)
    }
  }

  function editor(name: string | null, index: number, rows: number, placeholder: string, required = false) {
    const description = inputs[index]?.description ? 'description-' + String(index) : 'parameter-help'
    const id = `parameter-${String(index)}`
    return <><textarea id={id} data-focus={id} value={draft.get(name) ?? ''} rows={rows}
      autoCapitalize="none" autoComplete="off" spellCheck={false} aria-required={required}
      placeholder={placeholder} readOnly={locked} aria-invalid={invalid === name}
      aria-describedby={invalid === name ? description + ' input-error' : description}
      onChange={event => {
        const updated = new Map(draft).set(name, event.currentTarget.value)
        let size = 0
        for (const text of updated.values()) size += text.length
        if (size > maximum) {
          setError({ name, message: 'Input too large. The last edit was discarded. Reduce the request to 4 MiB or less.' })
          return
        }
        setError(null)
        change(updated)
      }} />
      {invalid === name && (error ? <p id="input-error" role="alert">{error.message}</p> : failure?.alert)}
    </>
  }

  return <form ref={form} className="graph-parameters" autoComplete="off" aria-label="Run parameters"
    onSubmit={event => { event.preventDefault(); send() }}>
    <h3>Run parameters</h3>
    <span className="pinned-version">Pinned version · v{details.number}</span>
    {switchVersion && <div className="version-change" role="status">
      <strong>v{switchVersion.number} is now the default. This form stays pinned to v{details.number}.</strong>
      <button type="button" disabled={pending} data-focus="switch-version"
        onClick={event => { switchVersion.open(event.currentTarget) }}>Switch to v{switchVersion.number}</button>
    </div>}
    {canStart && <p id="parameter-help">Use JSON values. Kora checks the inputs when you start the run.</p>}
    {inputs.map(({ name, type, description, required }, index) =>
      <div key={name} className="parameter">
        <label htmlFor={`parameter-${String(index)}`}>
          <code><bdi>{name || '""'}</bdi></code>
          <span>{type}</span><strong>{required ? 'Required' : 'Optional'}</strong>
        </label>
        {description && <p id={'description-' + String(index)}><bdi>{description}</bdi></p>}
        {canStart && editor(name, index, type === 'array' || type === 'object' ? 6 : 2,
          type === 'array' ? '[…]' : type === 'string' ? '"…"' : type === 'object' ? '{…}' : '', required)}
      </div>)}
    {canStart && extra && <div className="parameter">
      <label htmlFor={`parameter-${String(inputs.length)}`}>
        {inputs.length ? 'Additional parameters (optional)' : 'Parameters as a JSON object'}
      </label>
      {editor(null, inputs.length, inputs.length ? 2 : 7, '{}')}
    </div>}
    {error?.name === null && !extra && <p id="input-error" tabIndex={-1} role="alert">{error.message}</p>}
    {!error && rejected === undefined && failure?.alert}
    {canStart && <button type="submit" className="primary" data-focus="start" aria-disabled={locked} hidden={locked && !pending}><Icon name="play" />Start run{switchVersion && ` on v${String(details.number)}`}</button>}
  </form>
}

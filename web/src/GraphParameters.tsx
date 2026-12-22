import Icon from './Icon'
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import type { LaunchableGraphDetails } from './api/generated/run-events'
import { isRecord, validJsonUnicode } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'
import { restoreFocus } from './runNavigation'

export type Draft = Map<string | null, string>
type FieldErrors = Map<string | null, string>
type Field = { name: string; required: boolean; type: string; description: string; rules: Record<string, unknown> }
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
      name, required: required.has(name), rules: property,
      type: typeof property.type === 'string' ? property.type : 'JSON',
      description: typeof property.description === 'string' ? property.description : '',
    }
  })
}

function parse(text: string): unknown {
  try {
    if (text.length > maximum || !boundedJsonStructure(text)) return undefined
    const value: unknown = JSON.parse(text)
    return validJsonUnicode(value) ? value : undefined
  } catch (error) {
    if (error instanceof SyntaxError) return undefined
    throw error
  }
}

function sameValue(value: unknown, option: unknown): boolean {
  if (Array.isArray(option)) {
    return Array.isArray(value) && option.length === value.length && option.every((item: unknown, i) => sameValue(value[i], item))
  }
  if (isRecord(option)) {
    return isRecord(value) && Object.keys(option).length === Object.keys(value).length
      && Object.entries(option).every(([key, item]) => Object.hasOwn(value, key) && sameValue(value[key], item))
  }
  return value === option
}

function fieldError({ type, rules }: Field, text: string) {
  const value = parse(text)
  if (type === 'integer' && (typeof value !== 'number' || (!Number.isInteger(value) && !/^-?[0-9]+$/u.test(text.trim())))) {
    return 'Enter an integer.'
  }
  if (type === 'number' && typeof value !== 'number') return 'Enter a number.'
  if (type === 'boolean' && typeof value !== 'boolean') return 'Enter true or false.'
  if (type === 'null' && value !== null) return 'Enter null.'
  if (type === 'string' && typeof value !== 'string') return jsonError(text, 'Enter a string in double quotes.')
  if (type === 'array' && !Array.isArray(value)) return jsonError(text, 'Enter a JSON array in square brackets.')
  if (type === 'object' && !isRecord(value)) return jsonError(text, 'Enter a JSON object with unique keys.')
  if (value === undefined) return jsonError(text, 'Enter a JSON value for this parameter. Put strings in double quotes.')
  if (typeof value === 'string' && (typeof rules.minLength === 'number' || typeof rules.maxLength === 'number')) {
    const length = Array.from(value).length
    if (typeof rules.minLength === 'number' && length < rules.minLength) return 'Minimum length is ' + String(rules.minLength) + '.'
    if (typeof rules.maxLength === 'number' && length > rules.maxLength) return 'Maximum length is ' + String(rules.maxLength) + '.'
  }
  if (typeof value === 'number') {
    if (typeof rules.minimum === 'number' && Number.isFinite(rules.minimum) && value < rules.minimum) return 'Enter at least ' + String(rules.minimum) + '.'
    if (typeof rules.maximum === 'number' && Number.isFinite(rules.maximum) && value > rules.maximum) return 'Enter at most ' + String(rules.maximum) + '.'
  }
  if (Array.isArray(rules.enum) && !rules.enum.some((option: unknown) => sameValue(value, option))) {
    return 'Use one of the allowed values in the published schema.'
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
  const [errors, setErrors] = useState<FieldErrors>(new Map())
  const focusError = useRef(false)
  const form = useRef<HTMLFormElement>(null)
  const schema = details.params_schema
  const inputs = fields(schema)
  const rejected = inputs.find(field => field.name === failure?.field)?.name
  const multiple = errors.size > 1
  const extra = !inputs.length || schema.additionalProperties !== false

  useLayoutEffect(() => {
    if (!focusError.current) return
    focusError.current = false
    form.current?.querySelector('.parameter-summary')?.scrollIntoView({ block: 'start' })
    form.current?.querySelector('.parameter-error, #input-error')?.scrollIntoView({ block: 'nearest' })
    if (form.current) restoreFocus(form.current.querySelector('[aria-invalid="true"], #input-error'))
  }, [errors])

  function send() {
    if (locked || !canStart) return
    const issues: FieldErrors = new Map()
    const entries = []
    for (const field of inputs) {
      const text = draft.get(field.name) ?? ''
      if (!text.trim() && !field.required) continue
      const error = fieldError(field, text)
      if (error) issues.set(field.name, error)
      else entries.push(JSON.stringify(field.name) + ':' + text)
    }
    const other = draft.get(null)?.trim()
    if (other) {
      if (!isRecord(parse(other))) {
        issues.set(null, jsonError(other, 'Enter one JSON object with unique keys. Use \\n for line breaks.') + ' For example, {"key": "value"}')
      } else {
        const contents = other.slice(1, -1).trim()
        if (contents) entries.push(contents)
      }
    }
    const params = `{${entries.join(',')}}`
    const body = `{"graph_version":"${details.graph_version_id}","params":${params}}`
    if (new TextEncoder().encode(body).length > maximum) {
      issues.set(null, 'Reduce the request to 4 MiB or less.')
    } else if (!issues.has(null) && !isRecord(parse(params))) {
      issues.set(null, 'Supply each parameter only once.')
    }
    focusError.current = issues.size > 0
    setErrors(issues)
    if (!issues.size) submit(body)
  }

  function editor(name: string | null, index: number, rows: number, placeholder: string, required = false) {
    const description = inputs[index]?.description ? 'description-' + String(index) : 'parameter-help'
    const id = `parameter-${String(index)}`
    const error = errors.get(name)
    const invalid = !!error || (!errors.size && rejected === name)
    const errorId = multiple ? id + '-error' : 'input-error'
    return <><textarea id={id} data-focus={id} value={draft.get(name) ?? ''} rows={rows}
      autoCapitalize="none" autoComplete="off" spellCheck={false} aria-required={required}
      placeholder={placeholder} readOnly={locked} aria-invalid={invalid}
      aria-describedby={invalid ? description + ' ' + errorId : description}
      onChange={event => {
        const updated = new Map(draft).set(name, event.currentTarget.value)
        let size = 0
        for (const text of updated.values()) size += text.length
        if (size > maximum) {
          setErrors(new Map(errors).set(name, 'Input too large. The last edit was discarded. Reduce the request to 4 MiB or less.'))
          return
        }
        if (errors.size) {
          const remaining = new Map(errors)
          remaining.delete(name)
          if (!extra) remaining.delete(null)
          setErrors(remaining)
        }
        change(updated)
      }} />
      {invalid && (error ? <p className="parameter-error" id={errorId} role={multiple ? undefined : 'alert'}>{error}</p> : failure?.alert)}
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
    {multiple && <p className="parameter-summary" role="alert">Check {errors.size} fields before starting the run.</p>}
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
    {errors.has(null) && !extra && <p id="input-error" tabIndex={-1} role="alert">{errors.get(null)}</p>}
    {!errors.size && rejected === undefined && failure?.alert}
    {canStart && <button type="submit" className="primary" data-focus="start" aria-disabled={locked} hidden={locked && !pending}><Icon name="play" />Start run{switchVersion && ` on v${String(details.number)}`}</button>}
  </form>
}

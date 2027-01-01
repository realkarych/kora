import Icon from './Icon'
import { useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import type { LaunchableGraphDetails } from './api/generated/run-events'
import { exactInteger } from './api/graphs'
import { isRecord, validJsonUnicode } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'
import { restoreFocus } from './runNavigation'

export type Draft = Map<string | null, string>
type FieldErrors = Map<string | null, string>
type Field = { name: string; required: boolean; types: string[]; description: string; rules: Record<string, unknown> }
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
const duplicate = 'Supply each parameter only once.'
const oversized = 'Reduce the request to 4 MiB or less.'
const typeHints = new Map([
  ['integer', 'an integer'], ['number', 'a number'], ['boolean', 'true or false'], ['null', 'null'],
  ['string', 'a string in double quotes'], ['array', 'a JSON array in square brackets'], ['object', 'a JSON object with unique keys'],
])

function fields(schema: Record<string, unknown>): Field[] {
  const properties = isRecord(schema.properties) ? schema.properties : {}
  const required = new Set(Array.isArray(schema.required)
    ? schema.required.filter((name: unknown): name is string => typeof name === 'string') : [])
  const names = new Set([...required, ...Object.keys(properties)])
  if (names.size > 32) return []
  return Array.from(names, name => {
    const entry = properties[name]
    const property = isRecord(entry) ? entry : {}
    const declared: unknown[] = Array.isArray(property.type) ? property.type : [property.type]
    return {
      name, required: required.has(name), rules: property,
      types: declared.filter((type): type is string => typeof type === 'string' && typeHints.has(type)),
      description: typeof property.description === 'string' ? property.description : '',
    }
  })
}

function parse(text: string): unknown {
  try {
    if (text.length > maximum || !boundedJsonStructure(text)) return undefined
    const value: unknown = JSON.parse(text, exactInteger)
    return validJsonUnicode(value) ? value : undefined
  } catch (error) {
    if (error instanceof SyntaxError) return undefined
    throw error
  }
}

function numeric(value: unknown): value is number | bigint {
  return typeof value === 'number' || typeof value === 'bigint'
}

function compareNumbers(left: number | bigint, right: number | bigint) {
  if (typeof left !== typeof right && Number(left) === Number(right)) return 0
  return left < right ? -1 : left > right ? 1 : 0
}

function sameValue(value: unknown, option: unknown): boolean {
  if (numeric(value) && numeric(option)) return compareNumbers(value, option) === 0
  if (Array.isArray(option)) {
    return Array.isArray(value) && option.length === value.length && option.every((item: unknown, i) => sameValue(value[i], item))
  }
  if (isRecord(option)) {
    return isRecord(value) && Object.keys(option).length === Object.keys(value).length
      && Object.entries(option).every(([key, item]) => Object.hasOwn(value, key) && sameValue(value[key], item))
  }
  return value === option
}

function matchesType(type: string, value: unknown) {
  if (type === 'integer') return typeof value === 'bigint' || Number.isInteger(value)
  if (type === 'number') return numeric(value)
  if (type === 'array') return Array.isArray(value)
  if (type === 'object') return isRecord(value)
  if (type === 'null') return value === null
  return typeof value === type
}

function enumError(options: unknown[]) {
  const fallback = 'Use one of the allowed values in the published schema.'
  if (!options.length || options.length > 8) return fallback
  const values: string[] = []
  for (const option of options) {
    if (typeof option === 'string') {
      if (option.length > 120 || /[\p{Bidi_Control}\p{Zl}\p{Zp}]/u.test(option)) return fallback
      values.push(JSON.stringify(option))
    } else if (option === null || typeof option === 'boolean' || typeof option === 'bigint' || Number.isFinite(option)) {
      values.push(String(option))
    } else return fallback
  }
  const choices = values.join(values.length === 2 ? ' or ' : ', ')
  if (choices.length > 120) return fallback
  if (values.length === 1) return 'Use ' + choices + '.'
  return (values.length === 2 ? 'Choose ' : 'Choose one of ') + choices + '.'
}

function fieldError({ types, rules }: Field, value: unknown, text: string) {
  if (types.length && !types.some(type => matchesType(type, value))) {
    const hint = 'Enter ' + types.map(type => typeHints.get(type)).join(' or ') + '.'
    return types.some(type => type === 'string' || type === 'array' || type === 'object') ? jsonError(text, hint) : hint
  }
  if (value === undefined) return jsonError(text, 'Enter a JSON value for this parameter. Put strings in double quotes.')
  if (typeof value === 'string' && (typeof rules.minLength === 'number' || typeof rules.maxLength === 'number')) {
    const length = Array.from(value).length
    if (typeof rules.minLength === 'number' && length < rules.minLength) return 'Minimum length is ' + String(rules.minLength) + '.'
    if (typeof rules.maxLength === 'number' && length > rules.maxLength) return 'Maximum length is ' + String(rules.maxLength) + '.'
  }
  if (numeric(value)) {
    const { minimum, maximum } = rules
    if (numeric(minimum) && compareNumbers(value, minimum) < 0) return 'Enter at least ' + String(minimum) + '.'
    if (numeric(maximum) && compareNumbers(value, maximum) > 0) return 'Enter at most ' + String(maximum) + '.'
  }
  if (Array.isArray(rules.enum) && !rules.enum.some((option: unknown) => sameValue(value, option))) {
    return enumError(rules.enum)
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

type QuoteProps = { id: string; name: string; value: string; quote: () => void }

function QuoteString({ id, name, value, quote }: QuoteProps) {
  const available = useMemo(() => {
    const trimmed = value.trim()
    if (!trimmed || !validJsonUnicode(value)) return false
    return !trimmed.startsWith('"') || !trimmed.endsWith('"') || typeof parse(value) !== 'string'
  }, [value])

  if (!available) return null
  return <button type="button" className="parameter-quote" data-focus={'quote-' + id}
    aria-label={name ? 'Quote as JSON string for ' + name : 'Quote as JSON string'}
    onClick={quote}>Quote as JSON string</button>
}

function errorsAfterEdit(errors: FieldErrors, name: string | null, updated: Draft, inputs: Field[]) {
  const remaining = new Map(errors)
  remaining.delete(name)
  if (remaining.get(null) === oversized) remaining.delete(null)
  const checkAdditional = (name === null && remaining.size > 0) || errors.get(null) === duplicate
  if (!checkAdditional) return remaining

  const additional = parse(updated.get(null) ?? '')
  remaining.delete(null)
  if (!isRecord(additional)) return remaining
  for (const field of inputs) {
    if (!Object.hasOwn(additional, field.name)) continue
    if (!updated.get(field.name)?.trim()) remaining.delete(field.name)
    else if (errors.get(null) === duplicate) remaining.set(null, duplicate)
  }
  return remaining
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
    const other = draft.get(null)?.trim()
    const additional = other ? parse(other) : {}
    for (const field of inputs) {
      const text = draft.get(field.name) ?? ''
      const supplied = isRecord(additional) && Object.hasOwn(additional, field.name)
      if (text.trim()) {
        const error = fieldError(field, parse(text), text)
        if (error) issues.set(field.name, error)
        else entries.push(JSON.stringify(field.name) + ':' + text)
        if (supplied) issues.set(null, duplicate)
      } else if (supplied) {
        const error = fieldError(field, additional[field.name], '')
        if (error && !issues.has(null)) issues.set(null, error)
      } else if (field.required) {
        issues.set(field.name, fieldError(field, undefined, text) ?? 'Enter a value.')
      }
    }
    if (other) {
      if (!isRecord(additional)) {
        issues.set(null, jsonError(other, 'Enter one JSON object with unique keys. Use \\n for line breaks.') + ' For example, {"key": "value"}')
      } else {
        const contents = other.slice(1, -1).trim()
        if (contents) entries.push(contents)
      }
    }
    const params = `{${entries.join(',')}}`
    const body = `{"graph_version":"${details.graph_version_id}","params":${params}}`
    if (new TextEncoder().encode(body).length > maximum) {
      issues.set(null, oversized)
    } else if (!issues.has(null) && !isRecord(parse(params))) {
      issues.set(null, duplicate)
    }
    focusError.current = issues.size > 0
    setErrors(issues)
    if (!issues.size) submit(body)
  }

  function updateDraft(name: string | null, next: string) {
    const updated = new Map(draft).set(name, next)
    let size = 0
    for (const text of updated.values()) size += text.length
    if (size > maximum) {
      setErrors(new Map(errors).set(name, 'Input too large. The last edit was discarded. Reduce the request to 4 MiB or less.'))
      return
    }
    if (errors.size) setErrors(errorsAfterEdit(errors, name, updated, inputs))
    change(updated)
  }

  function editor(name: string | null, index: number, rows: number, placeholder: string, required = false) {
    const field = inputs[index]
    const description = field?.description ? 'description-' + String(index) : 'parameter-help'
    const id = `parameter-${String(index)}`
    const value = draft.get(name) ?? ''
    const error = errors.get(name)
    const invalid = !!error || (!errors.size && rejected === name)
    const errorId = multiple ? id + '-error' : 'input-error'
    const quotable = !locked && field && field.types.length === 1 && field.types[0] === 'string'
      && !Array.isArray(field.rules.enum) && !Object.hasOwn(field.rules, 'const')
    return <><textarea id={id} data-focus={id} value={value} rows={rows}
      autoCapitalize="none" autoComplete="off" spellCheck={false} aria-required={required}
      placeholder={placeholder} readOnly={locked} aria-invalid={invalid}
      aria-describedby={invalid ? description + ' ' + errorId : description}
      onChange={event => { updateDraft(name, event.currentTarget.value) }} />
      {invalid && (error ? <p className="parameter-error" id={errorId} role={multiple ? undefined : 'alert'}>{error}</p> : failure?.alert)}
      {quotable && <QuoteString id={id} name={field.name} value={value} quote={() => {
        updateDraft(name, JSON.stringify(value))
        restoreFocus(form.current?.querySelector<HTMLElement>('#' + id) ?? null)
      }} />}
    </>
  }

  return <form ref={form} className="graph-parameters" autoComplete="off" aria-label="Run parameters"
    onSubmit={event => { event.preventDefault(); send() }}>
    <h3>Run parameters</h3>
    {switchVersion && <div className="version-change" role="status">
      <strong>v{switchVersion.number} is now the default. This form stays pinned to v{details.number}.</strong>
      <button type="button" disabled={pending} data-focus="switch-version"
        onClick={event => { switchVersion.open(event.currentTarget) }}>Switch to v{switchVersion.number}</button>
    </div>}
    {canStart && <p id="parameter-help">Use JSON values. Kora checks the inputs when you start the run.</p>}
    {multiple && <p className="parameter-summary" role="alert">Check {errors.size} fields before starting the run.</p>}
    {inputs.map(({ name, types, description, required }, index) =>
      <div key={name} className="parameter">
        <label htmlFor={`parameter-${String(index)}`}>
          <code><bdi>{name || '""'}</bdi></code>
          <span>{types.join(' or ') || 'JSON'}</span><strong>{required ? 'Required' : 'Optional'}</strong>
        </label>
        {description && <p id={'description-' + String(index)}><bdi>{description}</bdi></p>}
        {canStart && editor(name, index, types.includes('array') || types.includes('object') ? 6 : 2,
          types.includes('array') ? '[…]' : types.includes('string') ? '"…"' : types.includes('object') ? '{…}' : '', required)}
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

import type { Detail } from './api/artifacts'
import { isRecord } from './api/runEvents'
import './quoteEvidence.css'

function singleField(record: Record<string, unknown>, first: string, second: string) {
  const present = Object.hasOwn(record, first)
  if (present === Object.hasOwn(record, second)) return null
  return present ? first : second
}

function whitespace(character: string) {
  const code = character.charCodeAt(0)
  return /[\p{White_Space}\uFEFF]/u.test(character) || (code >= 0x1c && code <= 0x1f)
}

function visible(text: string) {
  const hidden = /[\p{Cc}\p{Cf}\p{White_Space}\p{Default_Ignorable_Code_Point}]/gu
  return JSON.stringify(text).slice(1, -1).replace(hidden, character => {
    if (character === ' ') return character
    const code = (character.codePointAt(0) ?? 0).toString(16)
    return code.length > 4 ? '\\u{' + code + '}' : '\\u' + code.padStart(4, '0')
  })
}

function Excerpt({ source, quote, start }: { source: string; quote: string; start: number }) {
  const before = Array.from(source.slice(0, start))
  const match = Array.from(quote)
  const after = Array.from(source.slice(start + quote.length))
  const first = String(before.length + 1)
  const limit = 96
  const clipped = match.length > limit
  const range = match.length === 1 ? 'Character ' + first : 'Characters ' + first + ' to ' + String(before.length + match.length)
  const caption = range + (clipped ? '. Only the first ' + String(limit) + ' characters of the match are shown.' : '')
  return <>
    <p className="inspection-caption" aria-hidden="true">{caption}</p>
    <div className="quote-source" role="region" tabIndex={0} aria-label={'First exact match. ' + caption}>
      <bdi>{before.length > 36 && '…'}{visible(before.slice(-36).join(''))}
        <span className="visually-hidden" dir="ltr">Start of match. </span>
        <mark>{visible(match.slice(0, limit).join(''))}</mark>
        <span className="visually-hidden" dir="ltr">{clipped ? ' Rest of match hidden.' : ' End of match. '}</span>
        {!clipped && <>{visible(after.slice(0, 36).join(''))}{after.length > 36 && '…'}</>}
      </bdi>
    </div>
  </>
}

export function QuoteComparison({ item, json }: { item: Detail; json: string | null }) {
  if (json === null || item.type_name !== 'StructuredOutput' || item.payload_state !== 'present'
    || item.preview_redacted || item.preview_truncated || item.preview_source === null) return null
  if (item.output_name === 'report') {
    const validation: unknown = JSON.parse(item.validation_result)
    if (isRecord(validation) && validation.rule === 'quote_in_input.v1') return null
  }
  const params: unknown = JSON.parse(json)
  const output: unknown = JSON.parse(item.preview)
  if (!isRecord(params) || !isRecord(output)) return null
  const input = singleField(params, 'message', 'log')
  const field = singleField(output, 'quote', 'evidence')
  if (!input || !field || (input === 'message' && field === 'evidence')) return null
  const source = params[input]
  const quote = output[field]
  if (typeof source !== 'string' || typeof quote !== 'string' || Array.from(quote).every(whitespace)) return null

  const start = source.indexOf(quote)
  return <div className="quote-comparison">
    <p><strong>{start < 0 ? 'No exact match' : 'First exact match'}</strong> · <code>output.{field}</code> and <code>params.{input}</code></p>
    {start >= 0 && <Excerpt source={source} quote={quote} start={start} />}
    <p className="inspection-caption">This local text comparison cannot verify the answer.</p>
  </div>
}

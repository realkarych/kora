import type { Outline, Turn } from './api/attemptTrace'
import { HistoryTime } from './EventInspector'
import { formatElapsed } from './stepEvidence'
import { visible, type Evidence } from './traceEvidence'

function micros(timestamp: string) {
  const fraction = /\.(\d+)/u.exec(timestamp)?.[1] ?? ''
  return BigInt(Date.parse(timestamp.slice(0, 19) + 'Z')) * 1000n + BigInt(fraction.padEnd(6, '0'))
}

function interval(span: Outline['spans'][number]) {
  if (!span.started_at || !span.ended_at) return
  const start = micros(span.started_at)
  const end = micros(span.ended_at)
  if (end < start || (span.duration_ms !== null && (end - start) / 1000n !== BigInt(span.duration_ms))) return
  return { start, end }
}

function spanTime(us: bigint) {
  const fraction = String(us % 1000n).padStart(3, '0').replace(/0+$/u, '')
  const exact = String(us / 1000n) + (fraction && '.' + fraction) + ' ms'
  const short = us > 0n && us < 1000n ? String(us) + ' µs' : formatElapsed(Number(us) / 1000)
  return { short, exact }
}

function SpanTiming({ offset, duration }: { offset: bigint; duration: bigint }) {
  const start = spanTime(offset)
  const length = spanTime(duration)
  const values = (key: 'short' | 'exact') => <><span>Start +{start[key]}</span> <span>Duration {length[key]}</span></>
  if (start.short === start.exact && length.short === length.exact) return <p className="trace-timing">{values('exact')}</p>
  return <details className="trace-timing">
    <summary>{values('short')}</summary>
    <p>{values('exact')}</p>
  </details>
}

export function Waterfall({ spans }: Pick<Outline, 'spans'>) {
  if (!spans.length) return null
  const rows = spans.map(span => ({ span, time: interval(span) }))
  const known = rows.flatMap(row => row.time ?? [])
  const start = known.reduce((min, time) => time.start < min ? time.start : min, known[0]?.start ?? 0n)
  const end = known.reduce((max, time) => time.end > max ? time.end : max, start)
  const percentage = (delta: bigint) => String(100 * Number(delta) / Number(end - start)) + '%'
  return <>
    <h3>Timing</h3>
    <ol className="trace-list" role="list" aria-label="Attempt timing">
      {rows.map(({ span, time }) => <li key={span.span_id}>
        <div className="trace-row"><strong>{span.kind.replaceAll('_', ' ')}</strong>
          <span data-state={span.status}>{span.status}</span></div>
        <div>{visible(span.name)}</div>
        {time ? <>
          <SpanTiming offset={time.start - start} duration={time.end - time.start} />
          {time.end > time.start && <div className="trace-track" aria-hidden="true">
            <span style={{ marginInlineStart: percentage(time.start - start), width: percentage(time.end - time.start) }} />
          </div>}
        </> : <p>Unknown timing</p>}
      </li>)}
    </ol>
  </>
}

export function CaptureFlags({ masked, truncated }: Pick<Turn, 'masked' | 'truncated'>) {
  return <>
    {masked && <strong className="trace-flag">Masked</strong>}
    {truncated && <strong className="trace-flag">Truncated</strong>}
  </>
}

function exchanges(turns: Turn[]) {
  const calls = new Map<string, number>()
  const pairs = new Map<number, number>()
  for (const turn of turns) {
    if (turn.call_id === null) continue
    if (turn.kind === 'tool_call') {
      calls.set(turn.call_id, calls.has(turn.call_id) ? -1 : turn.seq)
    } else if (turn.kind === 'tool_result') {
      const call = calls.get(turn.call_id)
      calls.delete(turn.call_id)
      if (call !== undefined && call >= 0) {
        pairs.set(turn.seq, call)
        pairs.set(call, turn.seq)
      }
    }
  }
  return pairs
}

export function TurnList({ page }: { page: NonNullable<Evidence['turns']> }) {
  const pairs = exchanges(page.turns)
  return <>
    <h3>Turns</h3>
    <div className="trace-row" aria-live="polite">{page.turns.length} loaded · {page.availability}
      <CaptureFlags truncated={page.truncated} masked={false} />
    </div>
    <ol className="trace-list" role="list" aria-label="Recorded turns">
      {page.turns.map(turn => <li key={turn.seq} tabIndex={turn.text ? undefined : -1}>
        <div className="trace-row">
          <strong>Turn {turn.seq} · {turn.role}</strong>
          <span>{turn.kind.replaceAll('_', ' ')}</span>
          {turn.is_error && <strong data-state="error">Error</strong>}
          <CaptureFlags {...turn} />
        </div>
        {turn.timestamp && <HistoryTime timestamp={new Date(turn.timestamp).toISOString()} />}
        {turn.tool_name !== null && <div>Tool <code>{visible(turn.tool_name)}</code></div>}
        {turn.call_id !== null && <div>Call ID <code>{visible(turn.call_id)}</code>
          {pairs.has(turn.seq) && <> · {turn.kind === 'tool_call' ? 'Result' : 'Call'} in turn {pairs.get(turn.seq)}</>}</div>}
        {turn.text
          ? <pre role="region" aria-label={'Turn ' + String(turn.seq) + ' text'} tabIndex={0}>{visible(turn.text)}</pre>
          : <p>No text recorded.</p>}
      </li>)}
    </ol>
  </>
}

export function Comparison({ result }: { result: NonNullable<Evidence['comparison']> }) {
  if (!result.lines) return <p role="status">Comparison stopped at the edit or time limit. Read the original texts separately.</p>
  return <>
    <h3>Prompt (−) and candidate {result.index} (+)</h3>
    <pre className="trace-diff" role="region" tabIndex={0} aria-label="Line differences">
      {result.lines.length === 0 && 'Both texts are empty.'}
      {result.lines.map((line, index) => {
        const label = line.added ? 'Added' : line.removed ? 'Removed' : 'Unchanged'
        return <span key={index} role="group" aria-label={label} data-change={label}>
          <span aria-hidden="true">{line.added ? '+' : line.removed ? '-' : ' '}</span>
          <span>{visible(line.value)}{!line.value.endsWith('\n') && <em> (no final newline)</em>}</span>
        </span>
      })}
    </pre>
  </>
}

import { useLayoutEffect, useRef, useState } from 'react'
import { plainLabel, type Matrix } from './api/benchmark'
import type { Review } from './api/runReview'
import { HistoryTime } from './HistoryTime'
import RunState from './RunState'
import { formatElapsed } from './stepEvidence'

const axes = { cost: 'Cost USD', tokens: 'Tokens', latency: 'Latency (ms)' }
export type Axis = keyof typeof axes
type Score = Matrix['scores'][number]
const percent = (value: number) => (value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 }) + '%'
const price = (score: Score) => score.cost === null ? 'Unknown price' + (score.known === null ? '' : ' · Known USD ' + score.known) : 'USD ' + score.cost

function defaultAxis(scores: Score[]): Axis {
  const variants = scores.filter(score => score.id !== 'code')
  if (variants.some(score => score.cost !== null)) return 'cost'
  const tokens = variants.filter(score => score.tokens !== null).length
  if (variants.filter(score => score.latency !== null).length > tokens) return 'latency'
  return tokens ? 'tokens' : 'cost'
}

function preciseLatency(ms: number) {
  if (ms === 0) return '0 ms'
  if (ms >= 1) return ms.toFixed(3).replace(/\.?0+$/u, '') + ' ms'
  const fixed = ms.toFixed(6).replace(/\.?0+$/u, '')
  return fixed === '0' ? '<0.000001 ms' : fixed + ' ms'
}

function latency(ms: number) {
  if (ms > 0 && ms < 1) {
    if (ms < 0.0000005) return '<0.001 µs'
    const micros = Number((ms * 1000).toPrecision(4))
    return micros >= 1000 ? '1 ms' : micros.toFixed(3).replace(/\.?0+$/u, '') + ' µs'
  }
  return formatElapsed(ms < 1000 ? Number(ms.toPrecision(4)) : ms)
}

function axisValue(axis: Axis, raw: string | number | null) {
  if (raw === null) return 'Unknown ' + axes[axis]
  if (axis === 'latency') return preciseLatency(Number(raw))
  return String(raw) + ' ' + axes[axis]
}

function MeanLatency({ ms }: { ms: number }) {
  const short = latency(ms)
  const exact = preciseLatency(ms)
  return <>Mean latency <span className="benchmark-time">{short}</span>
    {short !== exact && <> <span className="benchmark-time">({exact})</span></>}</>
}

function delta(a: string | null, b: string | null) {
  if (a === null || b === null) return 'Cost difference unknown'
  function units(amount: string) {
    const [whole, fraction = ''] = amount.split('.')
    return BigInt(String(whole) + fraction.padEnd(10, '0'))
  }
  const change = units(b) - units(a)
  const digits = (change < 0n ? -change : change).toString().padStart(11, '0')
  const fraction = digits.slice(-10).replace(/0+$/u, '')
  return change === 0n ? 'Same cost' : 'USD ' + digits.slice(0, -10) + (fraction ? '.' + fraction : '') + (change < 0n ? ' less' : ' more')
}

function points(scores: Score[], axis: Axis, width: number) {
  const values = scores.map(score => score[axis]).filter(value => value !== null).map(Number)
  const maximum = values.length ? Math.max(...values) : null
  const missing = scores.length - values.length
  const gap = 26
  const preferred = Math.max(axis === 'cost' ? 104 : 72, missing * gap + 8, Math.round(width * 0.28))
  const available = width - 42 - values.length * gap
  const band = !missing ? 0 : values.length ? Math.min(available, preferred) : available
  const split = width - band
  const left = 54
  const right = split - 14
  let unknown = split + (band - (missing - 1) * gap) / 2
  const dots = scores.map((score, index) => {
    const raw = score[axis]
    const exact = raw === null ? unknown : left + (right - left) * (maximum ? Number(raw) / maximum : 0)
    if (raw === null) unknown += gap
    const y = 35 + 200 * (1 - score.quality)
    const onFrontier = axis === 'cost' && raw !== null && score.pareto
    return { score, x: exact, y, exact, mark: String.fromCharCode(65 + index), raw, onFrontier }
  })
  const ordered = dots.filter(dot => dot.raw !== null).sort((a, b) => a.exact - b.exact)
  for (const [i, dot] of ordered.entries()) {
    for (const prev of ordered.slice(0, i)) {
      if (Math.abs(prev.y - dot.y) < gap) dot.x = Math.max(dot.x, prev.x + gap)
    }
  }
  for (const [i, dot] of ordered.reverse().entries()) {
    dot.x = Math.min(dot.x, right)
    for (const next of ordered.slice(0, i)) {
      if (Math.abs(next.y - dot.y) < gap) dot.x = Math.min(dot.x, next.x - gap)
    }
  }
  return { dots, maximum, left, right, split, band }
}

type Props = { report: Matrix; axis?: Axis; setAxis?: (axis: Axis) => void }

export function UnscoredComparison({ report }: { report: Review['unscored'][number] | Matrix }) {
  const paired = 'reason' in report
  const title = paired ? 'Paired comparison' : 'Quality vs Cost'
  return <section className="workflow-view" aria-label={title + ' · ' + report.key} data-benchmark-key={report.key}>
    <div className="workflow-heading">
      <h2>{title}</h2>
      <RunState state={report.state} />
    </div>
    <p>{paired || report.mode === 'recorded' ? 'Recorded outputs · Model unverified · No live calls' : 'Live inference'}
      {' · '}0 of {report.trials} {paired ? 'checks' : 'trials'} completed</p>
    <p className="workflow-gap">{report.state === 'running' ? 'Refresh review to check progress.'
      : !paired ? 'No trial results to compare.'
      : report.reason === 'result_unavailable' ? 'Saved result unavailable. Check the recordings before comparing again.'
      : 'Stopped before the first pair was complete.'} Pass rates are unknown.</p>
    <p className="workflow-context">Benchmark <code><bdi>{report.key}</bdi></code> · Checker <code><bdi>{report.checker}</bdi></code>
      {!paired && report.at && <> · <HistoryTime timestamp={report.at} /></>}</p>
  </section>
}

export default function BenchmarkScatter(props: Props) {
  return props.report.completed === 0 ? <UnscoredComparison report={props.report} /> : <ScoredBenchmark {...props} />
}

function ScoredBenchmark({ report, axis: controlledAxis, setAxis }: Props) {
  const [localAxis, setLocalAxis] = useState<Axis>()
  const axis = controlledAxis ?? localAxis ?? defaultAxis(report.scores)
  const chooseAxis = setAxis ?? setLocalAxis
  const label = (score: Score) => score.id === 'code' ? plainLabel(report.checker) : score.id
  const plot = useRef<HTMLDivElement>(null)
  const [width, resize] = useState(670)
  useLayoutEffect(() => {
    const element = plot.current
    if (!element) return
    const measure = () => { resize(Math.max(250, element.clientWidth)) }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => { observer.disconnect() }
  }, [])
  const [selected, select] = useState(report.scores.find(score => score.id !== report.baseline && score.id !== 'code')?.id)
  const baseline = report.scores.find(score => score.id === report.baseline)
  const active = report.scores.find(score => score.id === selected) ?? report.scores.find(score => score.id !== report.baseline)
  if (!baseline || !active) return null
  const { dots, maximum, left, right, split, band } = points(report.scores, axis, width)
  const changes = report.rows.filter(row => row.id === active.id)
  const reference = report.rows.filter(row => row.id === baseline.id)
  const frontier = dots.filter(dot => dot.onFrontier).sort((a, b) => a.exact - b.exact)
  const limit = maximum?.toLocaleString(undefined, { maximumSignificantDigits: 5 }) ?? ''
  const showZero = maximum === 0 || (maximum !== null && right - left > limit.length * 8 + 8)
  return <section className="workflow-view benchmark" aria-label={'Quality vs Cost · ' + report.key} data-benchmark-key={report.key}>
    <div className="workflow-heading">
      <h2>Quality vs Cost</h2>
      <label>Horizontal axis<select value={axis} onChange={event => {
        const next = event.target.value
        if (next === 'tokens' || next === 'latency' || next === 'cost') chooseAxis(next)
      }}>{Object.entries(axes).map(([id, title]) => <option key={id} value={id}>{title}</option>)}</select></label>
    </div>
    <p className="workflow-context">{report.mode === 'live' ? 'Live inference' : 'Recorded outputs · Model unverified · No live calls'} · {report.state} · {report.completed} of {report.trials} trials</p>
    <p className="workflow-context">Checker <code>{report.checker}</code> · Benchmark <code>{report.key}</code>
      {report.at && <> · <HistoryTime timestamp={report.at} /></>}</p>
    {report.state !== 'finished' && <p className="workflow-gap">Partial results. Missing trials count toward the planned total.
      {report.state === 'running' ? ' Refresh review to check progress.' : ' Check incomplete pairs before comparing variants.'}</p>}
    <div className="benchmark-plot" ref={plot}>
      <svg viewBox={'0 0 ' + String(width) + ' 292'} role="group" aria-label={'Pass rate by ' + axes[axis]}>
        {band > 0 && <rect x={split} y="20" width={band} height="231" rx="6" fill="var(--surface)" />}
        <text x="2" y="15">Pass rate</text>
        {[0, 25, 50, 75, 100].map(tick => <g key={tick} transform={'translate(0 ' + String(235 - tick * 2) + ')'}>
          <line x1="40" x2={width} stroke="var(--line)" strokeDasharray={tick ? '3 4' : undefined} />
          <text x="38" y="4" textAnchor="end">{tick}%</text>
        </g>)}
        {showZero && <text x={left} y="265" textAnchor="middle">0</text>}
        {maximum !== null && maximum > 0 && <text x={right} y="265" textAnchor="end">
          {limit.length * 8 < right ? limit : maximum.toExponential(2)}</text>}
        <text x={maximum === null ? width / 2 : (left + right) / 2} y="286" textAnchor="middle">{axes[axis]}</text>
        {band > 0 && <text x={Math.min(width - 30, split + band / 2)} y="265" textAnchor="middle">
          {axis === 'cost' && band >= 96 ? 'Unknown price' : 'Unknown'}</text>}
        {frontier.length > 0 && <polyline points={frontier.map(dot => String(dot.exact) + ',' + String(dot.y)).join(' ')}
          stroke="var(--positive)" strokeWidth="2" fill="none" />}
        {dots.map(({ score, x, y, exact }) => x !== exact &&
          <line key={score.id} x1={x} x2={exact} y1={y} y2={y} stroke="var(--muted)" />)}
        {dots.map(({ score, x, y, raw, mark, onFrontier }) => <g key={score.id} role="button" tabIndex={0}
          aria-label={label(score) + ' · ' + percent(score.quality) + ' · ' + price(score)
            + (axis === 'cost' ? '' : ' · ' + axisValue(axis, raw))}
          aria-pressed={score.id === active.id} onClick={() => { select(score.id) }}
          onKeyDown={event => {
            if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); select(score.id) }
          }}>
          <title>{label(score) + ' · ' + percent(score.quality) + ' · ' + axisValue(axis, raw)}</title>
          <circle cx={x} cy={y} r="11" fill={onFrontier ? 'var(--positive)' : 'var(--accent)'} />
          <text x={x} y={y + 4} textAnchor="middle" className="benchmark-mark">{mark}</text>
          {(score.masked || score.incomplete > 0) && <text x={x + 7} y={y - 10} className="benchmark-warning">!</text>}
        </g>)}
      </svg>
    </div>
    <p className="workflow-context">Select a letter to compare with {label(baseline)}. {frontier.length > 0 && 'Green marks the Pareto frontier. '}! marks incomplete evidence or a masked defect.</p>
    <div className="benchmark-key">{dots.map(({ score, mark, onFrontier }) => <button key={score.id} type="button" aria-pressed={score.id === active.id}
      onClick={() => { select(score.id) }}>
      <strong>{mark} · {label(score)} · {percent(score.quality)}</strong>
      {score.version && <code>{score.version}</code>}
      {report.mode === 'live' && score.version && <span>{score.profile ? 'Configured profile · ' + score.profile : 'Profile unknown'}</span>}
      <span>Human minutes · {score.minutes ?? (score.id === 'code' ? 'Not collected for this baseline' : 'Unknown')}</span>
      <span>{price(score)} · {score.tokens ?? 'Unknown'} tokens · {score.latency === null ? 'Unknown latency'
        : <span className="benchmark-time" title={preciseLatency(score.latency)}>{latency(score.latency)}</span>}</span>
      {onFrontier && <span className="benchmark-frontier">Pareto frontier · USD</span>}
      {score.masked && <span className="workflow-blocked">Masked defect</span>}
      {score.incomplete > 0 && <span className="workflow-gap">Incomplete evidence · {score.incomplete}</span>}
    </button>)}</div>
    <div aria-live="polite">
      <h3>{active === baseline ? 'Baseline · ' + label(active) : label(active) + ' vs ' + label(baseline) + ' · ' + delta(baseline.cost, active.cost)}</h3>
      {active !== baseline && <p>{percent(baseline.quality)} → {percent(active.quality)} passed · {changes.filter(row => row.change === 'regressed').length} regressed · {changes.filter(row => row.change === 'fixed').length} fixed
        {changes.some(row => row.change === 'unpaired') && <> · {changes.filter(row => row.change === 'unpaired').length} unpaired</>}</p>}
      <p className="workflow-context">{active.version ?? label(active)} · First round {percent(active.first)} · Every round {percent(active.stable)}
        {active.latency !== null && <> · <MeanLatency ms={active.latency} /></>}</p>
    </div>
    {active === baseline ? <p>Select another variant to see changes against the baseline.</p> : <table className="workflow-matrix" aria-label="Case changes against baseline">
      <thead><tr><th scope="col">Case</th><th scope="col">{label(baseline)}</th><th scope="col">{label(active)}</th></tr></thead>
      <tbody>{changes.map(row => <tr key={row.name + '/' + String(row.repeat)} data-change={row.change}>
        <th scope="row">{row.name} · Round {row.repeat}</th>
        <td><span aria-hidden="true">{label(baseline)}</span>{reference.find(r => r.name === row.name && r.repeat === row.repeat)?.outcome ?? 'Unknown'}</td>
        <td><span aria-hidden="true">{label(active)}</span>{row.outcome}<strong>{row.change.replaceAll('_', ' ')}{row.masked && ' · Masked defect'}</strong></td>
      </tr>)}</tbody>
    </table>}
  </section>
}

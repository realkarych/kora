import { useState } from 'react'
import { plainLabel, type Matrix } from './api/benchmark'

const axes = { cost: 'Cost USD', tokens: 'Tokens', latency: 'Latency (ms)' }
type Axis = keyof typeof axes
type Score = Matrix['scores'][number]
const percent = (value: number) => (value * 100).toLocaleString(undefined, { maximumFractionDigits: 1 }) + '%'
const price = (score: Score) => score.cost === null ? 'Unknown price' + (score.known === null ? '' : ' · Known USD ' + score.known) : 'USD ' + score.cost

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

function points(scores: Score[], axis: Axis) {
  const maximum = Math.max(...scores.map(score => Number(score[axis])))
  const used: { x: number; y: number }[] = []
  const dots = scores.map((score, index) => {
    const raw = score[axis]
    const exact = raw === null ? 568 : 66 + 384 * Number(raw) / (maximum || 1)
    const y = 35 + 200 * (1 - score.quality)
    const x = [0, 1, -1, 2, -2, 3, -3, 4, 5, 6, -4, -5, -6].map(i => exact + 26 * i).find(next =>
      (raw === null ? next >= 490 && next <= 648 : next >= 55 && next <= 459)
      && used.every(point => Math.hypot(point.x - next, point.y - y) >= 25)) ?? exact
    used.push({ x, y })
    return { score, x, y, exact, mark: String.fromCharCode(65 + index), raw }
  })
  return { dots, maximum }
}

export default function BenchmarkScatter({ report }: { report: Matrix }) {
  const label = (score: Score) => score.id === 'code' ? plainLabel(report.checker) : score.id
  const [axis, setAxis] = useState<Axis>('cost')
  const [selected, select] = useState(report.scores.find(score => score.id !== report.baseline && score.id !== 'code')?.id)
  const baseline = report.scores.find(score => score.id === report.baseline)
  const active = report.scores.find(score => score.id === selected) ?? report.scores.find(score => score.id !== report.baseline)
  if (!baseline || !active) return null
  const { dots, maximum } = points(report.scores, axis)
  const changes = report.rows.filter(row => row.id === active.id)
  const reference = report.rows.filter(row => row.id === baseline.id)
  const frontier = dots.filter(dot => dot.score.pareto).sort((a, b) => a.exact - b.exact)
  return <section className="workflow-view benchmark" aria-label="Quality vs Cost">
    <div className="workflow-heading">
      <h2>Quality vs Cost</h2>
      <label>Horizontal axis<select value={axis} onChange={event => {
        const next = event.target.value
        if (next === 'tokens' || next === 'latency' || next === 'cost') setAxis(next)
      }}>{Object.entries(axes).map(([id, title]) => <option key={id} value={id}>{title}</option>)}</select></label>
    </div>
    <p className="workflow-context">{report.mode === 'live' ? 'Live inference' : 'Recorded outputs · Model unverified · No live calls'} · {report.state} · {report.completed} of {report.trials} trials</p>
    <p className="workflow-context">Checker <code>{report.checker}</code> · Benchmark <code>{report.key}</code></p>
    {report.state !== 'finished' && <p className="workflow-gap">Partial results. Missing trials count toward the planned total.
      {report.state === 'running' ? ' Refresh review to check progress.' : ' Check incomplete pairs before comparing variants.'}</p>}
    <div className="benchmark-plot">
      <svg viewBox="0 0 670 289" role="group" aria-label={'Pass rate by ' + axes[axis]}>
        <rect x="477" y="20" width="185" height="231" rx="6" fill="var(--surface)" />
        <text x="66" y="13">Pass rate</text>
        {[0, 25, 50, 75, 100].map(tick => <g key={tick} transform={'translate(0 ' + String(235 - tick * 2) + ')'}>
          <line x1="52" x2="660" stroke="var(--line)" strokeDasharray={tick ? '3 4' : undefined} />
          <text x="44" y="4" textAnchor="end">{tick}%</text>
        </g>)}
        <text x="66" y="265" textAnchor="middle">0</text>
        {maximum > 0 && <text x="450" y="265" textAnchor="end">{maximum.toLocaleString(undefined, { maximumSignificantDigits: 5 })}</text>}
        <text x="258" y="285" textAnchor="middle">{axes[axis]}</text>
        <text x="568" y="265" textAnchor="middle">{axis === 'cost' ? 'Unknown price' : 'Unknown'}</text>
        {axis === 'cost' && <polyline points={frontier.map(dot => String(dot.exact) + ',' + String(dot.y)).join(' ')}
          stroke="var(--positive)" strokeWidth="2" fill="none" />}
        {dots.map(({ score, x, y, exact, raw, mark }) => <g key={score.id} role="button" tabIndex={0}
          aria-label={label(score) + ' · ' + percent(score.quality) + ' · ' + price(score)}
          aria-pressed={score.id === active.id} onClick={() => { select(score.id) }}
          onKeyDown={event => {
            if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); select(score.id) }
          }}>
          <title>{label(score) + ' · ' + percent(score.quality) + ' · ' + String(raw ?? 'Unknown') + ' ' + axes[axis]}</title>
          {raw !== null && x !== exact && <line x1={x} x2={exact} y1={y} y2={y} stroke="var(--muted)" />}
          <circle cx={x} cy={y} r="11" fill={score.pareto && axis === 'cost' ? 'var(--positive)' : 'var(--accent)'} />
          <text x={x} y={y + 4} textAnchor="middle" className="benchmark-mark">{mark}</text>
          {(score.masked || score.incomplete > 0) && <text x={x + 7} y={y - 10} className="benchmark-warning">!</text>}
        </g>)}
      </svg>
    </div>
    <p className="workflow-context">Select a letter to compare with {label(baseline)}. {axis === 'cost' && 'Green marks the Pareto frontier. '}! marks incomplete evidence or a masked defect.</p>
    <div className="benchmark-key">{dots.map(({ score, mark }) => <button key={score.id} type="button" aria-pressed={score.id === active.id}
      onClick={() => { select(score.id) }}>
      <strong>{mark} · {label(score)} · {percent(score.quality)}</strong>
      {score.version && <code>{score.version}</code>}
      {report.mode === 'live' && score.version && <span>{score.profile ? 'Configured profile · ' + score.profile : 'Profile unknown'}</span>}
      <span>Human minutes · {score.minutes ?? (score.id === 'code' ? 'Not collected for this baseline' : 'Unknown')}</span>
      <span>{price(score)} · {score.tokens ?? 'Unknown'} tokens · {score.latency === null ? 'Unknown latency' : String(Number(score.latency.toPrecision(4))) + ' ms'}</span>
      {score.pareto && <span className="benchmark-frontier">Pareto frontier · USD</span>}
      {score.masked && <span className="workflow-blocked">Masked defect</span>}
      {score.incomplete > 0 && <span className="workflow-gap">Incomplete evidence · {score.incomplete}</span>}
    </button>)}</div>
    <div aria-live="polite">
      <h3>{active === baseline ? 'Baseline · ' + label(active) : label(active) + ' vs ' + label(baseline) + ' · ' + delta(baseline.cost, active.cost)}</h3>
      {active !== baseline && <p>{percent(baseline.quality)} → {percent(active.quality)} passed · {changes.filter(row => row.change === 'regressed').length} regressed · {changes.filter(row => row.change === 'fixed').length} fixed
        {changes.some(row => row.change === 'unpaired') && <> · {changes.filter(row => row.change === 'unpaired').length} unpaired</>}</p>}
      <p className="workflow-context">{active.version ?? label(active)} · First round {percent(active.first)} · Every round {percent(active.stable)}</p>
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

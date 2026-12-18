import { tokenLabels, type RunResult } from './api/runResult'

export default function Usage({ result }: { result: RunResult }) {
  const { usage, usage_coverage: coverage } = result
  return <details className="run-usage">
    <summary>Run usage <span>{coverage.completeness} coverage</span></summary>
    {coverage.observation_gap && <p>Some usage observations are missing.</p>}
    {coverage.attribution_gap && <p>Some usage could not be attributed.</p>}
    {!usage.length && <p>No token counts reported.</p>}
    {usage.map((row, index) => <div key={index}>
      <p><bdi>{row.model}</bdi> ({row.billing_class}, {row.completeness})</p>
      <dl>{Object.entries(tokenLabels).map(([field, name]) => {
        const key = row.known_token_fields.find(item => item === field)
        return <div key={field}><dt>{name}</dt><dd>{key ? row[key].toLocaleString('en-US') : 'Unknown'}</dd></div>
      })}</dl>
    </div>)}
  </details>
}

import type { Answer, QuoteFacts } from './api/quoteEvidence'
import './quoteEvidence.css'

type Props = {
  output: Answer; evidence: QuoteFacts; namespace: string; run: string; attempt: string; expected?: string
}

export function QuoteEvidence({ output, evidence, namespace, run, attempt, expected }: Props) {
  const { message, matched, positions: [start, end], proof } = evidence
  const characters = Array.from(message)
  const path = '/console/runs/' + namespace + '/' + run
  return <div className="quote-evidence">
    <p><strong>Topic · {output.topic}</strong>{expected && expected !== output.topic && <> · Expected {expected}</>}</p>
    <p>Quoted text · <bdi>{output.quote}</bdi></p>
    <div className="quote-source" tabIndex={0} role="region" aria-label="Original message"><bdi>{matched
      ? <>{characters.slice(0, start).join('')}<mark>{characters.slice(start, end).join('')}</mark>{characters.slice(end).join('')}</>
      : message}</bdi></div>
    {matched ? <p>Exact match · Unicode code points [{start}, {end})</p>
      : <p data-result="fail">Quote absent. Verify the source manually. No approval was requested.</p>}
    <details>
      <summary>Quote sources</summary>
      <p>Input · <code>{evidence.source}</code></p>
      <p>Output · <code>{evidence.quote}</code></p>
      <p>Input SHA-256 · <code>{evidence.source_digest}</code></p>
      <p>Report · <code>{proof.report_id}</code></p>
      <p>Report SHA-256 · <code>{proof.report_digest}</code></p>
    </details>
    <a target="_blank" rel="noreferrer" href={path}>Open run ↗</a>
    <a target="_blank" rel="noreferrer" href={path + '#' + attempt}>Inspect attempt ↗</a>
  </div>
}

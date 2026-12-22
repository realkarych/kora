import type { Detail, Direction } from './api/artifacts'
import { exactMatch, hasExactKeys, isRecord } from './api/runEvents'
import { HistoryTime } from './EventInspector'

function escaped(text: string) {
  return text.replace(/[\p{Cc}\p{Bidi_Control}\p{Zl}\p{Zp}]/gu,
    character => '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'))
}

export function ArtifactName({ value }: { value: string }) {
  return <bdi>{escaped(value)}</bdi>
}

function Evidence({ label, text }: { label: string; text: string }) {
  return <pre role="region" tabIndex={0} aria-label={label}>{escaped(text)}</pre>
}

const counts = ['baseline_bytes_read', 'bytes_read', 'rows', 'missing', 'extra'] as const
const fields = [...counts, 'snapshot', 'query', 'revision', 'qualifies'] as const
type Candidate = Record<typeof counts[number], number> & {
  snapshot: string; query: string; revision: string; qualifies: boolean
}

function candidate(value: unknown): value is Candidate {
  return isRecord(value) && hasExactKeys(value, fields)
    && typeof value.query === 'string' && exactMatch(/^[A-Za-z][A-Za-z0-9_]{0,63}$/u, value.query)
    && typeof value.qualifies === 'boolean'
    && [value.snapshot, value.revision].every(id => typeof id === 'string' && exactMatch(/^[a-f0-9]{64}$/u, id))
    && counts.every(key => typeof value[key] === 'number' && Number.isSafeInteger(value[key]) && value[key] >= 0)
}

function Comparison({ item }: { item: Detail }) {
  if (item.type_name !== 'StructuredOutput' || item.node_path !== 'select_winner' || item.output_name !== 'winner') return null
  const report: unknown = JSON.parse(item.preview)
  if (!isRecord(report) || !hasExactKeys(report, ['candidates', 'winner']) || JSON.stringify(report) !== item.preview) return null
  const { candidates, winner } = report
  if (!Array.isArray(candidates) || candidates.length !== 2 || !candidates.every(candidate)) return null
  const [a, b] = candidates
  if (!a || !b || a.query === b.query || a.snapshot !== b.snapshot || !a.baseline_bytes_read
    || !a.bytes_read || !b.bytes_read || a.baseline_bytes_read !== b.baseline_bytes_read) return null
  if (winner !== null && (!candidate(winner) || !winner.qualifies
    || !candidates.some(row => fields.every(key => row[key] === winner[key])))) return null

  return <>
    <table className="recorded-comparison">
      <caption>Reported comparison</caption>
      <thead><tr><th scope="col">Query</th>{candidates.map(row =>
        <th scope="col" key={row.query} aria-label={row.query}>{row.query.split('_').map((part, index) =>
          <span key={index}>{index > 0 && <>_<wbr /></>}{part}</span>)}</th>)}</tr></thead>
      <tbody>
        <tr><th scope="row">Selected</th>{candidates.map(row =>
          <td key={row.query}>{row.query === winner?.query ? <strong>Yes</strong> : 'No'}</td>)}</tr>
        <tr><th scope="row">Qualifies</th><td>{a.qualifies ? 'Yes' : 'No'}</td><td>{b.qualifies ? 'Yes' : 'No'}</td></tr>
        <tr><th scope="row">Missing rows</th>{candidates.map(row =>
          <td key={row.query} data-difference={row.missing > 0}>{row.missing}</td>)}</tr>
        <tr><th scope="row">Extra rows</th>{candidates.map(row =>
          <td key={row.query} data-difference={row.extra > 0}>{row.extra}</td>)}</tr>
        <tr><th scope="row">Rows</th><td>{a.rows}</td><td>{b.rows}</td></tr>
        <tr><th scope="row">Bytes read</th><td>{a.bytes_read}</td><td>{b.bytes_read}</td></tr>
      </tbody>
    </table>
    <p className="inspection-caption">The baseline query read {a.baseline_bytes_read} bytes, according to the report.</p>
  </>
}

export function ArtifactPreview({ item }: { item: Detail }) {
  if (item.preview_redacted) return <p>Preview redacted. Transcript access is required.</p>
  if (item.preview_source === null) return <p>{item.type_name === 'AgentSession'
    ? 'Inline previews are not recorded for AgentSession artifacts.' : 'No preview was recorded.'}</p>
  return <>
    <p className="inspection-caption">{item.preview_source === 'inline' ? 'Inline' : 'Derived payload'} · {item.preview_truncated
      ? 'Preview truncated. Content omitted.' : 'Complete'}</p>
    {!item.preview_truncated && <Evidence label="JSON preview" text={item.preview} />}
  </>
}

type Props = { item: Detail; follow: (direction: Direction) => void }

export default function ArtifactDetail({ item, follow }: Props) {
  return <>
    <h3><ArtifactName value={item.output_name} /> · <ArtifactName value={item.type_name} /></h3>
    <code>{item.id}</code>
    <p>Published · {item.size} bytes · <ArtifactName value={item.payload_state} /></p>
    <div className="inspection-controls" role="group" aria-label="Lineage">
      <button type="button" id="upstream" onClick={() => { follow('upstream') }}>Upstream</button>
      <button type="button" id="downstream" onClick={() => { follow('downstream') }}>Downstream</button>
    </div>
    {!item.preview_redacted && item.preview_source !== null && !item.preview_truncated && <Comparison item={item} />}
    <h3>JSON preview</h3>
    <ArtifactPreview item={item} />
    <h3>Producer</h3>
    <dl>
      <dt>Run</dt><dd><code>{item.run_id}</code></dd>
      {item.node_path && <><dt>Step</dt><dd><code>{item.node_path}</code></dd></>}
      <dt>Node</dt><dd><code>{item.node_instance_id}</code></dd>
      <dt>Attempt</dt><dd><code>{item.attempt_id ?? 'None recorded'}</code></dd>
      {item.worker_id && <><dt>Worker</dt><dd><code><ArtifactName value={item.worker_id} /></code></dd></>}
      {item.image_digest && <><dt>Image</dt><dd><code><ArtifactName value={item.image_digest} /></code></dd></>}
      <dt>Created</dt><dd><HistoryTime timestamp={item.created_at} /></dd>
      <dt>Updated</dt><dd><HistoryTime timestamp={item.updated_at} /></dd>
    </dl>
    <h3>SHA-256 digests</h3>
    <dl>
      <dt>Contract</dt><dd><code>{item.contract_digest}</code></dd>
      <dt>Artifact</dt><dd><code>{item.digest}</code></dd>
      <dt>Payload</dt><dd><code>{item.payload_digest}</code></dd>
    </dl>
    <h3>Validation result</h3>
    <Evidence label="Validation result" text={item.validation_result} />
    <h3>Digest selection</h3>
    <Evidence label="Digest selection" text={item.digest_selection} />
  </>
}

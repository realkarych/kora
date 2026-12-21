import type { Detail, Direction } from './api/artifacts'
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
    <h3>JSON preview</h3>
    {item.preview_redacted ? <p>Preview redacted. Transcript access is required.</p>
      : item.preview_source === null ? <p>{item.type_name === 'AgentSession'
        ? 'Inline previews are not recorded for AgentSession artifacts.' : 'No preview was recorded.'}</p>
        : <>
          <p className="inspection-caption">{item.preview_source === 'inline' ? 'Inline' : 'Derived payload'} · {item.preview_truncated
            ? 'Preview truncated. Content omitted.' : 'Complete'}</p>
          {!item.preview_truncated && <Evidence label="JSON preview" text={item.preview} />}
        </>}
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

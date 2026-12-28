import { ArtifactName, ArtifactPreview } from './ArtifactDetail'
import type { Detail, RunScope } from './api/artifacts'
import { readInputs, readPinnedSchema, type PinnedGraph } from './api/runInputs'
import { exactMatch, isRecord } from './api/runEvents'
import { JsonEvidence } from './Inbox'
import { QuoteComparison } from './QuoteComparison'
import { CopyId } from './RunIdentity'
import { RunPanel } from './RunArtifacts'

type Props = { scope: RunScope; page: PinnedGraph }

function messageIds(values: unknown[]) {
  const ids = new Set<string>()
  if (values.length > 1000) return null
  for (const id of values) {
    if (typeof id !== 'string' || !exactMatch(/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/u, id)) return null
    ids.add(id)
  }
  return ids
}

function differences(item: Detail, json: string | null) {
  if (json === null || item.type_name !== 'StructuredOutput' || item.preview_redacted
    || item.preview_truncated || !item.preview_source) return null
  const input: unknown = JSON.parse(json)
  const output: unknown = JSON.parse(item.preview)
  if (!isRecord(input) || !Array.isArray(input.messages) || !isRecord(output)) return null
  if ('groups' in output && (!Array.isArray(output.groups) || 'message_ids' in output)) return null
  const groups: unknown[] = Array.isArray(output.groups) ? output.groups : [output]
  const reported: unknown[] = []
  for (const group of groups) {
    if (!isRecord(group) || !Array.isArray(group.message_ids)) return null
    const ids: unknown[] = group.message_ids
    reported.push(...ids)
  }
  const summary = messageIds(reported)
  const messages = messageIds(input.messages.map((message: unknown) => isRecord(message) ? message.id : null))
  if (!summary || !messages) return null
  return {
    artifact: [...summary].filter(id => !messages.has(id)),
    inputs: [...messages].filter(id => !summary.has(id)),
  }
}

function UniqueIds({ label, ids }: { label: string; ids: string[] }) {
  if (!ids.length) return null
  return <p>{label} ({ids.length}) <mark>{ids.slice(0, 10).join(', ')}</mark>{ids.length > 10 && ' · First 10 shown'}</p>
}

export function RunInputs({ scope, page, compare, deny }: Props & { compare?: Detail; deny: () => void }) {
  return <RunPanel scope={scope} shortcut={compare ? undefined : 'Inputs'} title="Run inputs" identity={scope.run}
    label={compare ? 'Compare with run inputs' : 'Show run inputs'} returnLabel={compare ? 'Back to artifact' : undefined}
    key={compare && JSON.stringify([scope.namespace, scope.run, page.graph, page.graph_version_id, page.graph_version_number, compare.id])}
    initial={readInputs(scope, page)} deniedOnClose={deny}
    retryLabel="Retry inputs" explain={failure => failure.status === 403
      ? 'You need transcript access in this namespace to read run inputs.' : undefined}>
    {({ json }) => <InputPreview run={scope.run} compare={compare} json={json} />}
  </RunPanel>
}

export function InputPreview({ run, compare, json }: { run: string; compare?: Detail; json: string | null }) {
  const inputs = json === null
    ? <p role="status">Run inputs truncated. The preview omits parameters over 16 KiB or 32 levels deep.
      Keep a local copy of large inputs to compare individual records later.</p>
    : <JsonEvidence title="Run inputs JSON" json={json} />
  if (!compare) return inputs
  const diff = differences(compare, json)
  return <div className="input-comparison">
    <div className="comparison-guide">
      {diff ? <>
        <strong>Unique message IDs · {diff.artifact.length || diff.inputs.length ? 'Differences' : 'Same IDs'}</strong>
        <UniqueIds label="Only in artifact" ids={diff.artifact} />
        <UniqueIds label="Only in run inputs" ids={diff.inputs} />
        <p>Check the JSON for order, duplicates and other values.</p>
      </> : <p>Compare the previews manually. ID differences require complete message lists in both previews.</p>}
    </div>
    <section>
      <h3><ArtifactName value={compare.output_name} /> · <ArtifactName value={compare.type_name} /></h3>
      <ArtifactPreview item={compare} />
    </section>
    <section>
      <h3>Input parameters</h3>
      {compare.run_id === run && <QuoteComparison item={compare} json={json} />}
      {inputs}
    </section>
  </div>
}

export function RunVersion({ scope, page }: Props) {
  return <RunPanel scope={scope} shortcut="Version" label="Inspect version" title={page.graph + ' v' + String(page.graph_version_number)}
    initial={readPinnedSchema(scope, page)} retryLabel="Retry version">
    {json => <>
      <code>{page.graph_version_id}</code> <CopyId label="Copy version ID" value={page.graph_version_id} />
      <h3>Published input schema</h3>
      <JsonEvidence title="Published input schema JSON" json={json} />
    </>}
  </RunPanel>
}

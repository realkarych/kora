import { ArtifactName, ArtifactPreview } from './ArtifactDetail'
import type { Detail, RunScope } from './api/artifacts'
import { readInputs, readPinnedSchema, type PinnedGraph } from './api/runInputs'
import { JsonEvidence } from './Inbox'
import { RunPanel } from './RunArtifacts'

type Props = { scope: RunScope; page: PinnedGraph }

export function RunInputs({ scope, page, compare, deny }: Props & { compare?: Detail; deny: () => void }) {
  return <RunPanel scope={scope} shortcut={compare ? undefined : 'Inputs'} title="Run inputs" identity={scope.run}
    label={compare ? 'Compare with run inputs' : 'Show run inputs'} returnLabel={compare ? 'Back to artifact' : undefined}
    initial={readInputs(scope, page)} deniedOnClose={deny}
    retryLabel="Retry inputs" explain={failure => failure.status === 403
      ? 'You need transcript access in this namespace to read run inputs.' : undefined}>
    {({ json }) => {
      const inputs = json === null
        ? <p role="status">Run inputs truncated. The preview omits parameters over 16 KiB or 32 levels deep.
          Keep a local copy of large inputs to compare individual records later.</p>
        : <JsonEvidence title="Run inputs JSON" json={json} />
      if (!compare) return inputs
      return <div className="input-comparison">
        <section>
          <h3><ArtifactName value={compare.output_name} /> · <ArtifactName value={compare.type_name} /></h3>
          <ArtifactPreview item={compare} />
        </section>
        <section><h3>Input parameters</h3>{inputs}</section>
      </div>
    }}
  </RunPanel>
}

export function RunVersion({ scope, page }: Props) {
  return <RunPanel scope={scope} shortcut="Version" label="Inspect version" title={page.graph + ' v' + String(page.graph_version_number)}
    initial={readPinnedSchema(scope, page)} retryLabel="Retry version">
    {json => <>
      <code>{page.graph_version_id}</code>
      <h3>Published input schema</h3>
      <JsonEvidence title="Published input schema JSON" json={json} />
    </>}
  </RunPanel>
}

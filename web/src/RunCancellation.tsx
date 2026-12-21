import { useRef, useState } from 'react'
import type { RunScope } from './api/artifacts'
import { cancelRun, previewCancellation, type Preview, type Receipt } from './api/runCancellation'
import { RunPanel } from './RunArtifacts'
import RunState from './RunState'

function Cleanup({ outstanding }: { outstanding: number }) {
  return outstanding ? <p>Outstanding attempts: {outstanding}. Cleanup is still unconfirmed.</p>
    : <p>No attempts remain outstanding.</p>
}

type Props = RunScope & { uncertain: (value: boolean) => void }

export default function RunCancellation({ uncertain, ...scope }: Props) {
  const submitting = useRef(false)
  const [applying, apply] = useState(false)
  return <RunPanel<Preview | Receipt> scope={scope} title="Run cancellation" label="Preview cancellation"
    explain={failure => failure.code === 'API006'
      ? 'The run changed since this preview. The run or an attempt entered a different state. Choose Preview again and review the refreshed counts and IDs before confirming.'
      : undefined}
    initial={async signal => {
      const preview = await previewCancellation(scope)(signal)
      if (!signal.aborted && preview.kind === 'ready') uncertain(false)
      return preview
    }} applying={applying} reset={() => { submitting.current = false; apply(false) }}>
    {(result, load) => {
      const refresh = <button type="button" onClick={() => {
        submitting.current = false
        apply(false)
        load(previewCancellation(scope))
      }}>Refresh preview</button>
      if ('status' in result) return <>
        <div role="status" aria-atomic="true">
          <RunState state={result.status === 'cancelled' ? 'cancelled' : 'cancel_requested'} />
          <code>{result.run_id}</code>
          <Cleanup outstanding={result.outstanding_attempts} />
        </div>
        <p>Reload latest to update the event history.</p>
        {refresh}
      </>
      const total = result.affected_nodes + result.affected_attempts
      return <>
        <RunState state={result.run_status} run />
        <code>{result.run_id}</code>
        {result.cancellable ? <>
          <p>Cancelling stops new work and closes open waits. Completed work and published artifacts are kept.</p>
          <dl className="impact">
            <dt>Unfinished nodes</dt><dd>{result.affected_nodes}</dd>
            <dt>New stop requests</dt><dd>{result.affected_attempts}</dd>
            <dt>Outstanding attempts</dt><dd>{result.outstanding_attempts}</dd>
          </dl>
          <p className="inspection-caption">Outstanding attempts include those already stopping. Cleanup can continue after cancellation.</p>
          <h3>Preview revision</h3>
          <code>{result.revision}</code>
          <div className="inspection-controls">
            {refresh}
            <button type="button" className="confirm-cancel" onClick={() => {
              if (submitting.current) return
              submitting.current = true
              apply(true)
              load(signal => {
                signal.addEventListener('abort', () => { uncertain(true) }, { once: true })
                return cancelRun(scope, result.revision)(signal)
              })
            }}><span aria-hidden="true">⊘ </span>Confirm run cancellation</button>
          </div>
          {total > 0 && <>
            <h3>Affected IDs · {result.offset + 1}–{Math.min(result.offset + 50, total)} of {total}</h3>
            <div className="inspection-controls">
              {result.offset > 0 && <button type="button" onClick={() => { load(previewCancellation(scope)) }}>First page</button>}
              {result.next_cursor && <button type="button" onClick={() => { load(previewCancellation(scope, result)) }}>Next page</button>}
            </div>
            {[...result.node_ids, ...result.attempt_ids].map(id => <code key={id}>{id}</code>)}
          </>}
        </> : <>
          <p>This run cannot be cancelled.</p>
          {result.run_status === 'cancelled' ? <Cleanup outstanding={result.outstanding_attempts} />
            : <p>Outstanding attempts: {result.outstanding_attempts}</p>}
          {refresh}
        </>}
      </>
    }}
  </RunPanel>
}

import { useLayoutEffect, useState, type ReactNode } from 'react'
import type { RunEvent, TopologyNode } from './api/generated/run-events'
import { attemptOutcome, eventReason, failureReason, waitTimedOut } from './runStates'
import Icon from './Icon'

export function ResultLink({ inspector, jump }: { inspector: boolean; jump: () => void }) {
  const [visible, update] = useState(false)
  const [focused, focus] = useState(false)
  useLayoutEffect(() => {
    const heading = document.getElementById('run-result')
    if (!heading || inspector) return
    const observer = new IntersectionObserver(([entry]) => { update(!!entry?.isIntersecting && entry.intersectionRatio === 1) },
      { rootMargin: '0px 0px -64px 0px', threshold: 1 })
    observer.observe(heading)
    return () => { observer.disconnect() }
  }, [inspector])
  return (!visible || focused) && <button className="graph-link" type="button" onClick={jump}
    onFocus={() => { focus(true) }} onBlur={() => { focus(false) }}>
    View run result <Icon name="arrow" size={15} />
  </button>
}

type FailureProps = {
  event: RunEvent
  items: RunEvent[]
  kind: TopologyNode['kind'] | null
  canReadInputs: boolean
  artifacts: boolean
  jump: (target: 'Inputs' | 'Artifacts' | 'Actions') => void
}

export function StepFailure({ event, items, kind, canReadInputs, artifacts, jump }: FailureProps) {
  const reason = failureReason(event, items)
  const stepReason = eventReason(event)
  const attemptFailure = event.attempt_id ? attemptOutcome(items, event.attempt_id) : null
  const nonzero = attemptFailure?.state === 'failed' && attemptFailure.reason === 'nonzero_exit'
  let guidance: ReactNode = 'Check the events for this step.'
  let checkExternalActions = false
  if (reason === 'artifact_invalid') {
    guidance = <>The step output failed validation. Check {canReadInputs && 'the run inputs and '}the step’s output schema.</>
  } else if (reason === 'missing_message_id') {
    guidance = 'A required ID is missing. For Merge, compare the IDs in the input named by coverage '
      + 'with the combined IDs from the other inputs.'
  } else if (attemptFailure?.state === 'failed' && attemptFailure.reason === 'harness_error') {
    guidance = 'The attempt failed with a harness error. Check the attempt outcome and any available records for this step.'
  } else if (
    nonzero && (stepReason == null || stepReason === 'command_failed' || stepReason === 'nonzero_exit')
  ) {
    guidance = kind === 'command'
      ? 'The command exited with a nonzero status. Command output is not recorded in attempt trace. '
        + 'Review the command profile and code before reproducing manually in isolation using the recorded revision if present.'
      : 'The step process exited with a nonzero status. Check the step events and any saved records for this step.'
  } else if (waitTimedOut(event, items)) {
    guidance = 'The wait for an event timed out. A late signal cannot resume this step.'
  } else if (kind === 'command' && reason === 'command_failed') {
    checkExternalActions = true
  }
  return <div className="step-actions">
    <p>{guidance}</p>
    {canReadInputs && <button type="button" aria-haspopup="dialog" onClick={() => { jump('Inputs') }}>Run inputs</button>}
    {artifacts && <button type="button" aria-haspopup="dialog" onClick={() => { jump('Artifacts') }}>Run artifacts</button>}
    {checkExternalActions && <button type="button" aria-haspopup="dialog" onClick={() => { jump('Actions') }}>Check external actions</button>}
  </div>
}

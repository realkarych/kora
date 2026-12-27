import Icon from './Icon'
import { visible } from './traceEvidence'
import { minutes, waits, type TaskWaitView } from './workflowViews'
import './workflowViews.css'

export default function TaskWait({ task, step, reason, waitingMinutes, cause, evidence, limitation, owner, nextStep }: TaskWaitView) {
  const person = reason === 'review'
  return <section className="workflow-view" aria-label="Task wait">
    <div className="workflow-heading">
      <h2><bdi>{task}</bdi></h2>
      <strong className="run-state" data-shape={person ? 'person' : 'active'}>
        <Icon name={person ? 'wait' : 'run'} /> Waiting · {waits[reason]}
      </strong>
    </div>
    <p className="workflow-context"><code><bdi>{step}</bdi></code> · Wait time {minutes(waitingMinutes)}</p>
    <p><bdi>{cause}</bdi></p>
    <dl className="workflow-facts">
      <dt>Evidence</dt>
      <dd>{evidence.length === 0 ? 'No evidence available' : evidence.map(({ source, observation }, index) =>
        <p key={index}><code><bdi>{visible(source)}</bdi></code> · <bdi>{visible(observation)}</bdi></p>)}</dd>
      <dt>Limit</dt><dd><bdi>{limitation}</bdi></dd>
    </dl>
    <div className="workflow-next">
      <strong>Next step</strong>
      <p><bdi>{nextStep}</bdi></p>
      <p className="workflow-context">Who can act · <bdi>{owner ?? 'Unknown'}</bdi></p>
    </div>
  </section>
}

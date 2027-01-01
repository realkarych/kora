import Icon from './Icon'
export { default as BenchmarkScatter } from './BenchmarkScatter'
import { visible } from './traceEvidence'
import { minutes, waits, type AssessmentView, type ComparisonView, type Price, type ProcessScope, type ProcessTimingView,
  type RecurringCauseView } from './workflowViews'
import './workflowViews.css'

function PriceEstimate({ price }: { price: Price }) {
  if (price.totalUsd !== null) return <>USD {price.totalUsd}</>
  return <span className="workflow-gap">Missing price · Total unknown
    {price.knownUsd !== null && <span>Known subtotal USD {price.knownUsd}</span>}
  </span>
}

function Scope({ version, period, tasks, runs }: ProcessScope) {
  return <p className="workflow-context"><code><bdi>{version}</bdi></code> · <bdi>{period}</bdi> · Tasks {tasks ?? 'unknown'} · Runs {runs}</p>
}

export function ProcessTiming(view: ProcessTimingView) {
  const { elapsedMinutes, parallelMinutes, branchWorkMinutes, humanMinutes, intervals } = view
  return <section className="workflow-view" aria-label="Process timing">
    <div className="workflow-heading">
      <h2>Nodes and transitions</h2>
      <strong>Elapsed time · {minutes(elapsedMinutes)}</strong>
    </div>
    <Scope {...view} />
    {view.period === 'Incomplete timing data' && <p className="workflow-context">Some wait or step intervals could not be confirmed. Open Events to inspect recorded updates.</p>}
    {intervals.length === 0 ? <p>No timing observations available.</p> :
      <ol className="workflow-intervals" role="list">
        {intervals.map(({ path, kind, activity, startMinute, minutes: duration }, index) => {
          const timed = startMinute !== null && startMinute >= 0 && duration !== null && duration >= 0
            && elapsedMinutes !== null && Number.isFinite(elapsedMinutes) && elapsedMinutes > 0 && startMinute + duration <= elapsedMinutes
          return <li key={index} data-activity={activity}>
            <span><Icon name={kind === 'node' ? 'graph' : 'arrow'} />
              <span className="visually-hidden">{kind === 'node' ? 'Node' : 'Transition'} </span><bdi>{path}</bdi>
            </span>
            <span>{activity === 'work' ? 'Active work' : 'Wait · ' + waits[activity]}</span>
            <span className="workflow-track" aria-hidden="true">
              {timed && <span style={{ marginInlineStart: String(100 * startMinute / elapsedMinutes) + '%',
                width: String(100 * duration / elapsedMinutes) + '%' }} />}
            </span>
            <span><span className="visually-hidden">Start offset {minutes(startMinute)}, duration </span>{minutes(duration)}</span>
          </li>
        })}
      </ol>}
    <dl className="workflow-measures">
      <div><dt>Parallel stage elapsed</dt><dd>{minutes(parallelMinutes)}</dd></div>
      <div><dt>Combined branch work</dt><dd>{minutes(branchWorkMinutes)}</dd></div>
      <div><dt>Human effort</dt><dd>{minutes(humanMinutes)}</dd></div>
    </dl>
  </section>
}

const checks = {
  pass: 'Passed', fail: 'Failed', incomplete: 'Incomplete evidence', error: 'Checker error',
  unavailable: 'Unavailable', not_applicable: 'Not applicable',
}

const judgments = {
  supports: 'Supports', does_not_support: 'Does not support', insufficient_evidence: 'Insufficient evidence',
  unavailable: 'Unavailable', error: 'Judge error', not_selected: 'Not selected', not_applicable: 'Not applicable',
}

export function DualAssessment(view: AssessmentView & { task?: string; step?: string }) {
  const { check, judgment, coverage } = view
  const showJudge = !!view.question || judgment !== 'not_selected'
  return <section className="workflow-view" aria-label="Dual assessment">
    <div className="workflow-heading">
      <h2>{showJudge ? 'Code check and LLM judge' : view.rubric === 'field_equals.v1' ? 'Expected outcome check' : 'Code check'}</h2>
      {view.needs_human_review && <strong className="run-state" data-shape="person">
        <Icon name="wait" /> Needs human review
      </strong>}
    </div>
    <p className="workflow-context">Run <code><bdi>{view.run}</bdi></code>
      {view.task && <> · Task <bdi>{view.task}</bdi> · Step <bdi>{view.step}</bdi></>}
    </p>
    {view.needs_human_review && <details><summary>Review flag</summary><code>needs_human_review</code></details>}
    <div className="workflow-checks">
      <div>
        <h3>Required code check</h3>
        <strong className="run-state" data-shape={check === 'fail' ? 'failure' : check === 'pass' ? 'success' : 'unknown'}>
          <Icon name={check === 'fail' ? 'error' : check === 'pass' ? 'ok' : 'unknown'} /> {checks[check]}
        </strong>
        <p><bdi>{visible(view.finding)}</bdi></p>
        <code><bdi>{view.checker}</bdi></code>
        {!showJudge && <p>LLM judge · Not selected</p>}
      </div>
      {showJudge && <div>
        <h3>LLM judge · {view.required ? 'Required' : 'Advisory'}</h3>
        <strong>{judgments[judgment]}</strong>
        {judgment === 'unavailable' && <p>No judge verdict was completed for this assessment. Check that the judge is enabled and reachable before submitting a new assessment.</p>}
        {judgment === 'insufficient_evidence' && <p>{view.rubric === 'step_review.v1' && view.model === null
          ? 'No judge call was sent. Each selected step source must be present and fit within 2,048 UTF-8 bytes.'
          : 'Available evidence did not establish a verdict. Inspect the saved run evidence.'}</p>}
        {view.question && <p><bdi>{view.question}</bdi></p>}
        {view.explanation && <p className="workflow-prose"><bdi>{visible(view.explanation)}</bdi></p>}
        {view.source && <p>Source <code><bdi>{visible(view.source)}</bdi></code></p>}
        <code><bdi>{view.rubric}</bdi> · <bdi>{view.model ?? 'Model version unknown'}</bdi></code>
        <p>Judge cost · <PriceEstimate price={view.price} /></p>
      </div>}
    </div>
    {check === 'fail' && <p className="workflow-blocked">The required check failed. The judge cannot override it.</p>}
    {showJudge && <>
      <h3>Judge coverage · <bdi>{view.sample}</bdi></h3>
      <dl className="workflow-measures">
        <div><dt>Eligible</dt><dd>{coverage.eligible}</dd></div>
        <div><dt>Selected</dt><dd>{coverage.selected}</dd></div>
        <div><dt>Scored</dt><dd>{coverage.scored}</dd></div>
        <div><dt>Unknown</dt><dd>{coverage.unknown}</dd></div>
        <div><dt>Not selected</dt><dd>{coverage.notSelected}</dd></div>
      </dl>
      {coverage.scored === 0 && <p className="workflow-gap">No runs scored. Quality is unknown.</p>}
    </>}
  </section>
}

const arms = ['code', 'graph', 'candidate'] as const
const outcomes = {
  pass: 'Passed', fail: 'Failed', incomplete: 'Incomplete', not_run: 'Not run',
  correct_abstention: 'Correct abstention', escalated: 'Escalated',
}
const changes = {
  fixed: 'Fixed', regressed: 'Regressed', still_failing: 'Still failing', still_passing: 'Still passing', unpaired: 'Missing pair',
}

export function VariantComparison({ suite, criterion, total, decision, variants, cases, effort, plain }: ComparisonView & {
  plain?: string
  effort?: Record<typeof arms[number], string | null>
}) {
  const names = { code: plain ?? 'Plain code', graph: 'Graph A', candidate: 'Candidate B' }
  return <section className="workflow-view" aria-label="Variant comparison">
    <h2>Compare variants</h2>
    <p className="workflow-context"><code><bdi>{suite}</bdi></code> · <bdi>{criterion}</bdi></p>
    <p><strong>Release decision</strong> · <bdi>{decision}</bdi></p>
    <table className="workflow-matrix" aria-label="Case results and prices" role="table">
      <thead role="rowgroup"><tr role="row">
        <th scope="col" role="columnheader">Case</th>
        {arms.map(arm => <th key={arm} scope="col" role="columnheader">{names[arm]}<code><bdi>{variants[arm].version}</bdi></code></th>)}
      </tr></thead>
      <tbody role="rowgroup">
        {cases.map(row => <tr key={row.id} data-change={row.change} role="row">
          <th scope="row" role="rowheader"><code><bdi>{row.id}</bdi></code><bdi>{visible(row.evidence)}</bdi></th>
          {arms.map(arm => <td key={arm} role="cell"><span aria-hidden="true">{names[arm]}</span>{outcomes[row[arm]]}
            {arm === 'candidate' && <strong>{row.change === 'regressed' && <Icon name="error" />} {changes[row.change]}</strong>}
          </td>)}
        </tr>)}
      </tbody>
      <tfoot role="rowgroup">
        <tr role="row"><th scope="row" role="rowheader">Passed</th>{arms.map(arm => <td key={arm} role="cell">
          <span aria-hidden="true">{names[arm]}</span>
          {variants[arm].passed === null ? 'Unknown' : String(variants[arm].passed) + ' of ' + String(total)}
        </td>)}</tr>
        <tr role="row"><th scope="row" role="rowheader">Estimated cost</th>
          {arms.map(arm => <td key={arm} role="cell"><span aria-hidden="true">{names[arm]}</span>
            <PriceEstimate price={variants[arm].price} /></td>)}</tr>
        {effort && <tr role="row"><th scope="row" role="rowheader">Human minutes</th>
          {arms.map(arm => <td key={arm} role="cell"><span aria-hidden="true">{names[arm]}</span>{effort[arm] ?? 'Unknown'}</td>)}</tr>}
      </tfoot>
    </table>
    {cases.length === 0 && <p>No case results available.</p>}
  </section>
}

export function RecurringCause(view: RecurringCauseView) {
  const labels = { hypothesis: 'Hypothesis', confirmed: 'Confirmed cause', rejected: 'Rejected hypothesis' }
  return <section className="workflow-view" aria-label="Recurring cause">
    <h2>Recurring cause · <bdi>{view.step}</bdi></h2>
    <Scope {...view} />
    <p><strong>{labels[view.status]}</strong> · <bdi>{view.cause}</bdi></p>
    <dl className="workflow-facts">
      <dt>Affected tasks</dt><dd>{view.tasks ?? 'Unknown'} · Eligible tasks {view.eligibleTasks ?? 'unknown'} · Attempts {view.attempts}</dd>
      <dt>Impact</dt><dd><bdi>{view.impact}</bdi></dd>
      <dt>Evidence gaps</dt><dd><bdi>{view.gaps}</bdi></dd>
      <dt>Proposed check</dt><dd><bdi>{view.proposedCheck}</bdi></dd>
    </dl>
    <details>
      <summary>Evidence for and against</summary>
      <p>Example · <bdi>{visible(view.example)}</bdi></p>
      <p>Counterexample · <bdi>{visible(view.counterexample ?? 'Unavailable')}</bdi></p>
    </details>
    <p className="workflow-context">Process analysis only. Publication requires a separate review.</p>
  </section>
}

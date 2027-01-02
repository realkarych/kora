import { useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { shortId } from './identifiers'
import { restoreFocus } from './runNavigation'
import { recordingLimit } from './api/benchmark'
import type { Review, ReviewScope } from './api/runReview'
import type { Plan } from './reviewCommands'
import { useRunReview } from './useRunReview'
import AssessmentForm from './AssessmentForm'
import BenchmarkBuilder from './BenchmarkBuilder'
import BenchmarkHistory, { type History } from './BenchmarkHistory'
import { UnscoredComparison } from './BenchmarkScatter'
import { DualAssessment, ProcessTiming, RecurringCause, VariantComparison } from './ProcessReview'
import TaskWait from './TaskWait'

type Props = ReviewScope & { slot: HTMLElement | null; visit: (run: string, offset: number) => boolean }
type Actions = { busy: boolean; submit: (operation: object) => void }

function emptyHistory(): History {
  return { open: false, expanded: new Set(), axes: new Map() }
}

function useBenchmarkHistory() {
  const [history, change] = useState(emptyHistory)
  const pendingFocusRef = useRef<string | null>(null)

  function update(previous: Review | null, next: Review | null) {
    if (!next || (previous?.operator && !next.operator)) {
      pendingFocusRef.current = null
      change(emptyHistory())
      return
    }
    const key = document.activeElement?.closest('[data-benchmark-key]')?.getAttribute('data-benchmark-key')
    const latest = previous?.matrices.find(report => report.state === 'finished')
    const wasFeatured = previous?.matrices.some(report => report.key === key && (report.state !== 'finished' || report === latest))
    const older = next.matrices.filter(report => report.state === 'finished').slice(1)
    const focus = key && (wasFeatured || pendingFocusRef.current === key)
      && older.some(report => report.key === key) ? key : null
    pendingFocusRef.current = focus
    const visible = new Set(next.matrices.map(report => report.key))
    change(current => {
      const expanded = new Set([...current.expanded].filter(key => visible.has(key)))
      if (focus) expanded.add(focus)
      const axes = new Map([...current.axes].filter(([key]) => visible.has(key)))
      return { open: older.length > 0 && (current.open || !!focus), expanded, axes }
    })
  }

  return { history, change, pendingFocusRef, update }
}

function CaseDraft({ busy, submit, draft }: Actions & { draft: string }) {
  return <>
    <h3>Prepare case draft</h3>
    <form onSubmit={event => {
      event.preventDefault()
      const form = new FormData(event.currentTarget)
      submit({ action: 'draft', case_id: form.get('case'), task_id: form.get('task'), revision: form.get('revision'), source: form.get('source') })
    }}>
      <label>Task reference<input name="task" required maxLength={64} /></label>
      <label>Case ID<input name="case" required maxLength={64} /></label>
      <label>Git revision<input name="revision" required pattern="[a-f0-9]{40}|[a-f0-9]{64}" /></label>
      <label>Source<select name="source">{['success', 'failure', 'correct_refusal', 'manual_rework'].map(source =>
        <option key={source} value={source}>{source.replaceAll('_', ' ')}</option>)}</select></label>
      <button disabled={busy}>Prepare case draft</button>
    </form>
    {draft && <label>Review and sanitize before saving to Git<textarea readOnly value={draft} /></label>}
  </>
}

function RecordedVariants({ busy, submit, invalidPairs, plan, discardPreview }: Actions & {
  invalidPairs: () => void; plan: Plan | null; discardPreview: () => void
}) {
  return <>
    <details>
      <summary>Compare recorded variants</summary>
      <p>Each recording can contain up to {recordingLimit()}.</p>
      <p>For graph review, include a target and independent controls. Supply human_minutes in plain, baseline, candidate order for each pair.</p>
      <form onSubmit={event => {
        event.preventDefault()
        try {
          const form = new FormData(event.currentTarget)
          const input = form.get('cases')
          if (typeof input !== 'string') throw new Error()
          const cases: unknown = JSON.parse(input)
          if (!Array.isArray(cases)) throw new Error()
          submit({ action: 'preview', cases, soft_usd: form.get('soft_usd') || null })
        } catch { invalidPairs() }
      }}>
        <label>Reviewed pairs from Git · example and candidate_run_id<textarea required name="cases" maxLength={60000}
          disabled={busy} onChange={discardPreview} /></label>
        <label>Optional USD threshold<input name="soft_usd" inputMode="decimal" disabled={busy} onChange={discardPreview} /></label>
        <button disabled={busy}>Preview comparison</button>
      </form>
    </details>
    {plan && <><p>{plan.summary}</p><button type="button" disabled={busy}
        onClick={() => { submit({ action: 'benchmark', cases: plan.cases, soft_usd: plan.soft_usd, plan_digest: plan.plan_digest, accept_unknown_or_over: plan.warning }) }}>
        {plan.warning ? 'Accept cost warning and compare' : 'Compare recordings'}</button></>}
  </>
}

function Causes({ view, run, plan, busy, submit }: Actions & { view: Review; run: string; plan: Plan | null }) {
  const benchmark = plan && view.finished.find(item => item.digest === plan.plan_digest)
  return <>
    {view.causes.map(row => {
      const eligible = view.operator && row.examples.includes(run)
      return <div key={row.id}>
        <RecurringCause {...row} />
        {eligible && row.handoff && row.status === 'confirmed' && view.finished.length > 0 &&
          (benchmark?.gap ? <p>{benchmark.gap}</p> : plan && plan.cases.length > 1 && benchmark ? <button type="button" onClick={() => {
            submit({ action: 'handoff', benchmark_key: benchmark.key, cause_id: row.id, cases: plan.cases, soft_usd: plan.soft_usd })
          }}>Prepare {benchmark.key} for separate graph review</button>
            : <p>Preview the original target, independent controls and threshold again to prepare a separate graph review.</p>)}
        {eligible && <form onSubmit={event => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          submit({ action: form.get('action'), cause_id: row.id, reason: form.get('reason') })
        }}>
          <label>Decision<select name="action"><option value="reject">Reject</option><option value="confirm">Confirm</option></select></label>
          <label>Reason code<input name="reason" maxLength={64} required /></label>
          <button disabled={busy}>Record decision</button>
        </form>}
      </div>
    })}
  </>
}

export default function RunReview({ slot, visit, ...scope }: Props) {
  const { history, change, pendingFocusRef, update } = useBenchmarkHistory()
  const review = useRunReview(scope, update)
  const { view, builder, message, submit, plan, assessment } = review
  const busy = review.phase === 'loading'
  const opened = review.phase !== 'closed'
  const title = useRef<HTMLHeadingElement>(null)
  useLayoutEffect(() => {
    if (opened) restoreFocus(title.current)
  }, [opened])

  if (!opened) return slot && createPortal(<button type="button" onClick={review.refresh}>Task waits and process review</button>, slot)
  return <section className="process-review">
    <h2 ref={title} tabIndex={-1}>Task waits and process review</h2>
    <button type="button" disabled={busy} onClick={review.refresh}>Refresh review</button>
    <button type="button" disabled={busy} onClick={() => {
      review.close()
      restoreFocus(document.getElementById('more-actions'))
    }}>Close process review</button>
    {(busy || message) && <p role="status">{busy ? 'Checking run evidence…' : message}</p>}
    {view && <>
      <h3>{view.waits.length ? <>Pending task waits ({view.waits.length}) · {view.waits.filter(wait => wait.reason === 'review').length} for review</>
        : 'No pending task waits.'}</h3>
      {view.waits.map(wait => <TaskWait key={wait.step} {...wait} />)}
      <p className="workflow-context"><bdi>{view.graph}</bdi> · <code>{scope.version}</code> · {view.unavailable
        ?? (view.outcomes ? 'Expected outcomes supplied by this version.' : 'Built-in review check.')}</p>
      {builder && <BenchmarkBuilder {...builder} />}
      <BenchmarkHistory matrices={view.matrices} history={history} change={change} pendingFocusRef={pendingFocusRef} />
      <ProcessTiming {...view.timing} />
      <details>
        <summary>Recent runs on this version · {view.sample.length}</summary>
        <p>{view.spend}</p>
        {view.steps.map(step => <p key={step}>{step}</p>)}
        {view.sample.filter(id => id !== scope.run).map(id => <button key={id} type="button" title={id} disabled={busy}
          onClick={() => visit(id, window.scrollY)}>{shortId(id, view.sample)}</button>)}
      </details>
      {view.operator && <details open={assessment.open} onToggle={event => { review.toggleAssessment(event.currentTarget.open) }}>
        <summary>Evaluate this run or prepare a case</summary>
        <h3>Evaluate this run</h3>
        <AssessmentForm view={view} busy={busy} saved={assessment.saved} assessCompleted={assessment.completed} submit={submit} />
        <CaseDraft draft={assessment.draft} busy={busy} submit={submit} />
      </details>}
      {view.assessments.map((row, index) => <DualAssessment key={index} {...row} />)}
      {view.operator && <RecordedVariants busy={busy} submit={submit} invalidPairs={review.invalidPairs} plan={plan} discardPreview={review.discardPreview} />}
      {view.operator && review.running?.map(id => <button type="button" key={id} disabled={busy}
        onClick={() => { submit({ action: 'stop', benchmark_key: id }) }}>Stop comparison {id}</button>)}
      {view.unscored.map(report => <UnscoredComparison key={report.key} report={report} />)}
      {view.comparisons.map(({ key: benchmarkKey, ...row }) => <VariantComparison key={benchmarkKey} {...row} />)}
      {view.changes.map((change, index) => <p key={index}>{change}</p>)}
      {view.handoffs.map((summary, index) => <p key={index}>Prepared for separate graph review · {summary}</p>)}
      <Causes view={view} run={scope.run} plan={plan} submit={submit} busy={busy} />
    </>}
  </section>
}

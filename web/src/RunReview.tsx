import { createPortal } from 'react-dom'
import { shortId } from './identifiers'
import { restoreFocus } from './runNavigation'
import { useLayoutEffect, useRef, useState } from 'react'
import { exchangeReview, parseReview, ReviewRefusal, type Review, type ReviewScope } from './api/runReview'
import { plainLabel, recordingLimit } from './api/benchmark'
import { isRecord } from './api/runEvents'
import { judgeSettings } from './api/judgeSettings'
import AssessmentForm from './AssessmentForm'
import BenchmarkBuilder from './BenchmarkBuilder'
import type { Axis } from './BenchmarkScatter'
import { BenchmarkScatter, DualAssessment, ProcessTiming, RecurringCause, VariantComparison } from './ProcessReview'
import RunState from './RunState'
import TaskWait from './TaskWait'

type Props = ReviewScope & { slot: HTMLElement | null; visit: (run: string, offset: number) => boolean }
type Plan = { cases: unknown[]; plan_digest: string; summary: string; warning: boolean; soft_usd: string | null }

function UnscoredComparison({ report }: { report: Review['unscored'][number] | Review['matrices'][number] }) {
  const paired = 'reason' in report
  const title = paired ? 'Paired comparison' : 'Quality vs Cost'
  return <section className="workflow-view" aria-label={title}>
    <div className="workflow-heading">
      <h2>{title}</h2>
      <RunState state={paired ? 'cancelled' : report.state} />
    </div>
    <p>{paired || report.mode === 'recorded' ? 'Recorded outputs · Model unverified · No live calls' : 'Live inference'}
      {' · '}0 of {report.trials} {paired ? 'checks' : 'trials'} completed</p>
    <p className="workflow-gap">{paired
      ? report.reason === 'result_unavailable' ? 'Saved result unavailable. Check the recordings before comparing again.'
        : 'Stopped before the first pair was complete.'
      : 'No trial results to compare. Pass rates are unknown.'}</p>
    <p className="workflow-context">Benchmark <code><bdi>{report.key}</bdi></code> · Checker <code><bdi>{report.checker}</bdi></code></p>
  </section>
}

export default function RunReview(scope: Props) {
  const [view, show] = useState<Review | null>(null)
  const [axes, setAxes] = useState(new Map<string, Axis>())
  const [message, inform] = useState('')
  const [judgeSaved, setJudgeSaved] = useState(false)
  const [draft, setDraft] = useState('')
  const [plan, setPlan] = useState<Plan | null>(null)
  const [busy, setBusy] = useState(false)
  const owner = useRef<AbortController | null>(null)
  const key = useRef<{ payload: string; id: string } | null>(null)
  useLayoutEffect(() => () => { owner.current?.abort() }, [])

  useLayoutEffect(() => {
    if (!view?.expires) return
    const expires = view.expires
    let timer: number
    function checkExpiry() {
      const delay = expires - Date.now()
      if (delay > 0) {
        timer = window.setTimeout(checkExpiry, Math.min(delay, 2_147_483_647))
        return
      }
      owner.current?.abort()
      setBusy(false)
      show(null)
      setPlan(null)
      setDraft('')
      inform('Evidence expired. Refresh to check what remains available.')
    }
    timer = window.setTimeout(checkExpiry, Math.min(expires - Date.now(), 2_147_483_647))
    return () => { window.clearTimeout(timer) }
  }, [view])

  async function load(operation?: object) {
    if (owner.current) return
    const request = new AbortController()
    owner.current = request
    setBusy(true)
    setJudgeSaved(false)
    inform('')
    if (!isRecord(operation) || operation.action !== 'benchmark') setPlan(null)
    setDraft('')
    try {
      if (operation) {
        const payload = JSON.stringify(operation)
        if (key.current?.payload !== payload) key.current = { payload, id: crypto.randomUUID() }
        const response = await exchangeReview(scope, request.signal, { key: key.current.id, operation })
        if (request.signal.aborted) return
        key.current = null
        if (isRecord(operation) && operation.action === 'judge_settings') {
          judgeSettings(response.judge_settings)
          setJudgeSaved(true)
          inform('AI judge settings saved.')
        } else if (isRecord(response.draft) && response.draft.run_id === scope.run && response.draft.version_id === scope.version) {
          setDraft(JSON.stringify(response.draft, null, 2))
        } else if (isRecord(response.entry) && response.entry.run_id === scope.run && response.entry.version_id === scope.version) {
          const report = response.entry.comparison
          if (isRecord(report) && report.state === 'preview' && typeof report.plan_digest === 'string'
            && /^[a-f0-9]{64}$/u.test(report.plan_digest) && report.live_calls === 0 && report.mode === 'recorded'
            && typeof report.checker === 'string' && ['unknown', 'over', 'within', 'unset'].includes(String(report.budget))
            && isRecord(operation) && operation.action === 'preview' && Array.isArray(operation.cases)) {
            setPlan({ cases: operation.cases, soft_usd: typeof operation.soft_usd === 'string' ? operation.soft_usd : null, plan_digest: report.plan_digest, warning: report.budget === 'unknown' || report.budget === 'over',
              summary: String(report.trials) + ' checks · ' + String(report.without_model) + ' ' + plainLabel(report.checker).toLowerCase() + ' · No live calls · Model unverified · '
                + (typeof report.usd_estimate === 'string' ? 'Recorded cost USD ' + report.usd_estimate : 'Price unknown')
                + (report.budget === 'over' ? ' · Over the requested threshold' : '') })
          } else {
            if (isRecord(operation) && operation.action === 'preview') throw new Error()
            setPlan(null)
            inform('Review saved. Release remains manual.')
          }
        } else throw new Error()
      }
      const data = await exchangeReview(scope, request.signal)
      if (!request.signal.aborted) {
        const next = parseReview(scope, data)
        if (!next.operator) { setDraft(''); setPlan(null) }
        show(next)
      }
    } catch (error) {
      if (!request.signal.aborted) {
        show(null)
        setDraft('')
        setPlan(null)
        inform(error instanceof ReviewRefusal && (!operation || (isRecord(operation) && operation.action === 'preview')) ? error.message
          : isRecord(operation) && operation.action === 'preview' ? 'Comparison preview unavailable. Check case pins, matching inputs and the two versions.'
          : operation ? 'Action unconfirmed. Refresh before retrying.' : 'Review unavailable. Check your access and retry.')
      }
    } finally {
      owner.current = null
      if (!request.signal.aborted) setBusy(false)
    }
  }

  const benchmark = view?.finished.find(item => item.digest === plan?.plan_digest)

  const title = useRef<HTMLHeadingElement>(null)
  const [opened, open] = useState(false)
  useLayoutEffect(() => {
    if (opened) restoreFocus(title.current)
  }, [opened])

  if (!opened) return scope.slot && createPortal(<button type="button" onClick={() => {
    open(true)
    void load()
  }}>Task waits and process review</button>, scope.slot)
  return <section className="process-review">
    <h2 ref={title} tabIndex={-1}>Task waits and process review</h2>
    <button type="button" disabled={busy} onClick={() => { void load() }}>Refresh review</button>
    <button type="button" disabled={busy} onClick={() => {
      open(false)
      show(null)
      setDraft('')
      setPlan(null)
      inform('')
      restoreFocus(document.getElementById('more-actions'))
    }}>Close process review</button>
    {(busy || message) && <p role="status">{busy ? 'Checking run evidence…' : message}</p>}
    {view && !busy && <>
      <h3>{view.waits.length ? <>Task waits ({view.waits.length}) · {view.waits.filter(wait => wait.reason === 'review').length} for review</>
        : 'No task waits.'}</h3>
      {view.waits.map(wait => <TaskWait key={wait.step} {...wait} />)}
      <p className="workflow-context"><bdi>{view.graph}</bdi> · <code>{scope.version}</code> · {view.unavailable
        ?? (view.outcomes ? 'Expected outcomes supplied by this version.' : 'Built-in review check.')}</p>
      {view.operator && <BenchmarkBuilder scope={scope} sample={view.sample} profiles={view.profiles} refresh={() => { void load() }} />}
      {view.matrices.map(report => report.completed === 0 && (report.state === 'failed' || report.state === 'cancelled')
        ? <UnscoredComparison key={report.key} report={report} />
        : <BenchmarkScatter key={report.key} report={report} axis={axes.get(report.key)}
          setAxis={axis => { setAxes(previous => new Map(previous).set(report.key, axis)) }} />)}
      <ProcessTiming {...view.timing} />
      <details>
        <summary>Recent runs on this version · {view.sample.length}</summary>
        <p>{view.spend}</p>
        {view.steps.map(step => <p key={step}>{step}</p>)}
        {view.sample.filter(id => id !== scope.run).map(id => <button key={id} type="button" title={id} disabled={busy}
          onClick={() => scope.visit(id, window.scrollY)}>{shortId(id, view.sample)}</button>)}
      </details>
      {view.operator && <details open={!!draft || judgeSaved}>
        <summary>Evaluate this run or prepare a case</summary>
        <h3>Evaluate this run</h3>
        <AssessmentForm view={view} saved={judgeSaved} submit={operation => { void load(operation) }} />
        <h3>Prepare case draft</h3>
        <form onSubmit={event => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          void load({ action: 'draft', case_id: form.get('case'), task_id: form.get('task'), revision: form.get('revision'), source: form.get('source') })
        }}>
          <label>Task reference<input name="task" required maxLength={64} /></label>
          <label>Case ID<input name="case" required maxLength={64} /></label>
          <label>Git revision<input name="revision" required pattern="[a-f0-9]{40}|[a-f0-9]{64}" /></label>
          <label>Source<select name="source">{['success', 'failure', 'correct_refusal', 'manual_rework'].map(source =>
            <option key={source} value={source}>{source.replaceAll('_', ' ')}</option>)}</select></label>
          <button disabled={busy}>Prepare case draft</button>
        </form>
        {draft && <label>Review and sanitize before saving to Git<textarea readOnly value={draft} /></label>}
      </details>}
      {view.assessments.map((row, index) => <DualAssessment key={index} {...row} />)}
      {view.operator && <details>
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
            void load({ action: 'preview', cases, soft_usd: form.get('soft_usd') || null })
          } catch { inform('Enter a JSON array of reviewed case pairs.') }
        }}>
          <label>Reviewed pairs from Git · example and candidate_run_id<textarea required name="cases" maxLength={60000}
            disabled={busy} onChange={() => { setPlan(null) }} /></label>
          <label>Optional USD threshold<input name="soft_usd" inputMode="decimal" onChange={() => { setPlan(null) }} /></label>
          <button disabled={busy}>Preview comparison</button>
        </form>
      </details>}
      {view.operator && plan && <><p>{plan.summary}</p><button type="button" disabled={busy}
          onClick={() => { void load({ action: 'benchmark', cases: plan.cases, soft_usd: plan.soft_usd, plan_digest: plan.plan_digest, accept_unknown_or_over: plan.warning }) }}>
          {plan.warning ? 'Accept cost warning and compare' : 'Compare recordings'}</button></>}
      {view.operator && view.running.map(id => <button type="button" key={id} disabled={busy}
        onClick={() => { void load({ action: 'stop', benchmark_key: id }) }}>Stop comparison {id}</button>)}
      {view.unscored.map(report => <UnscoredComparison key={report.key} report={report} />)}
      {view.comparisons.map((row, index) => <VariantComparison key={index} {...row} />)}
      {view.changes.map((change, index) => <p key={index}>{change}</p>)}
      {view.handoffs.map((summary, index) => <p key={index}>Prepared for separate graph review · {summary}</p>)}
      {view.causes.map(row => <div key={row.id}>
        <RecurringCause {...row} />
        {view.operator && row.handoff && row.status === 'confirmed' && row.examples.includes(scope.run) && view.finished.length > 0 &&
          (benchmark?.gap ? <p>{benchmark.gap}</p> : plan && plan.cases.length > 1 && benchmark ? <button type="button" onClick={() => {
            void load({ action: 'handoff', benchmark_key: benchmark.key, cause_id: row.id, cases: plan.cases, soft_usd: plan.soft_usd })
          }}>Prepare {benchmark.key} for separate graph review</button>
            : <p>Preview the original target, independent controls and threshold again to prepare a separate graph review.</p>)}
        {view.operator && row.examples.includes(scope.run) && <form onSubmit={event => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          void load({ action: form.get('action'), cause_id: row.id, reason: form.get('reason') })
        }}>
          <label>Decision<select name="action"><option value="reject">Reject</option><option value="confirm">Confirm</option></select></label>
          <label>Reason code<input name="reason" maxLength={64} required /></label>
          <button disabled={busy}>Record decision</button>
        </form>}
      </div>)}
    </>}
  </section>
}

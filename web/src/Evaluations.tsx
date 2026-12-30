import { QuoteEvidence } from './QuoteEvidence'
import { useId, useLayoutEffect, useRef, useState } from 'react'
import { csrfToken, sessionRequest } from './api/currentSession'
import { checked, receipt, stagingRoot, type Action, type Evaluations, type Observation, type Report } from './api/evaluations'
import { supportCritical, supportTopics } from './api/reviewOutcomes'
import { valid, type Status } from './api/candidates'
import { allowedBrowserOrigin, isRecord, readResponse, runBudget } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'
import { restoreFocus } from './runNavigation'
import Experiments from './Experiments'
import './evaluations.css'

type Props = {
  experiments?: boolean; namespace: string; graph: string; version: string; marker: string; expire: () => void; unconfirmed: () => void
}
class ReportConflict extends Error {}

type View = { data: Evaluations; candidates?: Status; selection?: string }
const labels: Record<Action, string> = {
  propose: 'Save plan', confirm: 'Confirm plan', start: 'Start paired runs', stop: 'Stop evaluation',
  release: 'Release candidate', reject: 'Reject candidate', rollback: 'Roll back',
}
const messages: Record<string, string> = {
  experiment_active: 'Finish the active experiment before changing the default.',
  experiment_pending: 'This candidate has a recorded experiment. Finalize the report after its cutoff.',
  experiment_blocked: 'The frozen experiment conditions block release. Keep A.',
  experiment_stale: 'The original experiment evidence or eligibility changed. Keep A.',
  critical: 'A critical classification error stopped intake and blocks release.',
  proposed: 'A separate decision maker must confirm the frozen plan.',
  confirmed: 'An operator can start the paired runs when the graph is free.',
  running: 'Runs in progress. Refresh for the latest evidence.',
  settling: 'The latest result is provisional while the worker closes and evidence is saved.',
  stopping: 'Stopping after the current attempt closes.',
  stale: 'The selection, access or installation changed. This plan cannot authorize a release.',
  unmatched_quote: 'A candidate quote is absent from the original input.',
  wrong_topic: 'A candidate response has the wrong topic.', cancelled: 'A run was cancelled.',
  unavailable: 'Original evidence unavailable.', changed: 'The saved evidence no longer matches.',
  missing: 'An original input or response is missing.', failed: 'A run failed before producing a valid answer.',
  limit: 'An execution limit was exceeded.', timeout: 'The evaluation timed out.',
  price_incomplete: 'Pricing is incomplete and this policy requires a price.',
  unverified: 'Confirmation or execution history is incomplete.',
}
const title = (value: string) => value.replaceAll('_', ' ')
const date = (value: string) => new Date(value).toLocaleString()
const cost = (value: NonNullable<Observation['cost']>) =>
  (value.usd_estimate === null ? 'No price' : '$' + value.usd_estimate) + ' · ' + value.completeness + ' usage'

function Answer({ side, result, namespace, expected }: { side: string; expected: string; result: Observation; namespace: string }) {
  const attempt = result.attempts[0]
  return <div>
    <strong>{side}</strong>
    <p data-result={result.outcome}>{result.output?.topic ?? title(result.outcome)} · {result.output ? result.outcome : messages[result.outcome] ?? 'No answer yet'}</p>
    {result.evidence && result.run_id && result.output && 'quote' in result.output && attempt
      ? <QuoteEvidence evidence={result.evidence} namespace={namespace} run={result.run_id} output={result.output}
          attempt={attempt} expected={expected} />
      : result.output && <pre>{JSON.stringify(result.output)}</pre>}
    {result.run_id && <>
      {!result.evidence && <a target="_blank" rel="noreferrer" href={'/console/runs/' + namespace + '/' + result.run_id}>Open {side} run ↗</a>}
      {result.cost && <p>{cost(result.cost)}</p>}
      <details><summary>Run evidence</summary><pre>{JSON.stringify(result, null, 2)}</pre></details>
    </>}
  </div>
}

function Evidence({ report }: { report: Report }) {
  const { plan, scores, pairs, blockers, history } = report
  const first = pairs.filter(pair => pair.repeat === 1)
  const stable = first.filter(pair => pair.candidate.output && pairs.every(other =>
    other.case_id !== pair.case_id || pair.candidate.output?.topic === other.candidate.output?.topic))
  const terminal = ['released', 'rolled_back', 'rejected'].includes(report.state)
  const reasons = blockers.filter(item => Object.hasOwn(messages, item) && (!terminal || item !== 'stale'))
  return <>
    <div className="eval-line">
      <h3>Trial {plan.candidate.number} · {plan.suite.name}</h3>
      <strong className="eval-badge" data-result={report.eligible ? 'pass' : terminal ? '' : 'blocked'}>
        {report.eligible ? 'Ready for decision' : report.state === 'finished' ? 'Release blocked' : title(report.state)}
      </strong>
    </div>
    {reasons.length > 0 && <p className="eval-reasons">{reasons.map(reason => messages[reason]).join(' ')}</p>}
    <div className="eval-totals">
      <div>A · Baseline v{plan.baseline.number}<strong>{scores.baseline} / {scores.planned} passed</strong>{cost(scores.baseline_cost)}</div>
      <div>B · Candidate v{plan.trial.number}<strong>{scores.candidate} / {scores.planned} passed</strong>{cost(scores.candidate_cost)}</div>
      <div>Complete pairs<strong>{scores.complete} / {scores.planned}</strong>
        {scores.fixed} fixed · <span data-result={scores.regressions ? 'fail' : ''}>{scores.regressions} regressed</span></div>
    </div>
    {scores.complete > 0 && <p>Complete pairs only · A {scores.baseline_paired}/{scores.complete} · B {scores.candidate_paired}/{scores.complete}.
      {scores.complete !== scores.planned && ' Missing answers still block release.'}</p>}
    {plan.rules.repeats > 1 && <p>First answers appear in round 1. B returned the same topic in every round for {stable.length} of {first.length} cases.</p>}
    <details><summary>Usage and pricing by version</summary>
      <pre tabIndex={0}>{JSON.stringify({ A: scores.baseline_cost, B: scores.candidate_cost }, null, 2)}</pre>
    </details>
    <div className="eval-pairs">
      {pairs.map((pair, index) => {
        const example = plan.suite.cases[index % plan.suite.cases.length]
        if (!example) return null
        return <details key={index}>
          <summary>
            <strong>{pair.case_id}{plan.rules.repeats > 1 && ' · ' + String(pair.repeat)}</strong>
            <span>A · {pair.baseline.output?.topic ?? title(pair.baseline.outcome)}</span>
            <span>B · {pair.candidate.output?.topic ?? title(pair.candidate.outcome)}</span>
            <span className="eval-badge" data-result={pair.change}>{title(pair.change)}</span>
          </summary>
          <div className="eval-example">
            <p className="eval-message"><bdi>{example.params.message}</bdi></p>
            <p><strong>Expected · {example.expected.topic}</strong> · <bdi>{example.rule}</bdi></p>
            <div className="eval-columns">
              <Answer side="A" namespace={plan.namespace} expected={example.expected.topic} result={pair.baseline} />
              <Answer side="B" namespace={plan.namespace} expected={example.expected.topic} result={pair.candidate} />
            </div>
          </div>
        </details>
      })}
    </div>
    <p>{plan.rules.check === 'support_topic.quote.v1'
      ? 'Exact topic and literal quote. Trials stop before Inbox review without granting approval.' : 'Exact JSON'} · {plan.rules.repeats} {plan.rules.repeats === 1 ? 'round' : 'rounds'} · {plan.max_runs} fresh runs · one at a time · {plan.rules.seconds}s limit.
      {' '}Every pair must complete and B must pass every repeat.{plan.rules.require_price && ' Full pricing required.'}</p>
    {plan.outcomes && <p>Graph outcomes · {plan.outcomes.join(' · ')}
      {!plan.critical && ' · Paired evaluations only. No critical errors are defined for experiments.'}</p>}
    <details><summary>Frozen plan and digests</summary>
      <p>Evidence expires by {date(plan.expires_at)}.</p>
      <pre tabIndex={0}>{JSON.stringify({ ...plan, report_digest: report.report_digest }, null, 2)}</pre>
    </details>
    <details><summary>Decision history ({history.length})</summary>
      {history.map(item => <div key={item.action} className="eval-history">
        <strong>{title(item.action)}</strong> · {date(item.at)} · <code>{item.actor_id}</code>
        {item.reason && <p><bdi>{item.reason}</bdi></p>}
      </div>)}
    </details>
  </>
}

function actions(data: Evaluations, plan?: string): Action[] {
  if (data.can_read) return data.report?.actions ?? []
  const operation = data.items.find(item => item.plan_id === plan)?.operator_action
  return operation ? [operation] : []
}

function permitted(data: Evaluations, action: Action, plan?: string) {
  if (action === 'propose') return data.can_propose
  if (action === 'rollback') return data.rollback?.can_rollback
  return actions(data, plan).includes(action)
}

function proposal(field: HTMLTextAreaElement | null): string {
  const text = field?.value ?? ''
  if (!boundedJsonStructure(text) || !isRecord(JSON.parse(text))) throw new Error()
  return text
}

function hasControl(text: string) {
  for (const char of text) {
    if (char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127) return true
  }
  return false
}

export default function EvaluationPanel({ experiments, namespace, graph, version, marker, expire, unconfirmed }: Props) {
  const [view, setView] = useState<View>()
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [choice, setChoice] = useState<Action>()
  const [invalidReason, setInvalidReason] = useState(false)
  const reasonError = useId()
  const controller = useRef<AbortController | null>(null)
  const submitting = useRef(false)
  const focus = useRef<HTMLDivElement>(null)
  const reason = useRef<HTMLTextAreaElement>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const suite = useRef<HTMLTextAreaElement>(null)
  const rules = useRef<HTMLTextAreaElement>(null)
  const trial = useRef<HTMLSelectElement>(null)
  const data = view?.data
  const plan = data?.report?.plan.id ?? view?.selection
  const pinned = data?.report?.plan
  const critical = pinned?.rules.check === 'support_topic.exact.v1' ? supportCritical : pinned?.critical
  const rollback = data?.rollback
  const digest = data?.items.find(item => item.plan_id === plan)?.plan_digest

  function choose(action: Action, button: HTMLButtonElement) {
    opener.current = button
    setInvalidReason(false)
    setChoice(action)
  }

  function cancelDecision() {
    setChoice(undefined)
    restoreFocus(opener.current)
  }

  useLayoutEffect(() => () => {
    if (submitting.current) unconfirmed()
    controller.current?.abort()
  }, [unconfirmed])
  useLayoutEffect(() => {
    if (choice) reason.current?.focus()
  }, [choice])

  async function load(requested?: string, action?: Action, move = true) {
    if (controller.current) return
    if (csrfToken() !== marker) { expire(); return }
    const owner = new AbortController()
    controller.current = owner
    const budget = runBudget(owner.signal, 30000)
    setBusy(true)
    setMessage('')
    let notice = ''
    let invalid = false
    try {
      if (!allowedBrowserOrigin(location.origin)) throw new Error()
      const root = stagingRoot(namespace, graph)
      async function exchange(path: string, body?: string) {
        budget.check()
        if (csrfToken() !== marker) throw new Error()
        const headers = new Headers({ Accept: 'application/json' })
        if (body) {
          headers.set('Content-Type', 'application/json')
          headers.set('X-CSRF-Token', marker)
        }
        const response = await readResponse(() => window.fetch(root + path, {
          ...sessionRequest(body ? 'POST' : 'GET'), signal: budget.signal, headers, body,
        }), budget.check, { requestId: null, errorText: null, session: { marker, expire, signal: owner.signal } }, marker, false, 262144)
        if (response.status === 409 && path.startsWith('evals?plan=')) throw new ReportConflict()
        if (!response.ok) {
          if (response.status < 500) submitting.current = false
          notice = response.status === 403 ? 'Access changed. Check your team permissions.'
            : response.status === 404 ? 'Recorded evaluations are unavailable for this graph.'
              : 'Check the frozen files, selection and permissions, then refresh.'
          throw new Error()
        }
        const value: unknown = await response.json()
        budget.check()
        if (csrfToken() !== marker || JSON.stringify(value).includes(marker)) throw new Error()
        return value
      }
      async function read(id?: string) {
        const value = await exchange('evals' + (id ? '?plan=' + id : ''))
        if (!checked(value, namespace, graph, id)) throw new Error()
        return value
      }
      async function candidatesFor(current: Evaluations) {
        const value = await exchange('candidates')
        const pinned = current.report?.plan
        if (!valid(value, graph) || !value.can_stage || value.revision !== current.revision || value.default_version !== current.selected
          || (pinned && (value.graph_id !== pinned.graph_id || value.namespace_id !== pinned.namespace_id))) throw new Error()
        return value
      }
      async function inspect(id: string) {
        try {
          return await read(id)
        } catch (error) {
          if (!(error instanceof ReportConflict)) throw error
          const listing = await read()
          notice = [notice, 'Report expired or unavailable. Choose another plan or use the current release controls.'].filter(Boolean).join(' ')
          return listing
        }
      }
      const independent = action === 'propose' || action === 'rollback'
      const metadata = data?.can_read === false
      let current = requested && !independent && !metadata ? await inspect(requested) : await read()
      if (!action && !requested && current.can_read && current.items[0]) current = await inspect(current.items[0].plan_id)
      if (action && data) {
        const target = current.items.find(item => item.plan_id === requested)
        const reviewed = data.items.find(item => item.plan_id === requested)
        const decision = action === 'release' || action === 'reject'
        if (current.revision !== data.revision || current.selected !== data.selected || !permitted(current, action, plan)
          || (current.report && data.report && (current.report.plan.graph_id !== data.report.plan.graph_id
            || current.report.plan.namespace_id !== data.report.plan.namespace_id
            || current.report.plan.rules.check !== data.report.plan.rules.check
            || JSON.stringify(current.report.plan.outcomes) !== JSON.stringify(data.report.plan.outcomes)
            || JSON.stringify(current.report.plan.critical) !== JSON.stringify(data.report.plan.critical)))
          || (!independent && (!target || target.plan_id !== plan || target.plan_digest !== reviewed?.plan_digest
            || target.revision !== reviewed.revision || target.state !== reviewed.state
            || current.can_read !== data.can_read || (!metadata && current.report?.plan.id !== plan)))
          || (decision && current.report?.report_digest !== data.report?.report_digest)
          || (action === 'rollback' && JSON.stringify(current.rollback) !== JSON.stringify(rollback))) {
          notice ||= 'Evidence, selection or access changed. Review the updated status before acting.'
        } else {
          const base = { action, key: crypto.randomUUID(), expected_revision: current.revision }
          const reference = action === 'rollback' ? current.rollback : target
          const command = { ...base, plan_id: reference?.plan_id, plan_digest: reference?.plan_digest,
            acknowledge_uncertainty: action === 'release' && current.report?.experiment_decision === 'descriptive_uncertainty' ? true : undefined,
            report_digest: decision ? current.report?.report_digest : undefined,
            previous_version: action === 'rollback' ? current.rollback?.previous_version : undefined,
            reason: action === 'start' ? undefined : reason.current?.value.trim() }
          let body = JSON.stringify(command)
          if (action === 'propose') {
            const candidate = trial.current?.value
            const fresh = await candidatesFor(current)
            if (!candidate || !view.candidates?.candidates.some(row => row.candidate_id === candidate)
              || fresh.graph_id !== view.candidates.graph_id || fresh.namespace_id !== view.candidates.namespace_id
              || !fresh.candidates.some(row => row.candidate_id === candidate)) throw new Error()
            invalid = true
            body = JSON.stringify({ ...base, candidate_id: candidate }).slice(0, -1) + ',"suite":' + proposal(suite.current) + ',"rules":' + proposal(rules.current) + '}'
            if (new TextEncoder().encode(body).length > 32768) throw new Error()
            invalid = false
          }
          submitting.current = true
          const result = await exchange('evals', body)
          if (!receipt(result) || result.action !== action || (action !== 'propose' && result.plan_id !== reference?.plan_id)) throw new Error()
          submitting.current = false
          notice = 'Saved · ' + labels[action]
          current = current.can_read && !metadata && action !== 'rollback' ? await inspect(result.plan_id) : await read()
        }
      }
      const candidates = current.can_propose ? await candidatesFor(current) : undefined
      setChoice(undefined)
      const selection = !current.can_read && current.items.some(item => item.plan_id === requested) ? requested : undefined
      setView({ data: current, candidates, selection })
      setMessage(notice)
    } catch {
      if (!owner.signal.aborted) {
        if (!invalid) { setView(undefined); setChoice(undefined) }
        if (submitting.current) unconfirmed()
        setMessage(invalid ? 'Paste both JSON objects. The entire command must fit in 32 KiB.'
          : notice || 'Could not verify this evaluation. Refresh and check access.')
      }
    } finally {
      submitting.current = false
      controller.current = null
      budget.release()
      setBusy(false)
      if (move && !owner.signal.aborted) focus.current?.focus()
    }
  }

  return <details className="evaluations" data-disclosure="evaluations" onToggle={event => {
    if (event.currentTarget !== event.target) return
    if (event.currentTarget.open) void load(undefined, undefined, false)
    else {
      if (submitting.current) unconfirmed()
      controller.current?.abort()
      setChoice(undefined)
      setView(undefined)
    }
  }}>
    <summary data-focus="evaluations">Evaluations and decisions</summary>
    <div className="eval-line">
      <div ref={focus} tabIndex={-1} role="status" aria-live="polite">
        <strong>Recorded staging only</strong>{data && <> · Default v{data.selected_number} · Revision {data.revision}</>}
        {busy ? <p>Checking current evidence…</p> : message && <p>{message}</p>}
      </div>
      <button type="button" disabled={busy} onClick={() => { void load(plan) }}>Refresh evaluations</button>
    </div>
    {data && <>
      {version !== data.selected && <p className="eval-reasons">The launch form above stays pinned to its version. Reopen the graph to use the new default.</p>}
      {!data.available && <p>The recorded worker is unavailable.</p>}
      {!data.can_read && <p>Transcript access is required to inspect pairs.</p>}
      {data.items.length === 0 ? <p>No saved evaluations.{data.can_propose && ' Stage a prompt under Release candidates to begin.'}</p>
        : <label>Saved evaluations
          <select value={plan ?? ''} disabled={busy} onChange={event => { void load(event.currentTarget.value) }}>
            {!plan && <option value="">{data.can_read ? 'Select a report' : 'Select a plan'}</option>}
            {data.items.map(item => <option key={item.plan_id} value={item.plan_id}>
              Plan {item.number} · {title(item.state)} · Revision {item.revision}
            </option>)}
          </select>
        </label>}
      {data.report && <Evidence report={data.report} />}
      <div className="eval-buttons">
        {actions(data, plan).map(action => <button key={action} type="button" disabled={busy}
          className={action === 'reject' || action === 'stop' ? '' : 'primary'}
          onClick={event => { if (action === 'start') void load(plan, action); else choose(action, event.currentTarget) }}>{labels[action]}</button>)}
        {experiments && !busy && digest && data.report && critical
          && data.report.eligible && data.report.actions.includes('release') && !data.report.experiment_decision &&
          <Experiments graph={graph} namespace={namespace} marker={marker} expire={expire} unconfirmed={unconfirmed} proposal={{
            outcomes: data.report.plan.outcomes ?? supportTopics, critical,
            plan_id: data.report.plan.id, digest, report_digest: data.report.report_digest,
            baseline: data.report.plan.baseline.number, trial: data.report.plan.trial.number, reload: () => { void load(plan) },
          }} />}
        {rollback?.can_rollback && <button type="button" disabled={busy} onClick={event => { choose('rollback', event.currentTarget) }}>Roll back to v{rollback.previous_number}</button>}
      </div>
      {choice && <form key={choice} className="eval-decision" onSubmit={event => {
        event.preventDefault()
        const value = reason.current?.value ?? ''
        if (invalidReason || !value.trim() || hasControl(value)) {
          setInvalidReason(true)
          reason.current?.focus()
          return
        }
        void load(plan, choice)
      }} onKeyDown={event => {
        if (event.key === 'Escape' && !busy && !event.defaultPrevented && !event.nativeEvent.isComposing) {
          event.preventDefault()
          cancelDecision()
        }
      }}>
        <strong>{labels[choice]}</strong>
        {(choice === 'release' || choice === 'rollback') && <p>Change the default for future unpinned starts only. Accepted runs, pinned forms and schedules keep their versions.</p>}
        {choice === 'release' && data.report?.experiment_decision === 'descriptive_uncertainty' &&
          <label><input type="checkbox" required disabled={busy} /> I reviewed the descriptive report and accept that the effect remains uncertain.</label>}
        <label>Decision reason<textarea ref={reason} required maxLength={256} disabled={busy} autoComplete="off" rows={2}
          aria-invalid={invalidReason} aria-describedby={invalidReason ? reasonError : undefined}
          onChange={event => { setInvalidReason(hasControl(event.currentTarget.value)) }}
          onPaste={event => {
            if (hasControl(event.clipboardData.getData('text/plain'))) {
              event.preventDefault()
              setInvalidReason(true)
              event.currentTarget.focus()
            }
          }} /></label>
        {invalidReason && <p role="alert" id={reasonError} className="eval-reasons">Use a single line of text without tabs or control characters.</p>}
        <div className="eval-buttons"><button type="submit" className="primary" disabled={busy}>Confirm · {labels[choice]}</button>
          <button type="button" disabled={busy} onClick={cancelDecision}>Cancel</button></div>
      </form>}
      {data.can_propose && !!view.candidates?.candidates.length && <details key={String(data.revision) + ':' + (plan ?? '')}>
        <summary>Plan a new evaluation</summary>
        <p>Use the pinned suite and rules. For review.exact.v1, choose each expected topic from the graph’s outcomes. A different person must confirm the plan before an operator starts it.</p>
        <form onSubmit={event => { event.preventDefault(); void load(plan, 'propose') }}>
          <label>Staged candidate<select ref={trial} required disabled={busy}>
            {view.candidates.candidates.map(item => <option key={item.candidate_id} value={item.candidate_id}>
              Trial {item.number} · {date(item.created_at)}
            </option>)}
          </select></label>
          <div className="eval-columns">{['Suite JSON', 'Rules JSON'].map((label, index) => <label key={label}>{label}
            <textarea ref={index ? rules : suite} required disabled={busy} spellCheck={false} autoComplete="off" rows={5} maxLength={32768} /></label>)}</div>
          <button type="submit" disabled={busy}>Save plan</button>
        </form>
      </details>}
    </>}
  </details>
}

import { useEffectEvent, useId, useLayoutEffect, useRef, useState, type SubmitEvent } from 'react'
import { confirms, exchange, intake, queue, type Intake, type Queue, type Report, type Session } from './api/experiments'
import { supportCritical, supportTopics, type CriticalPair } from './api/reviewOutcomes'
import { isRecord } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'
import { useNavigationLock } from './navigationLock'
import './experiments.css'

type Policy = { outcomes: string[]; critical: CriticalPair[] }
type Proposal = Policy & { plan_id: string; digest: string; report_digest: string; baseline: number; trial: number; reload: () => void }
type Props = Session & { unconfirmed: () => void; proposal?: Proposal }
type Mode = 'plan' | 'queue' | 'labels'
type Submit = (body: Record<string, unknown>) => void
const time = (value: string) => new Date(value).toLocaleString()
const points = (value: number) => (100 * value).toFixed(1)
const range = (value: [number, number] | null, unit: string) =>
  value ? points(value[0]) + ' to ' + points(value[1]) + unit : 'Unavailable'

function Summary({ report }: { report: Report }) {
  return <>
    <h3>{report.recommend_b ? 'B recommended for review' : report.release_allowed ? 'Effect uncertain' : 'Keep A'}</h3>
    <p>{report.unassigned} of {report.planned} tickets never assigned. All assignments count toward the primary rate.</p>
    {report.blockers.length > 0 && <p className="eval-reasons">{report.blockers.map(reason => reason.replaceAll('_', ' ')).join(' · ')}</p>}
    <div className="eval-columns">
      {[report.baseline, report.trial].map((arm, index) => <div className="eval-example" key={index}>
        <strong>{index === 0 ? 'A · Baseline' : 'B · Candidate'}</strong>
        <p>{arm.correct} correct on time / {arm.assigned} assigned</p>
        <p>Rate bounds · {range(arm.rate_bounds, '%')}</p>
        <p>{arm.labeled} labeled · {arm.unknown} on time without a label · {arm.incorrect} incorrect</p>
        <p>{arm.cancelled} cancelled · {arm.failed} failed · {arm.late} late · {arm.unverified} unverified</p>
        <p>Mean response · {arm.mean_response_seconds === null ? 'Unavailable' : arm.mean_response_seconds.toFixed(2) + ' s'}</p>
        <p>All attempts · {arm.cost.usd_estimate === null ? 'No price' : '$' + arm.cost.usd_estimate} · {arm.cost.completeness} usage</p>
        <p>Cost per correct · {arm.usd_per_correct === null ? 'Unavailable' : '$' + String(arm.usd_per_correct)}</p>
      </div>)}
    </div>
    <p>Bounds for B minus A with missing labels · {range(report.difference_bounds, ' pp')}</p>
    {report.difference !== null && <p>Observed difference · {points(report.difference)} pp · 95% Agresti–Caffo interval · {range(report.interval95, ' pp')}</p>}
    <p>Exact two-sided balance test · p = {report.imbalance_p?.toPrecision(4) ?? 'Unavailable'}</p>
    {report.release_allowed && <p>Review the paired evaluation to make a separate release decision.</p>}
  </>
}

function ExperimentRules({ outcomes, critical }: Policy) {
  return <>
    <p>Possible topics · {outcomes.join(' · ')}</p>
    <div className="eval-reasons">
      <strong>Critical errors stop intake and block release</strong>
      {critical.map(({ expected, observed }) => <p key={expected + ':' + observed}>
        Expected <strong>{expected}</strong>, observed <strong>{observed}</strong>
      </p>)}
    </div>
  </>
}

function Plan({ plan, submit }: { plan: Proposal; submit: Submit }) {
  const [invalid, setInvalid] = useState(false)
  function authorize(event: SubmitEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const text = data.get('cohort')
    try {
      if (typeof text !== 'string' || !boundedJsonStructure(text)) throw new Error()
      const cohort: unknown = JSON.parse(text)
      if (!Array.isArray(cohort)) throw new Error()
      submit({ action: 'authorize', plan_id: plan.plan_id, digest: plan.digest, report_digest: plan.report_digest,
        hypothesis: data.get('hypothesis'), reviewer_id: data.get('reviewer'), role: data.get('role'), minutes: Number(data.get('minutes')), cohort })
    } catch {
      setInvalid(true)
    }
  }
  return <form onSubmit={authorize} autoComplete="off">
    <h3>A · v{plan.baseline} and B · v{plan.trial}</h3>
    <p>A remains the staging default. The server assigns each new synthetic ticket independently with equal probability. One recorded attempt per ticket, one run at a time.</p>
    <label>Hypothesis<input required name="hypothesis" maxLength={256} /></label>
    <div className="eval-columns">
      <label>Designated Inbox reviewer ID<input required name="reviewer" minLength={26} maxLength={26} /></label>
      <label>Intake in minutes<input name="minutes" type="number" defaultValue={30} min={1} max={10080} required /></label>
    </div>
    <label>Role in release<select name="role"><option value="required">Required · B must be recommended</option>
      <option value="descriptive">Descriptive · record uncertainty before release</option></select></label>
    <label>Ordered synthetic cohort · 2 to 48 tickets
      <textarea name="cohort" rows={5} required maxLength={32768} spellCheck={false} placeholder={'[{"message":"First ticket"},{"message":"Second ticket"}]'} /></label>
    {invalid && <p role="alert">Enter a JSON array of first messages.</p>}
    <p>Both versions must have recorded replies for every message. The intake order, sample size and role are final.</p>
    <p>Count correct answers within ten minutes across all assignments. Label within one day of assignment. The report closes one day after intake ends.</p>
    <ExperimentRules outcomes={plan.outcomes} critical={plan.critical} />
    <button type="submit" className="primary">Authorize series</button>
  </form>
}

function IntakePanel({ view, submit }: { view: Intake; submit: Submit }) {
  const { series, actions, report } = view
  if (!view.plan_id) return <p>No series yet. Open a passing paired report to plan one.</p>
  const bound = { plan_id: view.plan_id, digest: view.digest }
  return <>
    <div className="eval-line"><h3>{view.assigned} of {view.planned} assigned</h3><strong className="eval-badge">{view.state}</strong></div>
    {series && <>
      <p><bdi>{series.hypothesis}</bdi></p>
      <p>A · v{series.baseline.number} and B · v{series.trial.number} · {series.role}</p>
      <p>Intake ends {time(series.intake_until)} · Report cutoff {time(series.cutoff)}</p>
      <ExperimentRules outcomes={series.outcomes ?? supportTopics}
        critical={series.critical === 'billing_as_other' ? supportCritical : series.critical} />
      <details><summary>Frozen series</summary><pre tabIndex={0}>{JSON.stringify(series, null, 2)}</pre></details>
    </>}
    <div className="eval-buttons">
      {actions.filter(a => a !== 'deliver').map(action => <button key={action} type="button" onClick={() => { submit({ ...bound, action }) }}>
        {action === 'stop' ? 'Stop permanently' : action === 'finalize' ? 'Seal report' : action === 'pause' ? 'Pause intake' : 'Resume intake'}
      </button>)}
    </div>
    {actions.includes('deliver') && <form className="eval-decision" autoComplete="off" onSubmit={event => {
      event.preventDefault()
      const data = new FormData(event.currentTarget)
      submit({ ...bound, action: 'deliver', ticket: data.get('ticket'), key: data.get('key'), source: { message: data.get('message') } })
    }}>
      <h3>Deliver the next ticket</h3>
      <p>Use the next synthetic message in order. Keep the code and key for an exact retry.</p>
      <div className="eval-columns">
        <label>Persistent ticket code · 32 lowercase hex digits<input required name="ticket" pattern="[a-f0-9]{32}" maxLength={32} /></label>
        <label>Idempotency key<input required name="key" pattern="[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}" maxLength={64} /></label>
      </div>
      <label>First message<textarea required name="message" rows={3} maxLength={512}
        onFocus={event => { event.currentTarget.scrollIntoView({ block: 'nearest' }) }} /></label>
      <button className="primary" type="submit">Deliver ticket</button>
    </form>}
    {report && <Summary report={report} />}
    {view.history && <details><summary>Assignment and correction history</summary><pre tabIndex={0}>{JSON.stringify(view.history, null, 2)}</pre></details>}
  </>
}

function Labels({ view, submit }: { view: Queue; submit: Submit }) {
  const prefix = useId()
  const choices = view.outcomes ?? supportTopics
  return <>
    <p>{view.instructions}</p>
    <p className="eval-reasons">Earlier evaluations may bias your judgment. Choose a topic from the first message alone before reading evaluation results.</p>
    {!view.items.length && <p>No tickets awaiting a label or correction.</p>}
    {view.items.map(item => <form key={item.item + String(item.revision)} className="eval-example" aria-labelledby={prefix + item.item} onSubmit={event => {
      event.preventDefault()
      const topic = new FormData(event.currentTarget).get('topic')
      if (typeof topic !== 'string' || !choices.includes(topic)) return
      submit({ action: 'label', item: item.item, revision: item.revision, label: { topic } })
    }}>
      <strong id={prefix + item.item}>Item <code>{item.item}</code></strong>
      <p className="eval-message"><bdi>{item.source.message}</bdi></p>
      <label>Topic<select required name="topic" defaultValue="" aria-describedby={prefix + item.item}>
        <option value="">Choose a topic</option>
        {choices.map(value => <option key={value} value={value}>{value}</option>)}
      </select></label>
      <div className="eval-line"><button type="submit" className="primary" aria-describedby={prefix + item.item}>{item.revision ? 'Correct label' : 'Save label'}</button>
        <span>Due {time(item.deadline)}</span></div>
    </form>)}
  </>
}

export default function Experiments(props: Props) {
  const { proposal, unconfirmed } = props
  const [opening, setOpening] = useState(0)
  const [mode, setMode] = useState<Mode>()
  const [view, setView] = useState<Intake | Queue>()
  const [notice, setNotice] = useState('')
  const [retry, setRetry] = useState<string>()
  const [busy, setBusy] = useState(false)
  const dialog = useRef<HTMLDialogElement>(null)
  const status = useRef<HTMLParagraphElement>(null)
  const job = useRef<AbortController | null>(null)
  const writing = useRef(false)
  const title = useId()
  useNavigationLock(busy)

  useLayoutEffect(() => () => {
    if (writing.current) unconfirmed()
    job.current?.abort()
    job.current = null
    writing.current = false
  }, [unconfirmed])

  const expire = useEffectEvent(close)
  useLayoutEffect(() => {
    const element = dialog.current
    if (!mode || !element) return
    if (!element.open) element.showModal()
    const hide = () => { if (document.visibilityState !== 'visible') expire() }
    document.addEventListener('visibilitychange', hide)
    const timer = window.setTimeout(() => { expire() }, 120000)
    return () => {
      document.removeEventListener('visibilitychange', hide)
      window.clearTimeout(timer)
    }
  }, [opening, mode, view])

  function open(button: HTMLButtonElement, next: Mode) {
    if (document.visibilityState !== 'visible') return
    button.focus({ preventScroll: true })
    setOpening(previous => previous + 1)
    setMode(next)
    if (next !== 'plan') void load(next)
  }

  function close() {
    dialog.current?.close()
    if (writing.current || retry) unconfirmed()
    job.current?.abort()
    job.current = null
    writing.current = false
    setBusy(false)
    setView(undefined)
    setMode(undefined)
    setNotice('')
    setRetry(undefined)
    if (proposal && mode === 'queue') proposal.reload()
  }

  async function load(next: Mode, body?: string) {
    if (job.current) return
    const owner = new AbortController()
    job.current = owner
    setBusy(true)
    setRetry(undefined)
    setNotice('')
    setView(undefined)
    let saved = ''
    try {
      if (body) {
        writing.current = true
        const receipt = await exchange(props, owner.signal, 'experiments', body)
        if (job.current !== owner) return
        const request: unknown = JSON.parse(body)
        if (!isRecord(receipt) || !confirms(receipt, request)) throw new Error()
        writing.current = false
        saved = receipt.action === 'deliver' ? 'Ticket accepted.' : 'Saved.'
        if (next === 'plan') setMode('queue')
      }
      const blind = next === 'labels'
      const result = await exchange(props, owner.signal, blind ? 'experiments?queue=labels' : 'experiments')
      if (!intake(result) && !queue(result)) throw new Error()
      if (blind !== queue(result)) throw new Error()
      if (job.current === owner) {
        setView(result)
        setNotice(saved)
      }
    } catch (error) {
      if (job.current === owner) {
        const code = error instanceof Error ? error.message : ''
        setView(undefined)
        if (code === '401' || code === '403') {
          if (next === 'plan') setMode('queue')
          setNotice('You no longer have access to this queue.')
        } else if (code === '409' || code === '422') setNotice('Check the current series, access, ticket order and recorded replies. Refresh before retrying.')
        else if (body && !saved) {
          setNotice('Action unconfirmed. Retry the same request to recover its receipt.')
          setRetry(body)
        } else setNotice(saved + ' Could not verify this queue. Refresh to check access.')
      }
    } finally {
      if (job.current === owner) {
        writing.current = false
        job.current = null
        setBusy(false)
        status.current?.focus()
      }
    }
  }

  function submit(body: Record<string, unknown>) {
    if (mode) void load(mode, JSON.stringify({ key: crypto.randomUUID(), ...body }))
  }

  return <>
    {proposal ? <button type="button" onClick={event => { open(event.currentTarget, 'plan') }}>Plan experiment</button>
      : <div className="eval-buttons">
        <button type="button" onClick={event => { open(event.currentTarget, 'queue') }}>Experiments</button>
        <button type="button" onClick={event => { open(event.currentTarget, 'labels') }}>Blind labels</button>
      </div>}
    {mode && <dialog key={opening} className="experiment-dialog" ref={dialog} aria-labelledby={title}
      onCancel={event => { event.preventDefault(); close() }}
      onClose={event => { if (dialog.current === event.currentTarget && !event.currentTarget.open) close() }}>
      <section className="evaluations">
        <div className="eval-line">
          <h2 id={title}>{mode === 'plan' ? 'Plan experiment' : mode === 'labels' ? 'Blind labels' : 'Experiment queue'}</h2>
          <div className="eval-buttons">
            {mode !== 'plan' && !retry && <button type="button" disabled={busy} onClick={() => { void load(mode) }}>Refresh queue</button>}
            <button type="button" onClick={close}>Close</button>
          </div>
        </div>
        <p role="status" tabIndex={-1} ref={status}>{busy ? 'Checking access…' : notice || 'Recorded staging · Synthetic tickets only'}</p>
        {retry && <button type="button" onClick={() => { void load(mode, retry) }}>Retry same request</button>}
        <fieldset disabled={busy || !!retry}>
          {mode === 'plan' && proposal && <Plan plan={proposal} submit={submit} />}
          {mode === 'labels' && view && 'items' in view && <Labels view={view} submit={submit} />}
          {mode === 'queue' && view && !('items' in view) && <IntakePanel key={view.assigned} view={view} submit={submit} />}
        </fieldset>
      </section>
    </dialog>}
  </>
}

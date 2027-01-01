import { useId, useLayoutEffect, useRef, useState } from 'react'
import { effort, matrixLimits, plainLabel, previewMatrix, recordingLimit, type Profile } from './api/benchmark'
import { classifyReviewFailure, earliestExpiry, exchangeReview, ReviewRefusal, type ReviewFailureKind, type ReviewScope } from './api/runReview'
import { csrfToken } from './api/currentSession'
import { isRecord, prefixedId, validJsonUnicode } from './api/runEvents'
import { useExpiry } from './useExpiry'

type Props = {
  scope: ReviewScope
  sample: string[]
  profiles: Profile[]
  knownKeys: string[]
  cancelledKeys: ReadonlySet<string>
  isStopped: (key: string) => boolean
  markStopped: (key: string, entry?: Record<string, unknown> | null) => void
  markFinished: (entry: Record<string, unknown>) => void
  refresh: () => void
  invalidate: (expired: boolean, notice?: string) => void
}
type Plan = { operation: object; preview: ReturnType<typeof previewMatrix>; key: string; expires: number | null }
type PendingRun = { key: string; operation: object }
type Status = { text: string; key: string | null }
type Example = { id: string; run: string; value: object; constant: string | null }

async function reviewed(files: File[], scope: ReviewScope) {
  if (files.reduce((size, file) => size + file.size, 0) > 60000) throw new Error()
  const cases: Example[] = []
  for (const file of files) {
    const value: unknown = JSON.parse(await file.text())
    const items: unknown[] = Array.isArray(value) ? value : [value]
    for (const item of items) {
      if (!isRecord(item) || typeof item.case_id !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/u.test(item.case_id) || !prefixedId(item.run_id, 'run_')
        || item.version_id !== scope.version || item.reproducible !== true || !validJsonUnicode(item)) throw new Error()
      const rule = item.review
      if (rule != null && (!isRecord(rule) || rule.kind !== 'field_equals.v1' || typeof rule.baseline !== 'string'
        || !/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/u.test(rule.baseline))) throw new Error()
      const constant = isRecord(rule) && typeof rule.baseline === 'string' ? rule.baseline : null
      if (cases.some(other => other.id === item.case_id || other.constant !== constant)) throw new Error()
      cases.push({ id: item.case_id, run: item.run_id, value: item, constant })
    }
  }
  const anchor = cases.findIndex(item => item.run === scope.run)
  if (anchor < 0 || cases.length > 8) throw new Error()
  return [...cases.splice(anchor, 1), ...cases]
}

function Minutes({ cases, repeats, index }: { cases: Example[]; repeats: number; index: number }) {
  const [include, setInclude] = useState(false)
  return <div className="benchmark-effort">
    <label><input type="checkbox" checked={include} onChange={event => { setInclude(event.target.checked) }} />
      Add human minutes for this variant</label>
    {include && <>
      <p className="workflow-context">Enter whole minutes from 0 to 10080 for every round. Clear the checkbox if effort is unknown.</p>
      {cases.flatMap(item => Array.from({ length: repeats }, (_, j) =>
        <label key={item.id + '/' + String(j)}>{item.id} · Round {j + 1} · Human minutes
          <input required inputMode="numeric" pattern="[0-9]{1,5}" maxLength={5} name={'minutes' + String(index)} />
        </label>))}
    </>}
  </div>
}

export default function BenchmarkBuilder({ scope, sample, profiles, knownKeys, cancelledKeys, isStopped, markStopped, markFinished, refresh, invalidate }: Props) {
  const [live, setLive] = useState(profiles.length > 0)
  const [plain, setPlain] = useState(true)
  const [count, setCount] = useState(2)
  const [repeats, setRepeats] = useState(1)
  const [cases, setCases] = useState<Example[]>([])
  const [plan, setPlan] = useState<Plan | null>(null)
  const [retryRun, setRetryRun] = useState<PendingRun | null>(null)
  const [status, setStatus] = useState<Status>({ text: '', key: null })
  const [busy, setBusy] = useState(false)
  const [running, setRunning] = useState('')
  const current = useRef<AbortController | null>(null)
  const controllers = useRef(new Set<AbortController>())
  const stopKey = useRef<{ benchmark: string; key: string } | null>(null)
  const choices = useId()
  function startRequest() {
    const request = new AbortController()
    controllers.current.add(request)
    return request
  }
  function finishRequest(request: AbortController) {
    controllers.current.delete(request)
  }
  function abortAll() {
    stopKey.current = null
    current.current = null
    for (const controller of controllers.current) controller.abort()
    controllers.current.clear()
  }
  useLayoutEffect(() => () => { abortAll() }, [])
  useExpiry(plan?.expires, () => {
    setPlan(active => active === plan ? null : active)
    setStatus({ text: 'Benchmark preview expired. Refresh review and preview again.', key: null })
  }, plan)

  if (retryRun !== null && (knownKeys.includes(retryRun.key) || cancelledKeys.has(retryRun.key))) {
    setRetryRun(null)
    if (status.key === retryRun.key) setStatus({ text: '', key: null })
  } else if (status.key !== null && cancelledKeys.has(status.key)) {
    setStatus({ text: '', key: null })
  }
  const trials = cases.length * repeats * (count + Number(plain))
  const constant = cases[0]?.constant
  const blocker = !cases.length ? 'Choose reviewed case files including this run.'
    : count === 1 && !plain ? 'Include a plain baseline or add a second variant.'
    : trials > 36 ? 'Reduce variants, cases or repeats to stay within 36 trials.' : ''

  function isCurrent(request: AbortController) {
    return current.current === request
  }

  function handleFailure(error: unknown, fallback: string, key: string | null = null, active = true): ReviewFailureKind {
    const kind = classifyReviewFailure(error, scope.marker, 'POST')
    if (kind === 'expired') {
      abortAll()
      invalidate(true)
      return kind
    }
    if (kind === 'denied' || kind === 'missing') {
      abortAll()
      invalidate(false, error instanceof ReviewRefusal ? error.message : fallback)
      return kind
    }
    if (!active) return kind
    if (kind === 'definitive' && error instanceof ReviewRefusal) {
      setStatus({ text: error.message, key })
      return kind
    }
    setStatus({ text: error instanceof ReviewRefusal && error.reason === 'read_budget_exceeded' ? error.message : fallback, key })
    return kind
  }

  async function preview(form: FormData) {
    if (busy || blocker) return
    const request = startRequest()
    current.current = request
    setBusy(true)
    setStatus({ text: '', key: null })
    setPlan(null)
    setRetryRun(null)
    let problem = 'Enter 0 to 10080 whole human minutes for each round of the selected variants.'
    try {
      const variants = Array.from({ length: count }, (_, i) => ({
        variant_id: form.get('name' + String(i)), version_id: form.get('version' + String(i)),
        ...effort(form.getAll('minutes' + String(i)), cases.length * repeats),
        ...(live ? { profile: form.get('profile' + String(i)) } : { recordings: form.getAll('run' + String(i)) }),
      }))
      if (new Set(variants.map(v => v.variant_id)).size !== count || variants.some(v => v.variant_id === 'code')) {
        setStatus({ text: 'Choose distinct variant names. The name “code” is reserved.', key: null })
        return
      }
      if (variants.some(v => !prefixedId(v.version_id, 'gv_'))) {
        setStatus({ text: 'Enter a graph version ID starting with gv_ for each variant.', key: null })
        return
      }
      const recordings = variants.flatMap(v => 'recordings' in v ? v.recordings : [])
      if (new Set(recordings).size !== recordings.length || recordings.some(id => !prefixedId(id, 'run_'))) {
        setStatus({ text: 'Choose a distinct run ID for every recording across all variants and rounds.', key: null })
        return
      }
      const operation = {
        action: 'matrix_preview', mode: live ? 'live' : 'recorded', repeats, plain, variants,
        cases: cases.map(item => item.value), soft_usd: form.get('budget') || null,
        limits: matrixLimits(live, Number(form.get('parallel'))),
      }
      problem = 'Preview unavailable. Check retention, case pins, matching rules and access to each version.'
      const response = await exchangeReview(scope, request.signal, { key: crypto.randomUUID(), operation })
      problem = 'The preview did not match this benchmark. Refresh review and preview again.'
      if (!isRecord(response.entry) || response.entry.action !== 'matrix_preview'
        || response.entry.run_id !== scope.run || response.entry.version_id !== scope.version) throw new Error()
      const preview = previewMatrix(response.entry.matrix, operation, cases.map(item => item.id))
      const previewExpires = earliestExpiry(null, response.entry)
      if (!request.signal.aborted) {
        if (previewExpires !== null && previewExpires <= Date.now()) {
          setPlan(null)
          setStatus({ text: 'Benchmark preview expired. Refresh review and preview again.', key: null })
        } else {
          setPlan({ operation, preview, key: crypto.randomUUID(), expires: previewExpires })
        }
      }
    } catch (error) {
      if (!request.signal.aborted) {
        handleFailure(error, error instanceof ReviewRefusal ? error.message : problem)
      }
    } finally {
      finishRequest(request)
      if (!request.signal.aborted) setBusy(false)
    }
  }

  async function submitRun(command: PendingRun) {
    if (busy) return
    const request = startRequest()
    current.current = request
    stopKey.current = null
    setBusy(true)
    setPlan(null)
    setRetryRun(null)
    setRunning(command.key)
    setStatus({ text: 'Checking trials…', key: command.key })
    try {
      const response = await exchangeReview(scope, request.signal, command)
      if (!request.signal.aborted && scope.marker === csrfToken()) {
        if (!isRecord(response.entry) || response.entry.run_id !== scope.run || response.entry.version_id !== scope.version
          || response.entry.action !== 'matrix_run' || response.entry.key !== command.key || !isRecord(response.entry.matrix)) {
          throw new Error()
        }
        markFinished(response.entry)
        setRetryRun(null)
        setStatus({ text: '', key: null })
        refresh()
      }
    } catch (error) {
      if (!request.signal.aborted) {
        const kind = classifyReviewFailure(error, scope.marker, 'POST')
        if (isStopped(command.key) && kind !== 'expired' && kind !== 'denied' && kind !== 'missing') {
          setRetryRun(null)
          setStatus({ text: '', key: null })
          refresh()
        } else {
          const outcome = handleFailure(error, 'Execution unconfirmed. Refresh review to inspect saved trials before retrying.', command.key)
          if (outcome === 'transient') setRetryRun(command)
        }
      }
    } finally {
      finishRequest(request)
      if (!request.signal.aborted) {
        stopKey.current = null
        setBusy(false)
        setRunning('')
      }
    }
  }

  async function execute(plan: Plan, accept: boolean, authorize: boolean) {
    if (busy || plan.preview.issues.length || (plan.preview.mode === 'live') !== authorize
      || (!accept && (plan.preview.budget === 'unknown' || plan.preview.budget === 'over'))) return
    await submitRun({ key: plan.key, operation: { ...plan.operation,
      action: 'matrix_run', plan_digest: plan.preview.digest, accept_unknown_or_over: accept, authorize_spend: authorize } })
  }

  function clearStop(target: string) {
    if (stopKey.current?.benchmark === target) stopKey.current = null
  }

  async function stop() {
    const runRequest = current.current
    if (!runRequest || !running) return
    const target = running
    if (stopKey.current?.benchmark !== target) {
      stopKey.current = { benchmark: target, key: crypto.randomUUID() }
    }
    const command = { key: stopKey.current.key, operation: { action: 'stop', benchmark_key: target } }
    const stopRequest = startRequest()
    try {
      const response = await exchangeReview(scope, stopRequest.signal, command)
      if (!stopRequest.signal.aborted && scope.marker === csrfToken()) {
        if (!isRecord(response.entry) || response.entry.run_id !== scope.run || response.entry.version_id !== scope.version
          || response.entry.action !== 'stop' || response.entry.benchmark_key !== target) {
          throw new Error()
        }
        markStopped(target, response.entry)
        clearStop(target)
        if (isCurrent(runRequest)) {
          setStatus(currentStatus => currentStatus.key === target ? { text: '', key: null } : currentStatus)
        }
        refresh()
      }
    } catch (error) {
      if (!stopRequest.signal.aborted) {
        const outcome = handleFailure(error, 'Stop unconfirmed. Refresh review to check progress.', target, isCurrent(runRequest))
        if (outcome !== 'transient') clearStop(target)
      }
    } finally {
      finishRequest(stopRequest)
    }
  }

  const info = plan?.preview
  return <details className="benchmark-builder">
    <summary>Build a Quality vs Cost benchmark</summary>
    <p>Compare the same reviewed inputs. The first variant sets the baseline.</p>
    <datalist id={choices}>{sample.map(id => <option key={id} value={id} />)}</datalist>
    <form onChange={() => { stopKey.current = null; setPlan(null); setRetryRun(null); setStatus({ text: '', key: null }) }} onSubmit={event => {
      event.preventDefault()
      void preview(new FormData(event.currentTarget))
    }}>
      <fieldset disabled={busy}>
        <legend>Cases and limits</legend>
        <label>Reviewed case files from Git<input type="file" accept=".json" multiple required onChange={event => {
          const files = Array.from(event.target.files ?? [])
          setCases([])
          setBusy(true)
          setStatus({ text: '', key: null })
          void reviewed(files, scope).then(setCases).catch(() => {
            setStatus({ text: 'Select up to eight distinct reproducible cases for this version, including the current run (60,000 bytes total).', key: null })
          }).finally(() => { setBusy(false) })
        }} /></label>
        <label>Evidence<select value={live ? 'live' : 'recorded'} onChange={event => { setLive(event.target.value === 'live') }}>
          <option value="recorded">Recorded only</option><option value="live" disabled={!profiles.length}>Live inference</option>
        </select></label>
        <label>Variants<select value={count} onChange={event => { setCount(Number(event.target.value)) }}>
          {[1, 2, 3, 4, 5, 6].map(n => <option key={n}>{n}</option>)}
        </select></label>
        <label>Repeats<select value={repeats} onChange={event => { setRepeats(Number(event.target.value)) }}>
          {[1, 2, 3, 4, 5, 6].map(n => <option key={n}>{n}</option>)}
        </select></label>
        <label>Parallel trials<select name="parallel" defaultValue="1">{[1, 2, 3, 4].map(n => <option key={n}>{n}</option>)}</select></label>
        <label>Soft limit USD<input name="budget" inputMode="decimal" placeholder="Optional" pattern="(0|[1-9][0-9]{0,13})([.][0-9]{0,9}[1-9])?" title="USD without leading or trailing zeros, up to 10 decimal places" /></label>
        <label><input type="checkbox" name="plain" checked={plain} onChange={event => { setPlain(event.target.checked) }} />
          {constant ? 'Include constant baseline · ' + constant : cases.length ? 'Include plain code' : 'Include plain baseline'}</label>
      </fieldset>
      {!profiles.length && <p>Live inference needs a configured benchmark provider. No profiles available for this run.</p>}
      <p>{live ? 'Live trials send the full reviewed parameters and graph prompt to the chosen provider. Preview makes no calls.'
        : 'Recorded outputs · Model unverified · No live calls. Use a different run for every slot.'}</p>
      {cases.length > 0 && <p>Cases · {cases.map(item => item.id).join(', ')}
        {plain && ' · Human minutes apply only to graph variants.'}</p>}
      {Array.from({ length: count }, (_, i) => <fieldset key={i} disabled={busy}>
        <legend>{i === 0 ? 'Baseline' : 'Variant ' + String(i + 1)}</legend>
        <label>Name<input name={'name' + String(i)} required maxLength={64} pattern="[a-zA-Z0-9][a-zA-Z0-9._\-]{0,63}" defaultValue={i === 0 ? 'baseline' : 'variant-' + String(i + 1)} /></label>
        <label>Graph version<input name={'version' + String(i)} required readOnly={i === 0} defaultValue={scope.version} /></label>
        {live ? <label>Model and settings<select name={'profile' + String(i)} required defaultValue={profiles[i]?.name}>
          {profiles.map(item => <option key={item.name} value={item.name}>{item.label}</option>)}
        </select></label> : cases.flatMap(item => Array.from({ length: repeats }, (_, j) =>
          <label key={item.run + String(j)}>{item.id} · Round {j + 1}<input required list={choices} placeholder="Run ID"
            name={'run' + String(i)} defaultValue={!i && !j ? item.run : ''} /></label>))}
        {cases.length > 0 && <Minutes key={String(live) + '/' + String(repeats)} cases={cases} repeats={repeats} index={i} />}
      </fieldset>)}
      <p>{trials} of 36 trials · 10 seconds · {live ? 'One inference per graph trial' : `Up to ${recordingLimit()} per recording`}</p>
      <button disabled={busy || !!blocker}>Preview benchmark</button>
      {blocker && !status.text && <p role="status">{blocker}</p>}
    </form>
    {status.text && <p role="status">{status.text}</p>}
    {retryRun && !busy && <button type="button" onClick={() => { void submitRun(retryRun) }}>
      Retry benchmark with same key
    </button>}
    {running && !cancelledKeys.has(running) && <button type="button" onClick={() => { void stop() }}>Stop benchmark</button>}
    {plan && info && <>
      <p role="status">{info.trials} trials · {info.models} {info.mode === 'live' ? 'planned model calls' : 'recordings · No live calls'}
        {info.plain > 0 && <> · {info.plain} {plainLabel(info.checker).toLowerCase()}</>} · {info.cost === null ? 'Price unknown' : (live ? 'Estimated USD ' : 'Recorded USD ') + info.cost}
        {info.cost === null && info.known !== null && ' · Known USD ' + info.known}{info.budget === 'over' && ' · Over limit'}</p>
      <p className="workflow-context">Checker <code>{info.checker}</code></p>
      {info.issues.length ? <div role="alert">
        {info.hints.map(hint => <p key={hint}>{hint}</p>)}
        <ul>{info.issues.map(issue => <li key={issue}>{issue}</li>)}</ul>
      </div> :
        <form key={plan.key} onSubmit={event => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          void execute(plan, form.has('accept'), form.has('authorize'))
        }}>
          {(info.budget === 'unknown' || info.budget === 'over') && <label><input name="accept" type="checkbox" required />Accept unknown or excess cost</label>}
          {live && <label><input name="authorize" type="checkbox" required />Authorize spend and send graph prompts, full reviewed parameters and output schemas to the configured provider. The soft limit does not cap charges.</label>}
          <button disabled={busy}>{live ? 'Run live benchmark' : 'Check recordings'}</button>
        </form>}
    </>}
  </details>
}

import { useId, useLayoutEffect, useRef, useState } from 'react'
import { previewMatrix, type Profile } from './api/benchmark'
import { exchangeReview, type ReviewScope } from './api/runReview'
import { isRecord, prefixedId, validJsonUnicode } from './api/runEvents'

type Props = { scope: ReviewScope; sample: string[]; profiles: Profile[]; refresh: () => void }
type Plan = { operation: object; preview: ReturnType<typeof previewMatrix>; key: string }
type Example = { id: string; run: string; value: object }

async function reviewed(files: File[], scope: ReviewScope) {
  if (files.reduce((size, file) => size + file.size, 0) > 60000) throw new Error()
  const cases: Example[] = []
  for (const file of files) {
    const value: unknown = JSON.parse(await file.text())
    const items: unknown[] = Array.isArray(value) ? value : [value]
    for (const item of items) {
      if (!isRecord(item) || typeof item.case_id !== 'string' || !prefixedId(item.run_id, 'run_')
        || item.version_id !== scope.version || item.reproducible !== true || !validJsonUnicode(item)) throw new Error()
      cases.push({ id: item.case_id, run: item.run_id, value: item })
    }
  }
  const anchor = cases.findIndex(item => item.run === scope.run)
  if (anchor < 0 || cases.length > 8) throw new Error()
  return [...cases.splice(anchor, 1), ...cases]
}

export default function BenchmarkBuilder({ scope, sample, profiles, refresh }: Props) {
  const [live, setLive] = useState(profiles.length > 0)
  const [count, setCount] = useState(2)
  const [repeats, setRepeats] = useState(1)
  const [cases, setCases] = useState<Example[]>([])
  const [plan, setPlan] = useState<Plan | null>(null)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [running, setRunning] = useState('')
  const current = useRef<AbortController | null>(null)
  const choices = useId()
  useLayoutEffect(() => () => { current.current?.abort() }, [])

  async function preview(form: FormData) {
    const request = new AbortController()
    current.current = request
    setBusy(true)
    setStatus('')
    setPlan(null)
    const operation = {
      action: 'matrix_preview', mode: live ? 'live' : 'recorded', repeats, plain: form.has('plain'),
      cases: cases.map(item => item.value), soft_usd: form.get('budget') || null,
      limits: { max_trials: 36, max_events: 400, max_attempts: 4, timeout_seconds: 10, max_parallel: Number(form.get('parallel')) },
      variants: Array.from({ length: count }, (_, i) => ({
        variant_id: form.get('name' + String(i)), version_id: form.get('version' + String(i)),
        ...(live ? { profile: form.get('profile' + String(i)) } : { recordings: form.getAll('run' + String(i)) }),
      })),
    }
    try {
      const response = await exchangeReview(scope, request.signal, { key: crypto.randomUUID(), operation })
      if (!isRecord(response.entry) || response.entry.version_id !== scope.version) throw new Error()
      const preview = previewMatrix(response.entry.matrix)
      if (preview.mode !== operation.mode) throw new Error()
      if (!request.signal.aborted) setPlan({ operation, preview, key: crypto.randomUUID() })
    } catch {
      if (!request.signal.aborted) setStatus('Preview unavailable. Check the reviewed cases, version IDs, unique names and trial limit.')
    } finally {
      if (!request.signal.aborted) setBusy(false)
    }
  }

  async function execute(plan: Plan, accept: boolean, authorize: boolean) {
    const request = new AbortController()
    current.current = request
    setBusy(true)
    setRunning(plan.key)
    setStatus('Checking trials…')
    try {
      await exchangeReview(scope, request.signal, { key: plan.key, operation: { ...plan.operation,
        action: 'matrix_run', plan_digest: plan.preview.digest, accept_unknown_or_over: accept, authorize_spend: authorize } })
      if (!request.signal.aborted) refresh()
    } catch {
      if (!request.signal.aborted) setStatus('Execution unconfirmed. Refresh review to inspect saved trials before retrying.')
    } finally {
      if (!request.signal.aborted) { setBusy(false); setRunning('') }
    }
  }

  async function stop() {
    const request = current.current
    if (!request) return
    try {
      await exchangeReview(scope, request.signal, { key: crypto.randomUUID(), operation: { action: 'stop', benchmark_key: running } })
      if (!request.signal.aborted) refresh()
    } catch {
      if (!request.signal.aborted) setStatus('Stop unconfirmed. Refresh review to check progress.')
    }
  }

  const info = plan?.preview
  return <details className="benchmark-builder">
    <summary>Build a Quality vs Cost benchmark</summary>
    <p>Compare the same reviewed inputs. The first variant sets the baseline.</p>
    <datalist id={choices}>{sample.map(id => <option key={id} value={id} />)}</datalist>
    <form onChange={() => { setPlan(null) }} onSubmit={event => {
      event.preventDefault()
      void preview(new FormData(event.currentTarget))
    }}>
      <fieldset disabled={busy}>
        <legend>Cases and limits</legend>
        <label>Reviewed case files from Git<input type="file" accept=".json" multiple required onChange={event => {
          const files = Array.from(event.target.files ?? [])
          setCases([])
          setBusy(true)
          setStatus('')
          void reviewed(files, scope).then(setCases).catch(() => {
            setStatus('Select up to eight reviewed cases for this version, including the current run.')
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
        <label>Soft limit USD<input name="budget" inputMode="decimal" placeholder="Optional" /></label>
        <label><input type="checkbox" name="plain" defaultChecked required={count === 1} />Include plain code</label>
      </fieldset>
      {!profiles.length && <p>Live inference needs a configured benchmark provider.</p>}
      {cases.length > 0 && <p>Cases · {cases.map(item => item.id).join(', ')}</p>}
      {Array.from({ length: count }, (_, i) => <fieldset key={i} disabled={busy}>
        <legend>{i === 0 ? 'Baseline' : 'Variant ' + String(i + 1)}</legend>
        <label>Name<input name={'name' + String(i)} required maxLength={64} defaultValue={i === 0 ? 'baseline' : 'variant-' + String(i + 1)} /></label>
        <label>Graph version<input name={'version' + String(i)} required readOnly={i === 0} defaultValue={scope.version} /></label>
        {live ? <label>Model and settings<select name={'profile' + String(i)} required defaultValue={profiles[i]?.name}>
          {profiles.map(item => <option key={item.name} value={item.name}>{item.label}</option>)}
        </select></label> : cases.flatMap(item => Array.from({ length: repeats }, (_, j) =>
          <label key={item.run + String(j)}>{item.id} · Round {j + 1}<input required list={choices} placeholder="Run ID"
            name={'run' + String(i)} defaultValue={!i && !j ? item.run : ''} /></label>))}
      </fieldset>)}
      <p>Up to 36 trials in 10 seconds. Each recording allows 4 attempts and 400 events. Live trials make one inference each.</p>
      <button disabled={busy || !cases.length}>Preview benchmark</button>
    </form>
    {status && <p role="status">{status}</p>}
    {running && <button type="button" onClick={() => { void stop() }}>Stop benchmark</button>}
    {plan && info && <>
      <p>{info.trials} trials · {info.models} model · {info.plain} plain · {info.cost === null ? 'Price unknown' : 'Estimated USD ' + info.cost}
        {info.cost === null && info.known !== null && ' · Known USD ' + info.known}{info.budget === 'over' && ' · Over limit'}</p>
      {info.issues.length ? <ul>{info.issues.map((issue, index) => <li key={index}>{issue}</li>)}</ul> :
        <form key={plan.key} onSubmit={event => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          void execute(plan, form.has('accept'), form.has('authorize'))
        }}>
          {(info.budget === 'unknown' || info.budget === 'over') && <label><input name="accept" type="checkbox" required />Accept unknown or excess cost</label>}
          {live && <label><input name="authorize" type="checkbox" required />Authorize spend and send graph prompts and reviewed inputs to the configured provider</label>}
          <button disabled={busy}>{live ? 'Run live benchmark' : 'Check recordings'}</button>
        </form>}
    </>}
  </details>
}

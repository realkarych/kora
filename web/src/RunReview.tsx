import { createPortal } from 'react-dom'
import { shortId } from './identifiers'
import { restoreFocus } from './runNavigation'
import { useLayoutEffect, useRef, useState } from 'react'
import { benchmarkKind, classifyReviewFailure, earliestExpiry, exchangeReview, isExpired, parseReview, reconcileMatrixRun, reconcileReviewReceipt, reconcileStop, ReviewRefusal, type BenchmarkKind, type Review, type ReviewScope } from './api/runReview'
import { csrfToken } from './api/currentSession'
import { plainLabel, recordingLimit, type Matrix } from './api/benchmark'
import { isRecord } from './api/runEvents'
import { judgeSettings } from './api/judgeSettings'
import AssessmentForm from './AssessmentForm'
import BenchmarkBuilder from './BenchmarkBuilder'
import BenchmarkScatter, { UnscoredComparison, type Axis } from './BenchmarkScatter'
import { HistoryTime } from './HistoryTime'
import { DualAssessment, ProcessTiming, RecurringCause, VariantComparison } from './ProcessReview'
import TaskWait from './TaskWait'
import { useExpiry } from './useExpiry'

type Props = ReviewScope & { slot: HTMLElement | null; visit: (run: string, offset: number) => boolean }
type TerminalRecord = {
  action: 'stop' | 'matrix_run'
  cancelled: boolean
  receipt: Record<string, unknown> | null
  seq: number
  expires: number | null
  expectedKind?: BenchmarkKind
}
type Plan = { cases: unknown[]; plan_digest: string; summary: string; warning: boolean; soft_usd: string | null; expires: number | null }

function matrixSummary(report: Matrix) {
  const others = report.scores.filter(score => score.id !== report.baseline && score.id !== 'code').map(score => score.id)
  const shown = others.slice(0, 2).join(', ')
  const extra = others.length > 2 ? ' +' + String(others.length - 2) : ''
  return shown ? report.baseline + ' vs ' + shown + extra : report.baseline
}

export default function RunReview(scope: Props) {
  const [view, show] = useState<Review | null>(null)
  const [axes, setAxes] = useState(new Map<string, Axis>())
  const [historyOpen, setHistoryOpen] = useState(false)
  const [openMatrices, setOpenMatrices] = useState(() => new Set<string>())
  const [terminalKeys, setTerminalKeys] = useState(() => new Set<string>())
  const [message, inform] = useState('')
  const [judgeSaved, setJudgeSaved] = useState(false)
  const [assessCompleted, setAssessCompleted] = useState(0)
  const [assessOpen, setAssessOpen] = useState(false)
  const [draft, setDraft] = useState('')
  const [plan, setPlan] = useState<Plan | null>(null)
  const [busy, setBusy] = useState(false)
  const owner = useRef<AbortController | null>(null)
  const currentView = useRef<Review | null>(null)
  const requestSeq = useRef(0)
  const terminalBenchmarks = useRef(new Map<string, TerminalRecord>())
  const section = useRef<HTMLElement>(null)
  const restoreHistoryKey = useRef<string | null>(null)
  const queuedRefresh = useRef(false)
  const pendingKeys = useRef(new Map<string, { payload: string; id: string }>())
  useLayoutEffect(() => () => { queuedRefresh.current = false; owner.current?.abort() }, [])
  useLayoutEffect(() => {
    const key = restoreHistoryKey.current
    if (!key) return
    restoreHistoryKey.current = null
    const toggles = section.current?.querySelectorAll<HTMLButtonElement>('button[data-history-key]')
    const match = toggles && Array.from(toggles).find(button => button.dataset.historyKey === key)
    if (match) restoreFocus(match)
  }, [view, historyOpen, openMatrices])

  function setReview(next: Review | null) {
    currentView.current = next
    show(next)
  }

  function expireReview() {
    clearReview(false, 'Evidence expired. Refresh to check what remains available.')
  }

  function syncTerminalKeys() {
    const keys = [...terminalBenchmarks.current.keys()]
    setTerminalKeys(previous => {
      if (previous.size === keys.length && keys.every(item => previous.has(item))) return previous
      return new Set(keys)
    })
  }

  function putTerminal(key: string, record: TerminalRecord) {
    terminalBenchmarks.current.set(key, record)
    if (terminalBenchmarks.current.size > 32) {
      const oldest = terminalBenchmarks.current.keys().next().value
      if (oldest !== undefined && oldest !== key) terminalBenchmarks.current.delete(oldest)
    }
  }

  function rememberTerminal(key: string, record: TerminalRecord) {
    putTerminal(key, record)
    syncTerminalKeys()
  }

  function markCancelled(key: string, entry: Record<string, unknown>, expectedKind?: BenchmarkKind) {
    if (!currentView.current || !currentView.current.operator || scope.marker !== csrfToken()) return
    const entryExpires = earliestExpiry(null, entry)
    const reconciled = reconcileStop(currentView.current, key, entry, undefined, expectedKind)
    if (isExpired(reconciled.expires) || isExpired(entryExpires)) {
      expireReview()
      return
    }
    setReview(reconciled)
    rememberTerminal(key, { action: 'stop', cancelled: true, receipt: entry, seq: ++requestSeq.current, expires: entryExpires, expectedKind })
  }

  function applyReview(next: Review) {
    const latestView = currentView.current
    if (latestView?.operator === true && !next.operator) {
      restoreHistoryKey.current = null
      setHistoryOpen(false)
      setOpenMatrices(previous => previous.size ? new Set() : previous)
      setAxes(previous => previous.size ? new Map() : previous)
      setReview(next)
      return
    }
    const focusedKey = document.activeElement instanceof Element
      ? document.activeElement.closest('[data-benchmark-key]')?.getAttribute('data-benchmark-key') ?? null
      : null
    const previousLatest = latestView?.matrices.find(report => report.state === 'finished')?.key ?? null
    const nextLatest = next.matrices.find(report => report.state === 'finished')?.key ?? null
    const visible = new Set(next.matrices.map(item => item.key))
    const hasOlder = next.matrices.filter(item => item.state === 'finished').length > 1
    const wasFeatured = focusedKey !== null && latestView !== null
      && latestView.matrices.some(report => report.key === focusedKey
        && (report.state !== 'finished' || report.key === previousLatest))
    const movedFocused = wasFeatured && focusedKey !== nextLatest
      && next.matrices.some(item => item.key === focusedKey && item.state === 'finished')
    if (!hasOlder) {
      restoreHistoryKey.current = null
      setHistoryOpen(false)
    } else if (movedFocused) {
      restoreHistoryKey.current = focusedKey
      setHistoryOpen(true)
    }
    setOpenMatrices(previous => {
      const retained = new Set([...previous].filter(key => visible.has(key)))
      if (movedFocused) retained.add(focusedKey)
      return retained.size === previous.size && !movedFocused ? previous : retained
    })
    setAxes(previous => {
      const retained = new Map([...previous].filter(([key]) => visible.has(key)))
      return retained.size === previous.size ? previous : retained
    })
    setReview(next)
  }

  function markFinished(entry: Record<string, unknown>) {
    if (!currentView.current || !currentView.current.operator || scope.marker !== csrfToken()) return
    if (typeof entry.key !== 'string') throw new Error()
    const key = entry.key
    const entryExpires = earliestExpiry(null, entry)
    const settled = terminalBenchmarks.current.has(key)
    const reconciled = reconcileMatrixRun(currentView.current, key, entry, undefined, settled)
    if (isExpired(reconciled.expires) || isExpired(entryExpires)) {
      expireReview()
      return
    }
    applyReview(reconciled)
    const completed = reconciled.matrices.find(report => report.key === key)
    const incomingTerminal = isRecord(entry.matrix) && entry.matrix.state !== 'running'
    if (!settled && incomingTerminal && completed && completed.state !== 'running') {
      rememberTerminal(key, {
        action: 'matrix_run',
        cancelled: completed.state === 'cancelled',
        receipt: entry,
        seq: ++requestSeq.current,
        expires: entryExpires,
      })
    }
  }

  function isSettled(key: string) {
    return terminalBenchmarks.current.has(key)
      || (currentView.current?.matrices.some(report => report.key === key && report.state !== 'running') ?? false)
  }

  function clearCancelled() {
    terminalBenchmarks.current.clear()
    setTerminalKeys(previous => previous.size ? new Set() : previous)
  }

  function clearReview(expired = false, notice?: string) {
    owner.current?.abort()
    owner.current = null
    restoreHistoryKey.current = null
    queuedRefresh.current = false
    pendingKeys.current.clear()
    clearCancelled()
    setBusy(false)
    setReview(null)
    setDraft('')
    setPlan(null)
    setHistoryOpen(false)
    setOpenMatrices(new Set())
    setAxes(new Map())
    if (expired) scope.expire()
    else if (notice !== undefined) inform(notice)
  }

  function toggleMatrix(key: string) {
    setOpenMatrices(previous => {
      const next = new Set(previous)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  function requestRefresh() {
    if (owner.current) queuedRefresh.current = true
    else void load(undefined, true)
  }

  useExpiry(view?.expires, expireReview, view)
  useExpiry(plan?.expires, () => {
    setPlan(active => active === plan ? null : active)
    inform('Comparison preview expired. Refresh review and preview again.')
  }, plan)

  const reviewScope: ReviewScope = {
    ...scope,
    onAccessLost: () => { clearReview(false, 'Check Operator and transcript access.'); scope.onAccessLost() },
  }

  async function load(operation?: object, background = false) {
    if (owner.current) return
    const request = new AbortController()
    owner.current = request
    setBusy(true)
    const action = isRecord(operation) && typeof operation.action === 'string' ? operation.action : ''
    const slot = (action === 'confirm' || action === 'reject') && isRecord(operation) && typeof operation.cause_id === 'string'
      ? 'decision:' + operation.cause_id : action
    if (!background) {
      setJudgeSaved(false)
      inform('')
      if (action !== 'benchmark') setPlan(null)
      setDraft('')
    }
    let inPost = Boolean(operation)
    let savedEntry = false
    try {
      if (operation) {
        const payload = JSON.stringify(operation)
        let activeKey = pendingKeys.current.get(slot)
        if (activeKey?.payload !== payload) {
          activeKey = { payload, id: crypto.randomUUID() }
          pendingKeys.current.set(slot, activeKey)
        }
        const response = await exchangeReview(reviewScope, request.signal, { key: activeKey.id, operation }, currentView.current?.settings)
        if (request.signal.aborted) return
        if (action === 'judge_settings') {
          const reconciled = reconcileReviewReceipt(reviewScope, currentView.current, action, operation, response)
          if (!reconciled) judgeSettings(response.judge_settings)
          pendingKeys.current.delete(slot)
          savedEntry = true
          setJudgeSaved(true)
          setAssessOpen(true)
          if (reconciled) setReview(reconciled)
          inform('AI judge settings saved.')
        } else if (isRecord(response.draft) && response.draft.run_id === scope.run && response.draft.version_id === scope.version) {
          pendingKeys.current.delete(slot)
          setDraft(JSON.stringify(response.draft, null, 2))
          setAssessOpen(true)
        } else if (isRecord(response.entry) && response.entry.run_id === scope.run && response.entry.version_id === scope.version) {
          const report = response.entry.comparison
          if (isRecord(report) && report.state === 'preview' && typeof report.plan_digest === 'string'
            && /^[a-f0-9]{64}$/u.test(report.plan_digest) && report.live_calls === 0 && report.mode === 'recorded'
            && typeof report.checker === 'string' && ['unknown', 'over', 'within', 'unset'].includes(String(report.budget))
            && action === 'preview' && isRecord(operation) && Array.isArray(operation.cases)) {
            pendingKeys.current.delete(slot)
            const previewExpires = earliestExpiry(null, response.entry)
            if (previewExpires !== null && previewExpires <= Date.now()) {
              setPlan(null)
              inform('Comparison preview expired. Refresh review and preview again.')
            } else {
              setPlan({ cases: operation.cases, soft_usd: typeof operation.soft_usd === 'string' ? operation.soft_usd : null, plan_digest: report.plan_digest, warning: report.budget === 'unknown' || report.budget === 'over', expires: previewExpires,
                summary: String(report.trials) + ' checks · ' + String(report.without_model) + ' ' + plainLabel(report.checker).toLowerCase() + ' · No live calls · Model unverified · '
                  + (typeof report.usd_estimate === 'string' ? 'Recorded cost USD ' + report.usd_estimate : 'Price unknown')
                  + (report.budget === 'over' ? ' · Over the requested threshold' : '') })
            }
          } else {
            if (action === 'preview') throw new Error()
            const stopKind = action === 'stop' && isRecord(operation) && typeof operation.benchmark_key === 'string' && currentView.current
              ? benchmarkKind(currentView.current, operation.benchmark_key) ?? undefined : undefined
            const reconciled = reconcileReviewReceipt(reviewScope, currentView.current, action, operation, response)
            pendingKeys.current.delete(slot)
            if (reconciled?.expires !== null && reconciled?.expires !== undefined && reconciled.expires <= Date.now()) {
              expireReview()
              return
            }
            if (reconciled) setReview(reconciled)
            if (action === 'stop' && isRecord(operation) && typeof operation.benchmark_key === 'string') {
              markCancelled(operation.benchmark_key, response.entry, stopKind)
            }
            savedEntry = true
            if (action === 'assess') setAssessCompleted(count => count + 1)
            setPlan(null)
            inform('Review saved. Release remains manual.')
          }
        } else throw new Error()
        inPost = false
      }
      const startedAt = ++requestSeq.current
      const data = await exchangeReview(reviewScope, request.signal)
      if (!request.signal.aborted) {
        let next = parseReview(scope, data)
        let reconciled = false
        for (const [pendingSlot, pending] of pendingKeys.current) {
          if (next.entryKeys.includes(pending.id)) {
            pendingKeys.current.delete(pendingSlot)
            reconciled = true
            if (pendingSlot === 'assess') setAssessCompleted(count => count + 1)
          }
        }
        if (reconciled && !savedEntry) inform('Saved review entry confirmed. Release remains manual.')
        if (!next.operator) {
          pendingKeys.current.clear()
          clearCancelled()
          setDraft('')
          setPlan(null)
        } else {
          const now = Date.now()
          const hasBenchmarks = next.matrices.length > 0 || next.running.length > 0
            || next.unscored.length > 0 || next.comparisons.length > 0
          for (const [benchKey, record] of [...terminalBenchmarks.current.entries()]) {
            if (record.expires !== null && record.expires <= now) {
              terminalBenchmarks.current.delete(benchKey)
              continue
            }
            const stale = next.running.includes(benchKey)
              || next.matrices.some(item => item.key === benchKey && item.state === 'running')
              || next.unscored.some(item => item.key === benchKey && item.state === 'running')
              || next.comparisons.some(item => item.key === benchKey && /^Manual release · running · /u.test(item.decision))
            const present = next.running.includes(benchKey)
              || next.matrices.some(item => item.key === benchKey)
              || next.unscored.some(item => item.key === benchKey)
              || next.comparisons.some(item => item.key === benchKey)
            if (record.seq > startedAt) {
              if ((stale || !present) && record.receipt !== null) {
                next = record.action === 'matrix_run'
                  ? reconcileMatrixRun(next, benchKey, record.receipt)
                  : reconcileStop(next, benchKey, record.receipt, undefined, record.expectedKind)
              }
            } else if (!hasBenchmarks || !present) {
              terminalBenchmarks.current.delete(benchKey)
            } else if (stale && record.receipt !== null) {
              next = record.action === 'matrix_run'
                ? reconcileMatrixRun(next, benchKey, record.receipt)
                : reconcileStop(next, benchKey, record.receipt, undefined, record.expectedKind)
            }
          }
          for (const key of [
            ...next.matrices.filter(report => report.state === 'cancelled').map(report => report.key),
            ...next.unscored.filter(report => report.state === 'cancelled').map(report => report.key),
            ...next.comparisons.filter(report => /^Manual release · cancelled · /u.test(report.decision)).map(report => report.key),
          ]) {
            if (!terminalBenchmarks.current.has(key)) {
              putTerminal(key, { action: 'stop', cancelled: true, receipt: null, seq: startedAt, expires: next.expires })
            }
          }
          syncTerminalKeys()
          if (next.expires !== null && next.expires <= Date.now()) {
            expireReview()
            return
          }
        }
        applyReview(next)
      }
    } catch (error) {
      if (!request.signal.aborted) {
        const kind = classifyReviewFailure(error, scope.marker, inPost ? 'POST' : 'GET')
        if (kind === 'expired') {
          clearReview(true)
          return
        }
        if (kind === 'denied' || kind === 'missing') {
          clearReview(false, error instanceof ReviewRefusal ? error.message : 'Review unavailable. Check your access and retry.')
          return
        }
        if (inPost && kind === 'definitive') pendingKeys.current.delete(slot)
        const latestView = currentView.current
        const fresh = latestView !== null && (latestView.expires === null || latestView.expires > Date.now())
        const keepView = fresh && (kind === 'transient' || kind === 'definitive')
        if (!keepView) {
          queuedRefresh.current = false
          pendingKeys.current.clear()
          clearCancelled()
          setReview(null)
          setDraft('')
          setPlan(null)
          setHistoryOpen(false)
          setOpenMatrices(new Set())
          setAxes(new Map())
        }
        inform(savedEntry && kind === 'transient'
          ? (action === 'judge_settings'
            ? 'AI judge settings saved, but refreshing the review failed. Choose Refresh review to sync the latest run evidence.'
            : 'Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.')
          : error instanceof ReviewRefusal && (!inPost || kind === 'definitive'
            || error.reason === 'read_budget_exceeded'
            || action === 'preview' || action === 'draft') ? error.message
          : inPost && action === 'preview' ? 'Comparison preview unavailable. Check case pins, matching inputs and the two versions.'
          : inPost && action === 'draft' ? 'Case draft unavailable. Refresh review and retry.'
          : inPost && action === 'judge_settings' ? 'AI judge settings outcome unknown. Refresh review to check the current settings before retrying.'
          : inPost && action === 'stop' ? 'Stop unconfirmed. Refresh review to check progress.'
          : inPost ? 'Action outcome unknown. The server may have saved an entry. Choose Refresh review before retrying.'
          : keepView ? 'Refresh failed. Your form entries were kept. Choose Refresh review to check current evidence.'
          : 'Review unavailable. Check your access and retry.')
      }
    } finally {
      if (owner.current === request) {
        owner.current = null
        if (!request.signal.aborted) setBusy(false)
      }
      if (!request.signal.aborted && queuedRefresh.current && scope.marker === csrfToken()) {
        queuedRefresh.current = false
        void load(undefined, true)
      }
    }
  }

  const benchmark = view?.finished.find(item => item.digest === plan?.plan_digest)
  const latestCompleted = view?.matrices.find(report => report.state === 'finished')?.key ?? null
  const featuredMatrices = view?.matrices.filter(report => report.state !== 'finished' || report.key === latestCompleted) ?? []
  const olderMatrices = view?.matrices.filter(report => report.state === 'finished' && report.key !== latestCompleted) ?? []
  const settledKeys = new Set([
    ...terminalKeys,
    ...(view?.matrices.filter(report => report.state !== 'running').map(report => report.key) ?? []),
  ])

  const title = useRef<HTMLHeadingElement>(null)
  const [opened, open] = useState(false)
  useLayoutEffect(() => {
    if (opened) restoreFocus(title.current)
  }, [opened])

  if (!opened) return scope.slot && createPortal(<button type="button" onClick={() => {
    open(true)
    void load()
  }}>Task waits and process review</button>, scope.slot)
  return <section className="process-review" ref={section}>
    <h2 ref={title} tabIndex={-1}>Task waits and process review</h2>
    <button type="button" disabled={busy} onClick={() => { void load() }}>Refresh review</button>
    <button type="button" disabled={busy} onClick={() => {
      open(false)
      clearReview(false, '')
      setAssessOpen(false)
      restoreFocus(document.getElementById('more-actions'))
    }}>Close process review</button>
    {(busy || message) && <p role="status">{busy ? 'Checking run evidence…' : message}</p>}
    {view && <>
      <h3>{view.waits.length ? <>Pending task waits ({view.waits.length}) · {view.waits.filter(wait => wait.reason === 'review').length} for review</>
        : 'No pending task waits.'}</h3>
      {view.waits.map(wait => <TaskWait key={wait.step} {...wait} />)}
      <p className="workflow-context"><bdi>{view.graph}</bdi> · <code>{scope.version}</code> · {view.unavailable
        ?? (view.outcomes ? 'Expected outcomes supplied by this version.' : 'Built-in review check.')}</p>
      {view.operator && <BenchmarkBuilder
        scope={reviewScope}
        sample={view.sample} profiles={view.profiles} knownKeys={view.entryKeys}
        settledKeys={settledKeys}
        isSettled={isSettled}
        markStopped={(key, entry) => { markCancelled(key, entry, 'matrix') }}
        markFinished={markFinished}
        refresh={requestRefresh} invalidate={clearReview} />}
      {featuredMatrices.map(report => <BenchmarkScatter key={report.key} report={report} axis={axes.get(report.key)}
        setAxis={axis => { setAxes(previous => new Map(previous).set(report.key, axis)) }} />)}
      {olderMatrices.length > 0 && <details className="benchmark-history" open={historyOpen}
        onToggle={event => { setHistoryOpen(event.currentTarget.open) }}>
        <summary>Older completed Quality vs Cost results ({olderMatrices.length})</summary>
        {historyOpen && <ul className="benchmark-history-list">{olderMatrices.map(report => {
          const expanded = openMatrices.has(report.key)
          return <li key={report.key}>
            <button type="button" data-history-key={report.key} aria-expanded={expanded} onClick={() => { toggleMatrix(report.key) }}>
              <span className="benchmark-history-head">
                {report.at && <HistoryTime timestamp={report.at} />}
                <strong><bdi>{matrixSummary(report)}</bdi></strong>
              </span>
              <span className="benchmark-history-meta">{report.mode === 'live' ? 'Live' : 'Recorded'} · {report.state} · {report.completed}/{report.trials} trials · {report.scores.length} variants</span>
              <span className="benchmark-history-foot">
                <code title={report.key}><bdi>{report.key}</bdi></code>
                <span>{expanded ? 'Hide plot' : 'Show plot'}</span>
              </span>
            </button>
            {expanded && <BenchmarkScatter report={report} axis={axes.get(report.key)}
              setAxis={axis => { setAxes(previous => new Map(previous).set(report.key, axis)) }} />}
          </li>
        })}</ul>}
      </details>}
      <ProcessTiming {...view.timing} />
      <details>
        <summary>Recent runs on this version · {view.sample.length}</summary>
        <p>{view.spend}</p>
        {view.steps.map(step => <p key={step}>{step}</p>)}
        {view.sample.filter(id => id !== scope.run).map(id => <button key={id} type="button" title={id} disabled={busy}
          onClick={() => scope.visit(id, window.scrollY)}>{shortId(id, view.sample)}</button>)}
      </details>
      {view.operator && <details open={assessOpen} onToggle={event => { setAssessOpen(event.currentTarget.open) }}>
        <summary>Evaluate this run or prepare a case</summary>
        <h3>Evaluate this run</h3>
        <AssessmentForm key={scope.run} view={view} busy={busy} saved={judgeSaved} assessCompleted={assessCompleted} submit={operation => { void load(operation) }} />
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
          <label>Optional USD threshold<input name="soft_usd" inputMode="decimal" disabled={busy} onChange={() => { setPlan(null) }} /></label>
          <button disabled={busy}>Preview comparison</button>
        </form>
      </details>}
      {view.operator && plan && <><p>{plan.summary}</p><button type="button" disabled={busy}
          onClick={() => { void load({ action: 'benchmark', cases: plan.cases, soft_usd: plan.soft_usd, plan_digest: plan.plan_digest, accept_unknown_or_over: plan.warning }) }}>
          {plan.warning ? 'Accept cost warning and compare' : 'Compare recordings'}</button></>}
      {view.operator && view.running.filter(id => !terminalKeys.has(id)).map(id => <button type="button" key={id} disabled={busy}
        onClick={() => { void load({ action: 'stop', benchmark_key: id }) }}>Stop comparison {id}</button>)}
      {view.unscored.map(report => <UnscoredComparison key={report.key} report={report} />)}
      {view.comparisons.map(({ key: benchmarkKey, ...row }) => <VariantComparison key={benchmarkKey} {...row} />)}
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

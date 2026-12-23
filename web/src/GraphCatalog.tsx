import Icon from './Icon'
import Experiments from './Experiments'
import EvaluationPanel from './Evaluations'
import ReleaseCandidates from './ReleaseCandidates'
import { useNavigationLock } from './navigationLock'
import { useCallback, useImperativeHandle, useLayoutEffect, useRef, useState, type Ref } from 'react'
import { flushSync } from 'react-dom'
import { csrfToken } from './api/currentSession'
import type { LaunchableGraph } from './api/generated/run-events'
import { graphRequest, type Browse, type GraphView, type Submission } from './api/graphs'
import { localMessages } from './historyFailure'
import { rememberRecheck, restoreFocus } from './runNavigation'
import GraphParameters, { type Draft } from './GraphParameters'

export type LeaveGraph = (button: HTMLButtonElement, proceed: () => void) => void
type Props = {
  ref: Ref<LeaveGraph>
  initialGraph?: string; namespace: string; marker: string; expire: () => void; close: () => void; visit: (run: string) => boolean
  runs: (graph: string) => void
}
type Failure = Extract<GraphView, { kind: 'api-error' | 'client-error' | 'access-error' }>
type Exit = 'graphs' | 'reload' | 'session' | { proceed: () => void }
type Outcome = { kind: 'pending' } | { kind: 'unknown'; retry: Submission; failure: Failure }
  | { kind: 'skipped' } | { kind: 'unconfirmed' } | Extract<Failure, { kind: 'api-error' }>

function interrupted(result: GraphView) {
  return result.kind === 'client-error' || (result.kind === 'api-error' && result.status >= 500)
}

function FailureMessage({ failure, starting }: { failure: Failure; starting: boolean }) {
  const code = failure.kind === 'api-error' ? failure.error.error.code
    : failure.kind === 'access-error' ? 'HTTP ' + String(failure.status) : failure.code
  const messages: Record<string, string> = {
    API001: starting ? 'This release is no longer available.' : 'This graph or catalog is unavailable.',
    API002: starting ? 'Kora could not accept this run. Check capacity and try again later.' : 'The graph read exceeded its limit.',
    API003: starting ? 'Kora rejected the inputs. Check the published schema.' : 'Reload the graph list from the first page.',
    API004: 'This request key belongs to a different submission.',
    API005: starting ? 'Check Operator access, the graph account and worker availability.' : 'You no longer have access to these graphs.',
    API011: !starting && failure.kind === 'api-error' && failure.status === 503
      ? 'The graph service is temporarily busy. Try again in a moment.' : 'The service is unavailable.',
  }
  const message = failure.kind === 'client-error' ? localMessages[failure.code]
    : messages[failure.status === 403 ? 'API005' : code] ?? 'The request failed.'
  return <div role="alert" tabIndex={-1} id={starting ? 'input-error' : undefined}><p><code>{code}</code> {message}</p>
    {failure.kind === 'api-error' && failure.validation && <p><bdi>{failure.validation.message}</bdi></p>}
    {failure.requestId && <p>Request <code>{failure.requestId}</code></p>}
    {failure.kind === 'api-error' && failure.errorRequestId && failure.errorRequestId !== failure.requestId
      && <p>Error request <code>{failure.errorRequestId}</code></p>}
  </div>
}

export default function GraphCatalog({ ref, initialGraph, namespace, marker, expire, close, visit, runs }: Props) {
  const [filter, setFilter] = useState('')
  const [unconfirmedEvaluation, setUnconfirmedEvaluation] = useState(false)
  const warnEvaluation = useCallback(() => { setUnconfirmedEvaluation(true) }, [])
  const [unconfirmedTrial, setUnconfirmedTrial] = useState(false)
  const warnTrial = useCallback(() => { setUnconfirmedTrial(true) }, [])
  const panel = useRef<HTMLElement>(null)
  const refreshAfterStart = useRef(false)
  const focusRejection = useRef(false)
  const recheck = useRef<{ restore: () => void; viewerVersion?: string } | null>(null)
  const [position, setPosition] = useState<string | null>(null)
  const [selected, setSelected] = useState<LaunchableGraph | string | null>(initialGraph ?? null)
  const [view, setView] = useState<GraphView | { kind: 'refused'; failure: Failure } | null>(null)
  const [draft, setDraft] = useState<Draft>(new Map())
  const [leaving, setLeaving] = useState<Exit | null>(null)
  const keep = useRef<HTMLButtonElement>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const [outcome, setOutcome] = useState<Outcome | null>(null)
  const request = useRef<AbortController | null>(null)
  const title = useRef<HTMLHeadingElement>(null)
  const failure = view?.kind === 'refused' ? view.failure
    : outcome?.kind === 'unknown' ? outcome.failure : outcome?.kind === 'api-error' ? outcome : null
  const pending = outcome?.kind === 'pending'
  useNavigationLock(pending)
  const locked = pending || outcome?.kind === 'unknown' || outcome?.kind === 'unconfirmed'
  const question = outcome?.kind === 'unknown' ? 'The run may have started. Discard the draft and lose the option to retry this request?'
    : Array.from(draft.values()).some(text => text.length > 0) ? 'Discard unsaved parameter values?' : null

  const pinned = useRef<LaunchableGraph | null>(null)
  const current = useCallback(() => {
    if (marker === csrfToken()) return true
    expire()
    return false
  }, [expire, marker])

  const read = useCallback(async (action: Browse) => {
    if (!current()) return
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    setView(null)
    let result = await graphRequest(namespace, action, marker, controller.signal)
    if (request.current !== controller || !current()) return
    if (result.kind === 'changed' && action.kind === 'details' && pinned.current
      && result.currentDefault.graph_version_id !== action.selected.graph_version_id) {
      const { currentDefault } = result
      result = await graphRequest(namespace, { ...action, pinned: true }, marker, controller.signal)
      if (request.current !== controller || !current()) return
      if (result.kind === 'release') result = { ...result, currentDefault }
    }
    request.current = null
    if ('status' in result && result.status === 401) { expire(); return }
    if ('status' in result && result.status === 403) setFilter('')
    const lostAccess = ('status' in result && result.status === 403) || (result.kind === 'release' && result.access === 'denied')
    if (lostAccess) {
      setLeaving(null)
      setDraft(new Map())
      setOutcome(previous => previous?.kind === 'unknown' || previous?.kind === 'unconfirmed'
        ? { kind: 'unconfirmed' } : null)
    }
    if (result.kind === 'release') {
      const { graph, number, graph_version_id } = result.details
      pinned.current = { graph, number, graph_version_id }
    }
    setView(result)
  }, [current, expire, marker, namespace])

  const refresh = useCallback(() => {
    const release = typeof selected === 'string' ? pinned.current : selected
    if (release) void read({ kind: 'details', selected: release })
    else if (typeof selected === 'string') void read({ kind: 'default', graph: selected })
    else void read({ kind: 'list', position })
  }, [position, read, selected])

  useLayoutEffect(() => {
    title.current?.focus()
    let live = true
    queueMicrotask(() => { if (live) refresh() })
    return () => {
      live = false
      request.current?.abort()
      request.current = null
    }
  }, [refresh])

  useLayoutEffect(() => {
    const focus = () => {
      if (document.visibilityState !== 'visible' || !current()) return
      if (pending) {
        refreshAfterStart.current = true
        return
      }
      if (panel.current) recheck.current ??= {
        restore: rememberRecheck(panel.current),
        viewerVersion: view?.kind === 'release' && view.access === 'denied' ? view.details.graph_version_id : undefined,
      }
      flushSync(refresh)
    }
    window.addEventListener('focus', focus)
    document.addEventListener('visibilitychange', focus)
    return () => {
      window.removeEventListener('focus', focus)
      document.removeEventListener('visibilitychange', focus)
    }
  }, [current, pending, refresh, view])

  useLayoutEffect(() => {
    if (!view) return
    const moved = recheck.current && document.activeElement !== document.body
    if (recheck.current) {
      if (view.kind === 'page' || (view.kind === 'release'
        && (view.access !== 'denied' || recheck.current.viewerVersion === view.details.graph_version_id))) recheck.current.restore()
      else if (!moved) title.current?.focus()
      recheck.current = null
    }
    if (!failure || moved) focusRejection.current = false
    if (!focusRejection.current) return
    const alert = panel.current?.querySelector<HTMLElement>('#input-error')
    if (!alert) return
    focusRejection.current = false
    alert.scrollIntoView({ block: 'nearest' })
    restoreFocus(panel.current?.querySelector<HTMLElement>('[aria-invalid="true"]') ?? alert)
  }, [failure, view])

  useLayoutEffect(() => {
    if (leaving) restoreFocus(keep.current)
  }, [leaving])

  useLayoutEffect(() => {
    if (!question || !('navigation' in window)) return
    const guard = (event: NavigateEvent) => {
      if (event.navigationType === 'traverse' && event.cancelable && !window.confirm(question)) event.preventDefault()
    }
    window.navigation.addEventListener('navigate', guard)
    return () => { window.navigation.removeEventListener('navigate', guard) }
  }, [question])

  function leave(destination: Exit, button?: HTMLButtonElement) {
    if (pending || !current()) return
    if (button && question) {
      opener.current = button
      setLeaving(destination)
      return
    }
    if (typeof destination === 'object') destination.proceed()
    else if (destination === 'session') close()
    else browse(destination === 'reload' ? null : position)
  }

  useImperativeHandle(ref, () => (button, proceed) => { leave({ proceed }, button) })

  function keepEditing() {
    setLeaving(null)
    queueMicrotask(() => { restoreFocus(opener.current) })
  }

  function browse(next: string | null, graph: LaunchableGraph | null = null) {
    if (!current() || outcome?.kind === 'pending') return
    recheck.current = null
    pinned.current = null
    setLeaving(null)
    setDraft(new Map())
    setOutcome(null)
    setView(null)
    if (position === next && selected === graph) refresh()
    else {
      setSelected(graph)
      setPosition(next)
    }
  }

  async function start(action: Submission) {
    if (!current() || request.current || view?.kind !== 'release' || view.access !== 'request') return
    const controller = new AbortController()
    request.current = controller
    const submittedFrom = document.activeElement
    setLeaving(null)
    setOutcome({ kind: 'pending' })
    const result = await graphRequest(namespace, action, marker, controller.signal)
    if (request.current !== controller || !current()) return
    request.current = null
    const revalidate = refreshAfterStart.current
    refreshAfterStart.current = false
    if (result.kind === 'accepted') {
      if (!visit(result.run)) window.location.assign(`/console/runs/${namespace}/${result.run}`)
      return
    }
    if ('status' in result && result.status === 401) { expire(); return }
    focusRejection.current = document.activeElement === submittedFrom || document.activeElement === document.body
    if (result.kind === 'client-error' || (result.kind === 'api-error' && result.status >= 500)) {
      setOutcome({ kind: 'unknown', retry: action, failure: result })
    } else if ('status' in result && (outcome?.kind === 'unknown' || result.status === 403 || result.status === 404)) {
      setDraft(new Map())
      setView({ kind: 'refused', failure: result })
      setOutcome(outcome?.kind === 'unknown' || result.status === 403 ? { kind: 'unconfirmed' } : null)
      return
    } else if (result.kind === 'api-error' || result.kind === 'skipped') {
      setOutcome(result)
    }
    if (revalidate) {
      if (panel.current) recheck.current = { restore: rememberRecheck(panel.current) }
      refresh()
    }
  }

  const currentDefault = view?.kind === 'release' ? view.currentDefault : undefined
  const query = filter.trim().toLowerCase()
  const matches = view?.kind === 'page' ? view.page.items.filter(item => item.graph.toLowerCase().includes(query)) : []

  return <section ref={panel} className="graph-catalog" data-release={!!selected} aria-labelledby="graph-title" data-personal="">
    <div className="graph-toolbar">
      <h2 id="graph-title" tabIndex={-1} ref={title}>{view?.kind === 'release' ? view.details.graph : 'Published graphs'}</h2>
      {view?.kind === 'release' && <span>Version {view.details.number}</span>}
      <div className="graph-pages">
        {selected && <button type="button" disabled={pending} onClick={event => { leave('graphs', event.currentTarget) }}><Icon name="back" />Back to graphs</button>}
        <button type="button" disabled={pending} onClick={event => { leave('session', event.currentTarget) }}>Your session</button>
      </div>
    </div>
    {leaving && <div className="discard-draft" role="group" aria-labelledby="discard-question"
      onKeyDown={event => { if (event.key === 'Escape') keepEditing() }}>
      <strong id="discard-question">{question}</strong>
      <div className="graph-pages">
        <button type="button" ref={keep} onClick={keepEditing}>Keep editing</button>
        <button type="button" onClick={() => { leave(leaving) }}>Discard and leave</button>
      </div>
    </div>}
    {unconfirmedEvaluation && <div role="alert">
      <p>Evaluation action unconfirmed. Check the saved report and live version before retrying.</p>
      <button type="button" onClick={() => { setUnconfirmedEvaluation(false) }}>Dismiss evaluation notice</button>
    </div>}
    {unconfirmedTrial && <div role="alert">
      <p>Registration unconfirmed. Check the candidate history before retrying.</p>
      <button type="button" onClick={() => { setUnconfirmedTrial(false) }}>Dismiss registration notice</button>
    </div>}
    {outcome?.kind === 'unconfirmed' && <p role="alert">The original run may have started.
      Check with an operator before starting again to avoid a duplicate.</p>}
    {!view && <p role="status">Loading {selected ? 'parameters' : 'graphs'}…</p>}
    {view?.kind === 'page' && <>
      {view.page.items.length > 0 ? <div className="graph-filter">
        <label>Filter graphs on this page
          <input type="search" placeholder="Graph name" autoComplete="off" spellCheck={false} maxLength={64} data-focus="filter" value={filter}
            onChange={event => { setFilter(event.currentTarget.value) }} />
        </label>
        <p role="status">{query ? matches.length ? `${String(matches.length)} of ${String(view.page.items.length)} on this page`
          : 'No matching graphs on this page.' : 'Choose a graph to inspect its default version.'}</p>
      </div>
        : <p role="status">{view.page.next_cursor || position ? 'No compatible graphs on this page.'
          : <>No published graphs yet. Publish one with <code>kora deploy</code>, then refresh the list.</>}</p>}
      <ul>{matches.map(item => <li key={item.graph}>
        <button type="button" data-focus={item.graph_version_id} onClick={() => { browse(position, item) }}>
          <Icon name="graph" size={20} /><code id={item.graph_version_id}>{item.graph}</code><span>Version {item.number}</span>
        </button>
        <button type="button" aria-describedby={item.graph_version_id} data-focus={'runs-' + item.graph_version_id}
          onClick={() => { if (current()) runs(item.graph) }}>
          <Icon name="runs" />View runs
        </button>
      </li>)}</ul>
      <div className="graph-pages">
        {view.page.next_cursor && <button type="button" onClick={() => { browse(view.page.next_cursor) }}>Next page</button>}
        <button type="button" onClick={() => { browse(null) }}>{position ? 'First page' : 'Refresh graphs'}</button>
      </div>
    </>}
    {view?.kind === 'changed' && <>
      <p role="alert">The default version changed. Reload the list to check the selected release.</p>
      <button type="button" onClick={event => { leave('reload', event.currentTarget) }}>Reload graphs</button>
    </>}
    {(view?.kind === 'client-error' || view?.kind === 'api-error' || view?.kind === 'access-error' || view?.kind === 'refused') && <>
      <FailureMessage failure={view.kind === 'refused' ? view.failure : view} starting={view.kind === 'refused'} />
      {view.kind !== 'refused' && interrupted(view) && <>
        {outcome?.kind === 'unknown' && <p role="status">The run may have started. Recheck access before retrying.</p>}
        <button type="button" onClick={refresh}>Recheck access</button>
      </>}
      <button type="button" onClick={event => { leave('reload', event.currentTarget) }}>Reload graphs</button>
    </>}
    {view?.kind === 'release' && <>
      <code className="graph-version">{view.details.graph_version_id}</code>
      {view.access === 'denied' && <p role="status">You need Operator access to start a run.</p>}
      {view.access === 'unavailable' && <p role="status">Starts are unavailable on this installation.</p>}
      {view.experiments && view.details.graph === 'support_topic' && !locked &&
        <Experiments namespace={namespace} marker={marker} expire={expire} unconfirmed={warnEvaluation} />}
      <div className="graph-inputs">
        <div>
          <GraphParameters details={view.details} draft={draft} locked={locked} canStart={view.access === 'request'}
            switchVersion={currentDefault && { number: currentDefault.number, open: button => {
              leave({ proceed: () => { browse(position, currentDefault) } }, button)
            } }}
            pending={pending} failure={outcome?.kind === 'api-error'
              ? { field: outcome.validation?.field, alert: <FailureMessage failure={outcome} starting /> } : undefined}
            change={values => { setLeaving(null); setDraft(values); setOutcome(null) }}
            submit={body => { void start({ kind: 'start', selected: view.details, body, key: crypto.randomUUID() }) }} />
          {outcome?.kind === 'pending' && <p role="status">Starting run…</p>}
          {outcome?.kind === 'skipped' && <p role="status">Skipped because another run overlaps. No run was created.</p>}
          {outcome?.kind === 'unknown' && view.access !== 'request' &&
            <p role="status">The run may have started. Check Runs before starting again.</p>}
          {outcome?.kind === 'unknown' && view.access === 'request' && <>
            <FailureMessage failure={outcome.failure} starting />
            <p role="status">The run may have started. Retry this request to check. Starting over could create a second run.</p>
            <button type="button" data-focus="retry" onClick={() => { void start(outcome.retry) }}>Retry same request</button>
          </>}
        </div>
        <aside className="release-summary">
          <h3>Release</h3>
          <dl>
            <dt>Namespace</dt><dd>{namespace}</dd>
            <dt>Graph</dt><dd>{view.details.graph}</dd>
            <dt>Version</dt><dd>v{view.details.number}</dd>
          </dl>
          {view.access === 'request' && <p><Icon name="info" />Starting a run pins it to the version shown here.</p>}
          {document.querySelector('meta[name="kora-auth-mode"]')?.getAttribute('content') === 'oidc'
            && <ReleaseCandidates key={view.details.graph_version_id} namespace={namespace} graph={view.details.graph}
              version={view.details.graph_version_id} marker={marker} expire={expire} unconfirmed={warnTrial} />}
          <details data-disclosure="schema"><summary data-focus="schema">{view.full ? 'Full release with input schema' : 'Published input schema'}</summary>
            <pre role="region" tabIndex={0} aria-label="Published input schema">{view.schema}</pre></details>
        </aside>
      </div>
      {view.details.graph === 'support_topic' && document.querySelector('meta[name="kora-auth-mode"]')?.getAttribute('content') === 'oidc'
        && <EvaluationPanel experiments={!!view.experiments} key={view.details.graph_version_id} namespace={namespace} version={view.details.graph_version_id}
          marker={marker} expire={expire} unconfirmed={warnEvaluation} />}
    </>}
  </section>
}

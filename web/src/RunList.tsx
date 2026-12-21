import { useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { csrfToken } from './api/currentSession'
import { filterError, readRuns, runStatuses, type RunFilters, type RunQuery, type RunRow } from './api/runList'
import { rememberRecheck, type RunListPosition } from './runNavigation'
import RunDestination from './RunDestination'
import { HistoryTime } from './EventInspector'
import RunState from './RunState'
import './runList.css'

const empty: RunFilters = { graph: '', target: '', status: '', since: '', until: '' }
type Props = {
  namespace: string; marker: string; expire: () => void; close: () => void
  personal: boolean; graphs: () => void; save: (position: RunListPosition) => boolean
  position: RunListPosition | null; visit: (position: RunListPosition) => boolean
}

function Row({ personal, row, open, selected, history }: {
  personal: boolean; row: RunRow; open: () => void; selected: boolean; history: (key: string) => void
}) {
  const actor = row.initiator
  const target = row.target_key
  return <li data-selected={selected}>
    <div><RunState state={row.status} /><span>Created</span><HistoryTime timestamp={row.created_at} /></div>
    <div>
      <button type="button" data-run={row.run_id} aria-current={selected || undefined} onClick={open}>
        <strong>{row.graph}</strong><code>{row.run_id}</code>
      </button>
      <span className="version-label">Version …{row.graph_version_id.slice(-6)}</span>
      <code aria-label="Graph version">{row.graph_version_id}</code>
    </div>
    {!personal && <div><span>Target</span>{target
      ? <button type="button" data-focus={'target-' + row.run_id} aria-label={'Target history for ' + target} onClick={() => { history(target) }}><code>{target}</code></button>
      : 'Unknown'}</div>}
    <div><span>Initiator</span>{actor ? <><bdi>{actor.owner}</bdi> ({actor.kind})</> : 'Unknown'}</div>
    {!personal && <div><span>Graph service account</span>{row.graph_account_id
      ? <><code>{row.graph_account_id}</code>Revision {row.graph_account_revision}</> : 'Unknown'}</div>}
  </li>
}

export default function RunList({ namespace, marker, expire, close, position, visit, personal, save, graphs }: Props) {
  if (personal && position?.filters.target) position = null
  const [draft, edit] = useState(position?.filters ?? empty)
  const [query, change] = useState<RunQuery>(position ?? { filters: empty, cursor: null })
  const [selected, select] = useState(position?.selected)
  const [error, warn] = useState('')
  const [expanded, expand] = useState(false)
  const [view, show] = useState<Awaited<ReturnType<typeof readRuns>> | null>(null)
  const section = useRef<HTMLElement>(null)
  const recheck = useRef<(() => void) | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const restore = useRef(position?.offset)
  const { filters, cursor } = query
  const applied = [
    filters.graph && 'Graph ' + filters.graph,
    filters.target && 'Target ' + filters.target,
    filters.status && 'Status ' + filters.status,
    filters.since && 'From ' + filters.since.replace('T', ' ') + ' UTC',
    filters.until && 'Before ' + filters.until.replace('T', ' ') + ' UTC',
  ].filter(Boolean)
  const filtered = applied.length > 0
  const targetOnly = filters.target && !filters.graph && !filters.status && !filters.since && !filters.until

  useLayoutEffect(() => {
    let request: AbortController | undefined
    const load = () => {
      request?.abort()
      if (marker !== csrfToken()) { expire(); return }
      const controller = new AbortController()
      request = controller
      void readRuns(namespace, query, marker, controller.signal).then(result => {
        if (controller.signal.aborted) return
        if (marker !== csrfToken() || (result.kind === 'problem' && result.status === 401)) { expire(); return }
        show(result)
      })
    }
    const focus = () => {
      window.clearTimeout(timer)
      if (section.current) recheck.current ??= rememberRecheck(section.current)
      flushSync(() => { show(null) })
      load()
    }
    const timer = window.setTimeout(load, 0)
    window.addEventListener('focus', focus)
    return () => {
      window.clearTimeout(timer)
      window.removeEventListener('focus', focus)
      request?.abort()
    }
  }, [namespace, query, marker, expire])

  useLayoutEffect(() => {
    if (!view) return
    const offset = restore.current
    restore.current = undefined
    if (recheck.current) {
      recheck.current()
      recheck.current = null
      return
    }
    const active = document.activeElement
    if (active !== document.body && !active?.matches('.run-header h1')) return
    if (offset !== undefined && selected) {
      const row = document.querySelector<HTMLButtonElement>(`[data-run="${selected}"]`)
      if (row) {
        window.scrollTo(0, offset)
        row.focus({ preventScroll: true })
        const rect = row.getBoundingClientRect()
        if (rect.bottom <= 0 || rect.top >= innerHeight) row.scrollIntoView({ block: 'nearest' })
        return
      }
    }
    heading.current?.focus()
  }, [view, selected])

  function apply(next: RunFilters, nextCursor: string | null = null) {
    const message = filterError(next)
    warn(message)
    if (message) return
    if (!save({ namespace, filters: next, cursor: nextCursor, selected: '', offset: 0 })) {
      warn('Could not save these filters in browser history.')
      return
    }
    recheck.current = null
    expand(false)
    edit(next)
    select(undefined)
    show(null)
    change({ filters: next, cursor: nextCursor })
    heading.current?.focus()
  }

  const field = (key: keyof RunFilters) => ({
    value: draft[key], onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
      edit({ ...draft, [key]: event.target.value })
      warn('')
    },
  })
  return <section ref={section} className="run-list" data-local={personal} data-personal="" aria-label="Namespace runs"
    onKeyDown={event => { if (event.key === 'Escape' && !event.defaultPrevented && !event.nativeEvent.isComposing) close() }}>
    <div className="runs-toolbar">
      <button type="button" onClick={close} aria-label="Back to session">Back<span> to session</span></button>
      <button type="button" className="filters-toggle" aria-expanded={expanded} aria-controls="run-filters"
        onClick={() => { expand(!expanded) }}>Filters{filtered && ` (${String(applied.length)})`}</button>
      <button type="button" aria-label="Refresh runs" onClick={() => {
        show(null)
        change({ filters, cursor })
      }}>Refresh<span> runs</span></button>
    </div>
    <RunDestination namespace={namespace} busy={false} visit={(selected, offset) => {
      if (marker !== csrfToken()) { expire(); return false }
      return visit({ namespace, filters, cursor, selected, offset })
    }} />
    <form className="run-filters" id="run-filters" data-expanded={expanded} aria-label="Filter runs" autoComplete="off"
      onSubmit={event => { event.preventDefault(); apply(draft) }}>
      <label>Graph<input maxLength={64} spellCheck={false} {...field('graph')} /></label>
      {!personal && <label>Target<input maxLength={256} spellCheck={false} {...field('target')} /></label>}
      <label>Status<select {...field('status')}><option value="">All statuses</option>
        {runStatuses.map(status => <option key={status} value={status}>{status}</option>)}
      </select></label>
      <label>From (UTC)<input type="datetime-local" step={1} {...field('since')} /></label>
      <label>Before (UTC)<input type="datetime-local" step={1} {...field('until')} /></label>
      <div><button type="submit">Apply filters</button>
        <button type="button" onClick={() => { apply(empty) }}>Clear</button></div>
    </form>
    {filtered && !expanded && <div className="active-filters">
      <p>{applied.join(' · ')}</p>
      <button type="button" onClick={() => { apply(empty) }}>Clear filters</button>
    </div>}
    {error && <p role="alert">{error}</p>}
    <div className="runs-caption">
      <h2 ref={heading} tabIndex={-1}>{targetOnly ? <>Target history across versions · <code>{filters.target}</code></>
        : filtered ? 'Filtered runs' : 'All runs'}</h2>
      {view?.kind === 'page' && <span>Observed <HistoryTime timestamp={view.observed_at} /></span>}
    </div>
    {!view ? <p role="status">Checking runs…</p> : view.kind === 'problem' ? <div role="alert">
      <p>{view.status === 403 ? 'You don’t have access to runs in this namespace. Check your session.'
        : view.status === 422 ? 'Check the filters or return to the first page.' : view.message}</p>
      <code>{view.code}</code>{view.ids.map(id => <code key={id}>Request {id}</code>)}
    </div> : view.items.length === 0
      ? <p role="status">{cursor ? 'No further runs.' : filtered ? 'No runs match these filters. Clear or change the filters.'
        : <>No runs in this namespace yet. <button type="button" onClick={graphs}>Published graphs</button></>}</p>
      : <>
        <div className="runs-columns" aria-hidden="true">
          <span>Status / Created ↓</span><span>Graph / Run / Version</span>{!personal && <span>Target history</span>}
          <span className="initiator">Initiator</span>{!personal && <span>Graph service account</span>}
        </div>
        <ol aria-label="Runs by creation time, newest first">{view.items.map(row =>
          <Row personal={personal} key={row.run_id} row={row} selected={selected === row.run_id}
            history={target => { apply({ ...empty, target }) }} open={() => {
              if (marker !== csrfToken()) { expire(); return }
              if (!visit({ namespace, filters, cursor, selected: row.run_id, offset: window.scrollY })) warn('Could not open this run.')
            }} />)}</ol>
      </>}
    <div className="graph-pages">
      {view?.kind === 'page' && view.next_cursor &&
        <button type="button" data-focus="next" onClick={() => { apply(filters, view.next_cursor) }}>Next page</button>}
      {cursor && <button type="button" data-focus="first" onClick={() => { apply(filters) }}>First page</button>}
    </div>
  </section>
}

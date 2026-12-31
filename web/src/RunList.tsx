import { shortId } from './identifiers'
import Icon from './Icon'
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

function Row({ rows, personal, row, open, selected, history }: {
  rows: RunRow[]; personal: boolean; row: RunRow; open: () => void; selected: boolean; history: (key: string) => void
}) {
  const actor = row.initiator
  const target = row.target_key
  return <li data-selected={selected}>
    <div className="run-created"><RunState state={row.status} /><span>Created</span><HistoryTime timestamp={row.created_at} /></div>
    <div className="run-release">
      <button type="button" data-run={row.run_id} aria-current={selected || undefined} onClick={open}>
        <strong>{row.graph}</strong><Icon name="right" size={14} />
        <span title={row.graph_version_id}>Version {shortId(row.graph_version_id, rows.map(item => item.graph_version_id))}</span>
        <code title={row.run_id}>{shortId(row.run_id, rows.map(item => item.run_id))}</code>
      </button>
    </div>
    {!personal && <div className="run-target"><span>Target</span>{target
      ? <button type="button" data-focus={'target-' + row.run_id} aria-label={'Target history for ' + target} onClick={() => { history(target) }}><code>{target}</code></button>
      : 'Unknown'}</div>}
    <div className="run-initiator"><span>Initiator</span>
      <div>{actor ? <><bdi>{actor.owner}</bdi> ({actor.kind})</> : 'Unknown'}</div>
    </div>
    {!personal && <div className="run-account"><span>Graph service account</span>{row.graph_account_id
      ? <>Revision {row.graph_account_revision}<code>{row.graph_account_id}</code></> : 'Unknown'}</div>}
  </li>
}

export default function RunList({ namespace, marker, expire, close, position, visit, personal, save, graphs }: Props) {
  if (personal && position?.filters.target) position = null
  const [draft, edit] = useState(position?.filters ?? empty)
  const [query, change] = useState<RunQuery>(position ?? { filters: empty, cursor: null })
  const [selected, select] = useState(position?.selected)
  const [error, warn] = useState<{ field?: keyof RunFilters; message: string }>()
  const [expanded, expand] = useState(false)
  const [collapsed, collapse] = useState(false)
  const [view, show] = useState<Awaited<ReturnType<typeof readRuns>> | null>(null)
  const section = useRef<HTMLElement>(null)
  const recheck = useRef<(() => void) | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const restore = useRef(position?.offset)
  const { filters, cursor } = query
  const applied = [
    filters.graph && 'Graph ' + filters.graph + ' · All versions',
    filters.target && 'Target ' + filters.target,
    filters.status && 'Status ' + filters.status,
  ].filter(Boolean)
  const bounds = [
    { label: 'From', value: filters.since },
    { label: 'Before', value: filters.until },
  ].filter(bound => bound.value).map(bound => ({ ...bound, date: new Date(bound.value + 'Z') }))
  const showLocal = bounds.some(bound => bound.date.getTimezoneOffset() !== 0)
  const filterCount = applied.length + bounds.length
  const filtered = filterCount > 0
  const edited = filters.graph !== draft.graph || filters.target !== draft.target
    || filters.status !== draft.status || filters.since !== draft.since || filters.until !== draft.until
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

  useLayoutEffect(() => {
    if (error?.field) section.current?.querySelector<HTMLElement>('.run-filters [aria-invalid="true"]')?.focus()
  }, [error])

  function apply(next: RunFilters, nextCursor: string | null = null) {
    const issue = filterError(next)
    warn(issue)
    if (issue) return
    if (!save({ namespace, filters: next, cursor: nextCursor, selected: '', offset: 0 })) {
      warn({ message: 'Could not save these filters in browser history.' })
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

  function field(key: keyof RunFilters, title: string, input?: React.InputHTMLAttributes<HTMLInputElement>) {
    const invalid = error?.field === key
    const props = {
      id: 'run-filter-' + key, value: draft[key],
      'aria-invalid': invalid || undefined, 'aria-describedby': invalid ? 'filter-error' : undefined,
      onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
        edit({ ...draft, [key]: event.target.value })
        warn(undefined)
      },
    }
    return <div className="filter-control">
      <label htmlFor={props.id}>{title}</label>
      {key === 'status' ? <select {...props}><option value="">All statuses</option>
        {runStatuses.map(status => <option key={status} value={status}>{status}</option>)}
      </select> : <input {...input} {...props} />}
      {invalid && <p id="filter-error" role="alert">{error.message}</p>}
    </div>
  }

  function results() {
    if (!view) return <p role="status">Checking runs…</p>
    if (view.kind === 'problem') return <div role="alert">
      <p>{view.status === 403 ? 'You don’t have access to runs in this namespace. Check your session.'
        : view.status === 422 ? 'Check the filters or return to the first page.' : view.message}</p>
      <code>{view.code}</code>{view.ids.map(id => <code key={id}>Request {id}</code>)}
    </div>
    if (view.items.length === 0) {
      if (cursor) return <p role="status">No further runs.</p>
      if (filtered) return <p role="status">No runs match these filters. Clear or change the filters.</p>
      return <p role="status">No runs in this namespace yet. <button type="button" onClick={graphs}>Published graphs</button></p>
    }
    return <>
      <div className="runs-columns" aria-hidden="true">
        <span>Status / Created ↓</span><span>Graph / Run / Version</span>{!personal && <span>Target history</span>}
        <span className="initiator">Initiator</span>{!personal && <span>Graph service account</span>}
      </div>
      <ol aria-label="Runs by creation time, newest first">{view.items.map(row =>
        <Row rows={view.items} personal={personal} key={row.run_id} row={row} selected={selected === row.run_id}
          history={target => { apply({ ...empty, target }) }} open={() => {
            if (marker !== csrfToken()) { expire(); return }
            if (!visit({ namespace, filters, cursor, selected: row.run_id, offset: window.scrollY })) warn({ message: 'Could not open this run.' })
          }} />)}</ol>
    </>
  }

  return <section ref={section} className="run-list" data-local={personal} data-personal="" aria-label="Namespace runs"
    onKeyDown={event => { if (event.key === 'Escape' && !event.defaultPrevented && !event.nativeEvent.isComposing) close() }}>
    <div className="runs-toolbar">
      <button type="button" className="desktop-filters" aria-expanded={!collapsed} aria-controls="run-filters"
        onClick={() => { collapse(!collapsed) }}><Icon name="filter" />{collapsed ? 'Show filters' : 'Hide filters'}</button>
      <button type="button" className="filters-toggle" aria-expanded={expanded} aria-controls="run-filters"
        onClick={() => { expand(!expanded) }}>Filters{filtered && ` (${String(filterCount)})`}</button>
      <button type="button" className="refresh-runs" aria-label="Refresh runs" onClick={() => {
        if (!error?.field) warn(undefined)
        show(null)
        change({ filters, cursor })
      }}><Icon name="refresh" />Refresh<span> runs</span></button>
      <RunDestination namespace={namespace} busy={false} visit={(selected, offset) => {
        if (marker !== csrfToken()) { expire(); return false }
        return visit({ namespace, filters, cursor, selected, offset })
      }} />
    </div>
    <form className="run-filters" id="run-filters" data-collapsed={collapsed} data-expanded={expanded} aria-label="Filter runs" autoComplete="off"
      onSubmit={event => { event.preventDefault(); apply(draft) }}>
      {field('graph', 'Graph', { maxLength: 64, spellCheck: false, placeholder: 'Exact name' })}
      {!personal && field('target', 'Target', { maxLength: 256, spellCheck: false, placeholder: 'Exact key' })}
      {field('status', 'Status')}
      {field('since', 'From (UTC)', { type: 'datetime-local', step: 1 })}
      {field('until', 'Before (UTC)', { type: 'datetime-local', step: 1 })}
      <div><button type="submit" className="primary">Apply filters</button>
        <button type="button" onClick={() => { apply(empty) }}>Clear</button></div>
    </form>
    {(edited || filtered) && <div className="active-filters" data-edited={edited}>
      <p role={edited ? 'status' : undefined}>{edited && <><strong>Filter changes not applied.</strong> Showing </>}
        {filtered ? applied.join(' · ') : 'all runs.'}
        {bounds.length > 0 && <span className="filter-bounds">
          {bounds.map(({ label, value, date }) => <span key={label}>
            {label} {value.replace('T', ' ')} UTC
            {showLocal && <span>Local <HistoryTime timestamp={date.toISOString()} /></span>}
          </span>)}
        </span>}
      </p>
      {filtered && <button type="button" onClick={() => { apply(empty) }}>Clear filters</button>}
    </div>}
    {error && !error.field && <p role="alert">{error.message}</p>}
    <div className="runs-caption">
      <h2 ref={heading} tabIndex={-1}>{targetOnly ? <>Target history across versions · <code>{filters.target}</code></>
        : filtered ? 'Filtered runs' : 'Runs'}</h2>
      {view?.kind === 'page' && <span>{view.items.length} on this page · Observed <HistoryTime timestamp={view.observed_at} /></span>}
    </div>
    {results()}
    <div className="graph-pages">
      {view?.kind === 'page' && view.next_cursor &&
        <button type="button" data-focus="next" onClick={() => { apply(filters, view.next_cursor) }}>Next page</button>}
      {cursor && <button type="button" data-focus="first" onClick={() => { apply(filters) }}>First page</button>}
    </div>
  </section>
}

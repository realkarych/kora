import Icon from './Icon'
import { useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import {
  readArtifact, readArtifacts, readLineage, type Artifact, type Detail, type Direction, type Edge,
  type Inspection, type InspectionFailure, type Page, type Position, type Producer, type RunScope, type Task,
} from './api/artifacts'
import { csrfToken } from './api/currentSession'
import { readInputs, type PinnedGraph } from './api/runInputs'
import { shortId } from './identifiers'
import { restoreFocus } from './runNavigation'
import { HistoryTime } from './EventInspector'
import ArtifactDetail, { ArtifactName } from './ArtifactDetail'
import { localMessages } from './historyFailure'

type ReturnPoint = { id: string; scroll: number }
type Load<T> = (task: Task<T>, restore?: ReturnPoint) => void
const icons = { Version: 'graph', Inputs: 'input', Artifacts: 'cube', Actions: 'actions' } as const

type PanelProps<T> = {
  scope: RunScope
  label: string
  title: string
  triggerId?: string
  identity?: string
  shortcut?: 'Version' | 'Inputs' | 'Artifacts' | 'Actions'
  compareInputs?: (value: T) => ReactNode
  returnLabel?: string
  hidden?: boolean
  dismissed?: () => void
  deniedOnClose?: () => void
  ready?: (value: T) => void
  hideInputs?: boolean
  initial: Task<T>
  revision?: string
  refresh?: Task<T>
  explain?: (failure: InspectionFailure) => string | undefined
  retryLabel?: string
  smaller?: (load: Load<T>) => void
  reset?: () => void
  back?: (load: Load<T>) => void
  applying?: boolean
  children: (value: T, load: Load<T>) => ReactNode
}

function message({ status, code }: InspectionFailure, applying?: boolean) {
  if (status === 403) return 'Access denied. Check your namespace permissions.'
  if (status === 409 && applying !== undefined) {
    return 'The run changed or can no longer be cancelled. Choose Preview again and review the refreshed counts and IDs before confirming.'
  }
  if (applying) return 'Cancellation could not be confirmed. Preview again to check the run before making another request.'
  if (status === 503 && code === 'API011' && applying === undefined) return 'The service is temporarily busy. Try again in a moment.'
  if (status === 404) return 'Unavailable. The requested record may be missing or unpublished.'
  if (status === 422) return 'Invalid page or selection. Start again from the first page.'
  if (status === 409) return 'The read exceeded a limit. Try fewer items or refresh later.'
  if (code === 'CLT001' || code === 'CLT002' || code === 'CLT003' || code === 'CLT004') return localMessages[code]
  return 'Could not read this record. Try again later.'
}

function PanelContent<T>({ value, load, children }: {
  value: T
  load: Load<T>
  children: PanelProps<T>['children']
}) {
  return children(value, load)
}

export function RunPanel<T>({ identity, shortcut, compareInputs, returnLabel, triggerId, hidden, dismissed: onDismiss, scope, label, title, initial,
  revision, refresh, ready, deniedOnClose, hideInputs, explain, retryLabel, smaller, reset, back, applying, children }: PanelProps<T>) {
  const [view, show] = useState<Inspection<T> | 'loading' | null>(null)
  const titleId = useId()
  const trigger = useRef<HTMLButtonElement>(null)
  const dialog = useRef<HTMLDialogElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const body = useRef<HTMLDivElement>(null)
  const pending = useRef<AbortController | null>(null)
  const returning = useRef<ReturnPoint | undefined>(undefined)
  const observed = useRef(revision)
  const background = useRef(false)
  const visible = view !== null
  const { marker, expire } = scope

  useLayoutEffect(() => () => { pending.current?.abort() }, [])
  useLayoutEffect(() => {
    if (visible) dialog.current?.showModal()
  }, [visible])

  useLayoutEffect(() => {
    const panel = dialog.current
    if (!panel?.open || !view) return
    if (background.current && view !== 'loading' && view.kind === 'ready') return
    const point = view !== 'loading' && view.kind === 'ready' && returning.current
    const target = point && document.getElementById(point.id)
    if (point && target && panel.contains(target) && body.current) {
      body.current.scrollTop = point.scroll
      restoreFocus(target)
    } else {
      if (body.current) body.current.scrollTop = 0
      if (document.activeElement !== panel.querySelector('.inspection-close, .inspection-return')) heading.current?.focus({ preventScroll: true })
    }
  }, [view])

  function load(task: Task<T>, restore?: ReturnPoint, quiet = false) {
    if (marker !== csrfToken()) { expire(); return }
    pending.current?.abort()
    const controller = new AbortController()
    pending.current = controller
    returning.current = restore
    observed.current = revision
    background.current = quiet
    if (!quiet) show('loading')
    void task(controller.signal).then(result => {
      if (controller.signal.aborted) return
      if (marker !== csrfToken() || (result.kind === 'failed' && result.status === 401)) {
        expire()
        return
      }
      if (!dialog.current?.open) return
      pending.current = null
      if (result.kind === 'ready') ready?.(result.value)
      show(result)
    })
  }

  useLayoutEffect(() => {
    if (!refresh || !revision || (observed.current && revision <= observed.current)
      || !view || view === 'loading' || view.kind !== 'ready' || pending.current) return
    let timer: number | undefined
    const schedule = () => {
      window.clearTimeout(timer)
      if (document.visibilityState !== 'visible') return
      timer = window.setTimeout(() => {
        if (dialog.current?.open && !pending.current && document.visibilityState === 'visible'
          && observed.current !== revision) load(refresh, undefined, true)
      }, 200)
    }
    schedule()
    document.addEventListener('visibilitychange', schedule)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', schedule)
    }
  })

  function start() {
    if (dialog.current && !dialog.current.open) dialog.current.showModal()
    reset?.()
    load(initial)
  }
  function dismissed() {
    if (dialog.current?.open) return
    pending.current?.abort()
    pending.current = null
    show(null)
    const denied = !!view && view !== 'loading' && view.kind === 'failed' && view.status === 403
    if (denied) deniedOnClose?.()
    onDismiss?.()
    reset?.()
    const active = document.activeElement
    if (active === document.body || active === trigger.current || dialog.current?.contains(active)) {
      const target = denied && deniedOnClose ? trigger.current?.closest('dialog')?.querySelector('h2') : trigger.current
      restoreFocus(target?.getClientRects().length ? target
        : document.getElementById('more-actions') ?? document.querySelector<HTMLElement>('.run-header h1'))
    }
  }
  const locked = applying && view === 'loading'
  const compare = view && view !== 'loading' && view.kind === 'ready' && compareInputs?.(view.value)
  return <>
    {!hidden && <button type="button" id={triggerId} ref={trigger} data-inspect={shortcut} aria-haspopup="dialog"
      aria-label={label} title={label} onClick={start}>
      {shortcut ? <><Icon name={icons[shortcut]} />{shortcut}</> : label}
    </button>}
    {view && <dialog ref={dialog} className="inspection" aria-labelledby={titleId}
      onClose={dismissed} onCancel={event => {
        event.stopPropagation()
        if (locked) event.preventDefault()
      }}>
      <div className="inspection-head">
        <div>
          <h2 tabIndex={-1} id={titleId} ref={heading}>{title}</h2>
          {identity && <details><summary><code title={identity}>{shortId(identity)}</code></summary>
            <code>{identity}</code>
          </details>}
        </div>
        <button type="button" className={returnLabel ? 'inspection-return' : 'inspection-close'} aria-disabled={locked}
          aria-label={returnLabel ?? 'Close inspection'} onClick={() => { if (!locked) dialog.current?.close() }}>{returnLabel ?? '×'}</button>
      </div>
      <div className="inspection-body" ref={body}>
        {(shortcut || compare) && <div className="inspection-switch" role="group" aria-label="Switch inspection">
          {compare}
          {shortcut && Array.from(document.querySelectorAll<HTMLButtonElement>('[data-inspect]'))
            .filter(button => button.dataset.inspect !== shortcut && !(hideInputs && button.dataset.inspect === 'Inputs'))
            .map(button => <button key={button.dataset.inspect} type="button" aria-label={button.getAttribute('aria-label') ?? button.textContent}
              onClick={() => {
                dialog.current?.close()
                restoreFocus(button)
                button.click()
              }}>{button.dataset.inspect}</button>)}
        </div>}
        {back && <button type="button" className="inspection-back" onClick={() => { back(load) }}>← Back</button>}
        {view === 'loading' ? <p role="status">{applying ? 'Requesting cancellation…' : 'Loading…'}</p>
          : view.kind === 'failed' ? <>
            <p role="alert"><code>{view.code}</code> {explain?.(view) ?? message(view, applying)}
              {view.requestId && <> Request <code>{view.requestId}</code></>}
              {view.errorRequestId && view.errorRequestId !== view.requestId && <> Error request <code>{view.errorRequestId}</code></>}
            </p>
            <div className="inspection-controls">
              <button type="button" onClick={start}>{retryLabel ?? (applying === undefined ? 'Retry from first page' : 'Preview again')}</button>
              {view.status === 409 && smaller && <button type="button" onClick={() => { smaller(load) }}>Try 10 per page</button>}
            </div>
          </> : <PanelContent value={view.value} load={load}>{children}</PanelContent>}
      </div>
    </dialog>}
  </>
}

type List = { kind: 'list'; position: Position; after?: string }
type Lineage = { kind: 'lineage'; producer: Producer; direction: Direction; position: Position; after?: Edge }
type Selection = List | Lineage | { kind: 'detail'; producer: Producer }
type Screen = { kind: 'list'; page: Page<Artifact> } | { kind: 'lineage'; page: Page<Edge> }
  | { kind: 'detail'; item: Detail; inputs?: { json: string | null } }
type Frame = ReturnPoint & { selection: Selection }
const first: List = { kind: 'list', position: { limit: 100, cursors: [] } }

function read(scope: RunScope, selection: Selection, comparePage?: PinnedGraph): Task<Screen> {
  return async signal => {
    if (selection.kind === 'detail') {
      const detail = await readArtifact(scope, selection.producer)(signal)
      if (detail.kind === 'failed') return detail
      const item = detail.value
      if (!comparePage || item.preview_redacted || item.run_id !== scope.run) {
        return { kind: 'ready', value: { kind: 'detail', item } }
      }
      const inputs = await readInputs(scope, comparePage)(signal)
      return inputs.kind === 'failed' ? inputs : { kind: 'ready', value: { kind: 'detail', item, inputs: inputs.value } }
    }
    if (selection.kind === 'list') {
      const list = await readArtifacts(scope, selection.position, selection.after)(signal)
      return list.kind === 'failed' ? list : { kind: 'ready', value: { kind: 'list', page: list.value } }
    }
    const edges = await readLineage(scope, selection.producer.id, selection.direction, selection.position, selection.after)(signal)
    return edges.kind === 'failed' ? edges : { kind: 'ready', value: { kind: 'lineage', page: edges.value } }
  }
}

function producer({ id, run_id, node_instance_id, attempt_id }: Producer): Producer {
  return { id, run_id, node_instance_id, attempt_id }
}

function ArtifactRow({ item, peers, edge, open }: { item: Artifact; peers: Artifact[]; edge?: Edge; open: (id: string) => void }) {
  const id = edge ? 'peer-' + encodeURIComponent(edge.input_name) + '-' + item.id : item.id
  return <li>
    <button type="button" id={id} className="artifact-row" onClick={() => { open(id) }}>
      {edge && <span><ArtifactName value={edge.relation} /> · Input <ArtifactName value={edge.input_name} /></span>}
      <strong><ArtifactName value={item.output_name} /> <span>· <ArtifactName value={item.type_name} /></span></strong>
      <code title={item.id}>Artifact {shortId(item.id, peers.map(peer => peer.id))}</code>
      {edge && <code>{item.run_id}</code>}
      {item.node_path && <span>Step <bdi>{item.node_path}</bdi></span>}
      <code title={item.node_instance_id}>Instance {shortId(item.node_instance_id, peers.map(peer => peer.node_instance_id))}</code>
      {item.attempt_id ? <code title={item.attempt_id}>
        Attempt {shortId(item.attempt_id, peers.map(peer => peer.attempt_id ?? ''))}
      </code> : <span>No attempt recorded</span>}
      <span>Published · {item.size} bytes · <ArtifactName value={item.payload_state} /></span>
      <span aria-hidden="true">→</span>
    </button>
  </li>
}

type Props = RunScope & {
  completion?: string
  attempt?: string
  node?: string | null
  compareInputs?: (item: Detail) => ReactNode
  comparison?: { page: PinnedGraph; render: (item: Detail, json: string | null) => ReactNode }
  denyInputs?: () => void
}

export default function RunArtifacts({ completion, compareInputs, comparison, denyInputs, ...scope }: Props) {
  const [selection, select] = useState<Selection>(first)
  const [path, setPath] = useState<Frame[]>([])
  const latest = path.at(-1)
  const run = selection.kind === 'list' ? scope.run : selection.producer.run_id
  const local = run === scope.run
  const title = comparison ? 'Compare with run inputs' : selection.kind === 'detail' ? 'Artifact details' : selection.kind === 'lineage'
    ? selection.direction === 'upstream' ? 'Upstream artifacts' : 'Downstream artifacts'
    : scope.attempt ? 'Attempt artifacts' : 'Run artifacts'

  function restart(limit: number, load: Load<Screen>) {
    const position = { limit, cursors: [] }
    const next: Selection = selection.kind === 'lineage'
      ? { ...selection, after: undefined, position } : { kind: 'list', position }
    select(next)
    load(read(scope, next))
  }

  return <RunPanel scope={scope} title={title} shortcut={scope.attempt || !local ? undefined : 'Artifacts'}
    hideInputs={!denyInputs} revision={completion}
    refresh={completion && !scope.attempt && selection.kind === 'list' && !selection.position.cursors.length
      ? read(scope, selection) : undefined}
    ready={screen => { if (screen.kind === 'detail' && screen.item.run_id === scope.run && screen.item.preview_redacted) denyInputs?.() }}
    compareInputs={screen => screen.kind === 'detail' && screen.item.run_id === scope.run
      && !screen.item.preview_redacted && compareInputs?.(screen.item)}
    label={comparison ? title : scope.attempt ? 'Show attempt artifacts' : 'Show run artifacts'}
    deniedOnClose={comparison && denyInputs}
    initial={read(scope, first)} reset={() => { select(first); setPath([]) }}
    smaller={selection.kind !== 'detail' && selection.position.limit > 10 ? load => { restart(10, load) } : undefined}
    back={latest && (load => {
      setPath(path.slice(0, -1))
      select(latest.selection)
      load(read(scope, latest.selection), latest)
    })}>
    {(screen, load) => {
      function go(next: Selection, id?: string) {
        if (id) {
          const scroll = document.getElementById(id)?.closest('.inspection-body')?.scrollTop ?? 0
          setPath([...path.slice(-15), { id, scroll, selection }])
        }
        select(next)
        load(read(scope, next, comparison?.page))
      }
      const origin = !local && <p className="artifact-origin">
        <strong>Produced in another run</strong>
        <a href={`/console/runs/${scope.namespace}/${run}`}>Open run <code>{run}</code></a>
      </p>
      if (screen.kind === 'detail' && comparison) return screen.inputs
        ? comparison.render(screen.item, screen.inputs.json) : <p role="status">Transcript access is required to compare inputs.</p>
      if (screen.kind === 'detail') return <>
        {origin}
        <ArtifactDetail item={screen.item} follow={direction => {
          go({ kind: 'lineage', producer: producer(screen.item), direction, position: first.position }, direction)
        }} />
      </>
      if (selection.kind === 'detail') return null
      const { position } = selection
      const cursor = screen.page.next_cursor
      const rows = screen.kind === 'list' ? screen.page.items.filter(item => !scope.attempt
        || (item.attempt_id === scope.attempt && (!scope.node || item.node_instance_id === scope.node)))
        : screen.page.items
      const peers = rows.map(row => 'artifact' in row ? row.artifact : row)
      return <>
        {origin}
        {comparison && <p>Choose an artifact from this attempt to compare with the original run inputs.</p>}
        <code>{selection.kind === 'lineage' ? selection.producer.id : scope.attempt ?? scope.run}</code>
        <div className="inspection-controls">
          <label>Per page <select value={position.limit} onChange={event => { restart(Number(event.target.value), load) }}>
            {[10, 25, 50, 100].map(limit => <option key={limit}>{limit}</option>)}
          </select></label>
          <button type="button" onClick={() => { restart(position.limit, load) }}>
            {position.cursors.length ? 'First page' : 'Refresh'}</button>
          {cursor && <button type="button" onClick={() => {
            const position = { ...selection.position, cursors: [...selection.position.cursors, cursor] }
            if (selection.kind === 'list' && screen.kind === 'list') {
              go({ kind: 'list', position, after: screen.page.items.at(-1)?.id ?? selection.after })
            } else if (selection.kind === 'lineage' && screen.kind === 'lineage') {
              go({ ...selection, position, after: screen.page.items.at(-1) ?? selection.after })
            }
          }}>Next page</button>}
        </div>
        <p className="inspection-caption"><span>Page {position.cursors.length + 1} · Observed</span> <HistoryTime timestamp={screen.page.observed_at} /></p>
        {rows.length ? <ul className="artifact-list" role="list">{rows.map(row => {
          const edge = 'artifact' in row ? row : undefined
          const item = 'artifact' in row ? row.artifact : row
          return <ArtifactRow key={JSON.stringify([edge?.input_name, item.id])} item={item} peers={peers} edge={edge}
            open={id => { go({ kind: 'detail', producer: producer(item) }, id) }} />
        })}</ul> : <p role="status">{selection.kind === 'lineage' ? <>
          No related artifacts on this page.
          {selection.direction === 'upstream' && local && denyInputs && !scope.attempt && !cursor && !position.cursors.length
            && <> Check Run inputs for the original parameters.</>}
        </>
          : scope.attempt ? 'No artifacts for this attempt on this page.' : 'No published artifacts on this page.'}</p>}
      </>
    }}
  </RunPanel>
}

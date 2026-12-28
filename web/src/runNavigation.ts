import { filterError, type RunQuery } from './api/runList'
import { cursor, exactMatch, hasExactKeys, isRecord, namespacePattern, validRunEventsScope } from './api/runEvents'

export type Selection = {
  event: string
  node: string | null
  recorded: string | null
  attempt: string | null
}

type Reading = { cursor: string | null; selection: Selection | null }
export type Viewport = { x: number; y: number; zoom: number }
export type GraphPosition = {
  version: string
  body: string
  selected?: string | null
  mode?: 'graph' | 'steps'
  viewport?: Viewport
  stepsOffset?: number
}
type Position = Reading & { usage: boolean; offset: number; graph?: GraphPosition }
type Return = { path: string; entry: string; position: Position }

export type RunListPosition = RunQuery & { namespace: string; selected: string; offset: number }
export type Browse = 'Graphs' | 'Inbox' | 'Runs' | 'Commit reviews'

function focusKey(element: Element) {
  return element.getAttribute('data-focus') ?? element.getAttribute('data-run')
    ?? (element.matches('pre') ? element.getAttribute('aria-label') : null)
}

export function inView(element: Element) {
  const bounds = element.getBoundingClientRect()
  return bounds.height > 0 && bounds.top >= 0 && bounds.bottom <= window.innerHeight
}

export function rememberRecheck(panel: HTMLElement) {
  const offset = window.scrollY
  const active = document.activeElement
  const key = active && panel.contains(active) ? focusKey(active) : null
  const bounds = active?.getBoundingClientRect()
  const visible = key && active?.matches(':focus-visible') && bounds && bounds.bottom > 0 && bounds.top < innerHeight
  const innerOffset = active?.scrollTop ?? 0
  const selection = active instanceof HTMLTextAreaElement || (active instanceof HTMLInputElement && active.type === 'search')
    ? { start: active.selectionStart, end: active.selectionEnd, direction: active.selectionDirection } : null
  const disclosures = new Map(Array.from(panel.querySelectorAll('details'), element =>
    [element.dataset.disclosure, element.open] as const))

  return () => {
    const current = document.activeElement
    for (const element of panel.querySelectorAll('details')) {
      element.open = disclosures.get(element.dataset.disclosure) ?? element.open
    }
    if (current !== active && current !== document.body) return
    window.scrollTo(0, offset)
    if (current === active || current !== document.body) return
    const replacement = key && Array.from(panel.querySelectorAll<HTMLElement>('[data-focus], [data-run], pre'))
      .find(element => focusKey(element) === key)
    const target = replacement || panel.querySelector<HTMLElement>('[role="alert"][tabindex], h2')
    target?.focus({ preventScroll: true })
    if (replacement) {
      if (selection && (replacement instanceof HTMLTextAreaElement || (replacement instanceof HTMLInputElement && replacement.type === 'search'))) {
        replacement.setSelectionRange(selection.start, selection.end, selection.direction ?? 'none')
      }
      replacement.scrollTop = innerOffset
    }
    if (visible && target && !inView(target)) target.scrollIntoView({ block: 'nearest' })
  }
}

export function restoreFocus(element: HTMLElement | null) {
  element?.focus({ preventScroll: true })
  element?.scrollIntoView({ block: 'nearest' })
}

function savedList(): { entry: string; runs: RunListPosition } | null {
  const state: unknown = history.state
  if (location.hash || location.search || !isRecord(state)
    || !hasExactKeys(state, ['entry', 'runs']) || typeof state.entry !== 'string' || state.entry.length !== 36
    || !isRecord(state.runs) || !hasExactKeys(state.runs, ['namespace', 'filters', 'cursor', 'selected', 'offset'])) return null
  const { namespace, filters, cursor: page, selected, offset } = state.runs
  if (typeof namespace !== 'string' || !exactMatch(namespacePattern, namespace)
    || typeof selected !== 'string' || (selected && !validRunEventsScope(namespace, selected))
    || typeof offset !== 'number' || !Number.isFinite(offset) || (page !== null && !cursor(page))
    || !isRecord(filters) || !hasExactKeys(filters, ['graph', 'status', 'target', 'since', 'until'])) return null
  const { graph, status, target, since, until } = filters
  if (typeof graph !== 'string' || typeof status !== 'string' || typeof target !== 'string'
    || typeof since !== 'string' || typeof until !== 'string') return null
  const values = { graph, status, target, since, until }
  if (filterError(values) || (location.pathname !== '/console/session'
    && (!selected || location.pathname !== `/console/runs/${namespace}/${selected}`))) return null
  return { entry: state.entry, runs: { namespace, filters: values, cursor: page, selected, offset } }
}

export class RunNavigation {
  section: { namespace: string; view: Exclude<Browse, 'Runs'>; graph?: string } | null = null

  constructor() {
    this.traverse()
  }

  graphs(namespace: string, graph?: string) {
    return this.browse(namespace, 'Graphs', graph)
  }

  browse(namespace: string, view: Browse, graph?: string) {
    if (view === 'Runs') return this.openList(namespace)
    if (!this.session()) return false
    this.section = { namespace, view, graph }
    return true
  }

  saveList(position: RunListPosition) {
    const entry = this.entry ?? crypto.randomUUID()
    try {
      history.replaceState({ entry, runs: position }, '')
    } catch (error) {
      if (error instanceof DOMException) return false
      throw error
    }
    this.entry = entry
    this.runs = position
    return true
  }

  private runs: RunListPosition | null = null

  listPosition() {
    return this.path === '/console/session' ? savedList()?.runs ?? null : null
  }

  fromList(position: RunListPosition) {
    const { namespace, selected } = position
    return this.path === '/console/session' && validRunEventsScope(namespace, selected)
      && this.saveList(position) && this.push(`/console/runs/${namespace}/${selected}`, 0, position)
  }

  hasList(namespace: string) {
    return this.runs?.namespace === namespace
  }

  openList(namespace: string, graph = '', selected = '') {
    if (selected && !this.displayed) return false
    const filters = { graph, target: '', status: '', since: '', until: '' }
    return this.push('/console/session', window.scrollY, { namespace, selected, filters, cursor: null, offset: 0 })
  }

  backToList() {
    return !!this.runs && this.push('/console/session', window.scrollY, this.runs)
  }

  forgetList() {
    this.runs = null
  }

  private entry: string | null = null
  private path = window.location.pathname
  private displayed: (Reading & { graph: () => GraphPosition | undefined }) | null = null
  private previous: Return | null = null
  private incoming: Position | null = null

  display(reading: typeof this.displayed) {
    this.displayed = reading
  }

  arrive() {
    const position = this.incoming
    this.incoming = null
    return position
  }

  clear() {
    this.forgetList()
    this.section = null
    this.displayed = null
    this.previous = null
    this.incoming = null
  }

  private move(path: string, entry: string | null, offset: number) {
    this.section = null
    const destination = this.previous
    this.previous = this.entry && this.displayed
      ? { entry: this.entry, path: this.path, position: {
        ...this.displayed, graph: this.displayed.graph(), offset,
        usage: document.querySelector<HTMLDetailsElement>('.run-output .run-usage')?.open ?? false,
      } }
      : null
    this.incoming = destination && destination.entry === entry && destination.path === path
      ? destination.position : null
    this.displayed = null
    this.path = path
    this.entry = entry
  }

  traverse() {
    const saved = savedList()
    this.runs = saved?.runs ?? null
    const entry: unknown = saved?.entry ?? history.state
    this.move(window.location.pathname, typeof entry === 'string' && entry.length === 36
      && !location.search && !location.hash ? entry : null, window.scrollY)
  }

  open(namespace: string, run: string, offset: number) {
    if (!this.displayed || !validRunEventsScope(namespace, run)) return false
    return this.push(`/console/runs/${namespace}/${run}`, offset)
  }

  fromSession(namespace: string, run: string) {
    if (this.path !== '/console/session' || !validRunEventsScope(namespace, run)) return false
    return this.push(`/console/runs/${namespace}/${run}`, 0)
  }

  session() {
    if (!this.push('/console/session', window.scrollY)) return false
    this.forgetList()
    return true
  }

  private push(path: string, offset: number, runs?: RunListPosition) {
    if (this.path !== location.pathname || (path === this.path && path !== '/console/session')) return false
    const next = crypto.randomUUID()
    try {
      if (!savedList() && (!this.entry || history.state !== this.entry)) {
        const current = crypto.randomUUID()
        history.replaceState(current, '')
        this.entry = current
      }
      history.pushState(runs ? { entry: next, runs } : next, '', path)
      if (runs) this.runs = runs
    } catch (error) {
      if (error instanceof DOMException) return false
      throw error
    }
    this.move(path, next, offset)
    return true
  }
}

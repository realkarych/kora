import type { RunQuery } from './api/runList'
import { validRunEventsScope } from './api/runEvents'

export type Selection = {
  event: string
  node: string | null
  recorded: string | null
  attempt: string | null
}

type Reading = { cursor: string | null; selection: Selection | null }
type Position = Reading & { offset: number }
type Return = { path: string; entry: string; position: Position }

export type RunListPosition = RunQuery & { namespace: string; selected: string; offset: number }
export type Browse = 'Graphs' | 'Inbox' | 'Runs' | 'Commit reviews'

function focusKey(element: Element) {
  return element.getAttribute('data-focus') ?? element.getAttribute('data-run')
    ?? (element.matches('pre') ? element.getAttribute('aria-label') : null)
}

export function rememberRecheck(panel: HTMLElement) {
  const offset = window.scrollY
  const active = document.activeElement
  const key = active && panel.contains(active) ? focusKey(active) : null
  const innerOffset = active?.scrollTop ?? 0
  const disclosures = new Map(Array.from(panel.querySelectorAll('details'), element =>
    [element.dataset.disclosure, element.open] as const))

  return () => {
    const current = document.activeElement
    if (current !== active && current !== document.body) return
    for (const element of panel.querySelectorAll('details')) {
      element.open = disclosures.get(element.dataset.disclosure) ?? element.open
    }
    window.scrollTo(0, offset)
    if (current === active || current !== document.body) return
    const replacement = key && Array.from(panel.querySelectorAll<HTMLElement>('[data-focus], [data-run], pre'))
      .find(element => focusKey(element) === key)
    if (replacement) {
      replacement.scrollTop = innerOffset
      replacement.focus({ preventScroll: true })
    } else {
      panel.querySelector<HTMLElement>('[role="alert"][tabindex], h2')?.focus({ preventScroll: true })
    }
  }
}

export class RunNavigation {
  private runs: { entry: string; position: RunListPosition } | null = null

  listPosition() {
    return this.runs && this.runs.entry === this.entry && this.path === '/console/session' ? this.runs.position : null
  }

  fromList(position: RunListPosition) {
    return this.fromSession(position.namespace, position.selected, position)
  }

  hasList(namespace: string) {
    return this.runs?.position.namespace === namespace
  }

  graphRuns(namespace: string, graph: string, selected: string) {
    if (!this.displayed || !this.push('/console/session', window.scrollY) || !this.entry) return false
    const filters = { graph, target: '', status: '', since: '', until: '' }
    this.runs = { entry: this.entry, position: { namespace, selected, filters, cursor: null, offset: 0 } }
    return true
  }

  backToList() {
    const runs = this.runs
    if (!runs || !this.push('/console/session', window.scrollY) || !this.entry) return false
    this.runs = { ...runs, entry: this.entry }
    return true
  }

  forgetList() {
    this.runs = null
  }

  private entry: string | null = null
  private path = window.location.pathname
  private displayed: Reading | null = null
  private previous: Return | null = null
  private incoming: Position | null = null

  display(reading: Reading | null) {
    this.displayed = reading
  }

  arrive() {
    const position = this.incoming
    this.incoming = null
    return position
  }

  clear() {
    this.forgetList()
    this.displayed = null
    this.previous = null
    this.incoming = null
  }

  private move(path: string, entry: string | null, offset: number) {
    const destination = this.previous
    this.previous = this.entry && this.displayed
      ? { entry: this.entry, path: this.path, position: { ...this.displayed, offset } }
      : null
    this.incoming = destination && destination.entry === entry && destination.path === path
      ? destination.position : null
    this.displayed = null
    this.path = path
    this.entry = entry
  }

  traverse() {
    const entry: unknown = history.state
    this.move(window.location.pathname, typeof entry === 'string' && entry.length === 36
      && !location.search && !location.hash ? entry : null, window.scrollY)
  }

  open(namespace: string, run: string, offset: number) {
    if (!this.displayed || !validRunEventsScope(namespace, run)) return false
    return this.push(`/console/runs/${namespace}/${run}`, offset)
  }

  fromSession(namespace: string, run: string, list?: RunListPosition) {
    if (this.path !== '/console/session' || !validRunEventsScope(namespace, run)) return false
    return this.push(`/console/runs/${namespace}/${run}`, 0, list)
  }

  session() {
    if (!this.push('/console/session', window.scrollY)) return false
    this.forgetList()
    return true
  }

  private push(path: string, offset: number, list?: RunListPosition) {
    if (this.path !== location.pathname || path === this.path) return false
    const next = crypto.randomUUID()
    try {
      if (!this.entry || history.state !== this.entry) {
        const current = crypto.randomUUID()
        history.replaceState(current, '')
        this.entry = current
      }
      history.pushState(next, '', path)
      if (list) this.runs = { entry: this.entry, position: list }
    } catch (error) {
      if (error instanceof DOMException) return false
      throw error
    }
    this.move(path, next, offset)
    return true
  }
}

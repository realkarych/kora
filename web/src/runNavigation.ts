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

export class RunNavigation {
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

  fromSession(namespace: string, run: string) {
    if (this.path !== '/console/session' || !validRunEventsScope(namespace, run)) return false
    return this.push(`/console/runs/${namespace}/${run}`, 0)
  }

  session() {
    return this.push('/console/session', window.scrollY)
  }

  private push(path: string, offset: number) {
    if (this.path !== location.pathname || path === this.path) return false
    const next = crypto.randomUUID()
    try {
      if (!this.entry || history.state !== this.entry) {
        const current = crypto.randomUUID()
        history.replaceState(current, '')
        this.entry = current
      }
      history.pushState(next, '', path)
    } catch (error) {
      if (error instanceof DOMException) return false
      throw error
    }
    this.move(path, next, offset)
    return true
  }
}

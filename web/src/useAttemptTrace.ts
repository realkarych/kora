import { useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { readAttemptTrace, type Outline, type Query, type Trace } from './api/attemptTrace'
import type { Inspection, InspectionFailure, RunScope } from './api/artifacts'
import { csrfToken } from './api/currentSession'
import { restoreFocus } from './runNavigation'
import { compare, comparisonLimit, matchesPrompt, update, type Candidate, type Evidence } from './traceEvidence'

type Read = Trace['view'] | Candidate
type View = Trace['view'] | 'comparison'
type State = Inspection<Evidence> | { kind: 'loading'; view: View; value?: Evidence }
const invalid: InspectionFailure = { kind: 'failed', code: 'CLT003', requestId: null, errorRequestId: null }

export function readable(section: Outline['sections']['prompt']) {
  return ['present', 'truncated', 'masked'].includes(section.availability)
}

export function activeOutline(outline: Outline) {
  return outline.status === 'queued' || outline.status === 'running'
}

function nextPage(view: Trace['view'], evidence?: Evidence): Query {
  const previous = view === 'raw_output' ? evidence?.raw_output?.at(-1)
    : view === 'prompt' || view === 'turns' ? evidence?.[view] : undefined
  return { view, cursor: previous?.next_cursor ?? undefined, limit: view === 'turns' ? 20 : undefined }
}

async function read(scope: RunScope, attempt: string, signal: AbortSignal, target: Read,
  evidence?: Evidence): Promise<Inspection<Evidence>> {
  const active = () => !signal.aborted && scope.marker === csrfToken()
  const fetchPage = (query: Query) => readAttemptTrace(scope, attempt, query)(signal)
  if (typeof target === 'object') {
    if (!evidence || comparisonLimit(evidence, target)) return invalid
    const prompt = await fetchPage({ view: 'prompt' })
    if (prompt.kind === 'failed') return prompt
    if (!active() || !matchesPrompt(evidence, prompt.value)) return invalid
    const output = await fetchPage({ view: 'raw_output', cursor: target.startCursor })
    if (output.kind === 'failed') return output
    if (!active()) return invalid
    const value = compare(evidence, target, prompt.value, output.value)
    return value ? { kind: 'ready', value } : invalid
  }
  if (target === 'raw_output' && evidence && evidence.candidateIndex === undefined && readable(evidence.outline.sections.validation)) {
    const validation = await fetchPage({ view: 'validation' })
    if (validation.kind === 'failed') return validation
    evidence = update(evidence, validation.value)
    if (!evidence || !active()) return invalid
  }
  const page = await fetchPage(nextPage(target, evidence))
  if (page.kind === 'failed') return page
  const value = update(evidence, page.value)
  return value ? { kind: 'ready', value } : invalid
}

function useTraceFocus() {
  const toggle = useRef<HTMLButtonElement>(null)
  const stepHeader = useRef<HTMLDivElement>(null)
  const refreshButton = useRef<HTMLButtonElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const promptRegion = useRef<HTMLPreElement>(null)

  function track(view: View, previous?: Evidence) {
    const active = document.activeElement
    const refreshed = view === 'outline' && active === refreshButton.current

    function commit(change: () => void) {
      const current = document.activeElement
      const inside = !!current && !!content.current?.contains(current)
      const owned = inside || (!!current && current === toggle.current)
      flushSync(change)
      return { focused: active === current, dropped: inside && !current.isConnected, owned, connected: current?.isConnected }
    }

    function complete(change: () => void, next?: Evidence) {
      const { focused, dropped } = commit(change)
      if (!focused) {
        if (dropped) restoreFocus(next ? stepHeader.current : toggle.current)
      } else if (refreshed) {
        restoreFocus(next ? (activeOutline(next.outline) ? refreshButton.current : stepHeader.current) : toggle.current)
      } else if (view === 'prompt' && next?.prompt) {
        if (!previous?.prompt || !next.prompt.next_cursor) restoreFocus(promptRegion.current)
      } else if (next && view === 'turns') {
        const position = previous?.turns?.turns.length ?? 0
        const rows = content.current?.querySelectorAll<HTMLElement>('.trace-turns li')
        const row = rows?.[position] ?? rows?.[position - 1]
        restoreFocus(row?.querySelector('pre') ?? row ?? null)
      } else if (next && (view === 'raw_output' || view === 'comparison')) {
        const selector = view === 'comparison' ? '.trace-diff' : '.trace-candidate:last-of-type pre'
        restoreFocus(content.current?.querySelector<HTMLElement>(selector) ?? null)
      } else {
        toggle.current?.focus({ preventScroll: true })
        toggle.current?.scrollIntoView({ block: 'start' })
      }
    }

    return { commit, complete }
  }

  return { toggle, stepHeader, refreshButton, content, promptRegion, track }
}

export function useAttemptTrace(scope: RunScope, attempt: string, denied: () => void) {
  const [state, show] = useState<State>()
  const pending = useRef<AbortController | null>(null)
  const focus = useTraceFocus()
  const busy = state?.kind === 'loading' ? state.view : undefined
  const evidence = state?.kind === 'failed' ? undefined : state?.value

  useLayoutEffect(() => () => { pending.current?.abort() }, [])

  function close() {
    pending.current?.abort()
    pending.current = null
    show(undefined)
  }

  async function load(target: Read) {
    if (pending.current) return
    if (scope.marker !== csrfToken()) { scope.expire(); return }
    const view = typeof target === 'string' ? target : 'comparison'
    const { commit, complete } = focus.track(view, evidence)
    const request = new AbortController()
    pending.current = request
    const current = evidence && { ...evidence, comparison: undefined }
    show({ kind: 'loading', view, value: current })
    const onAccessLost = (status: 401 | 403) => {
      const { focused, owned, connected } = commit(() => {
        if (status === 401 || scope.marker !== csrfToken()) scope.expire()
        else denied()
      })
      if ((focused || owned) && !connected) restoreFocus(document.getElementById('trace-denied'))
    }
    const onNotFound = () => {
      const { focused, dropped } = commit(() => { show({ kind: 'loading', view }) })
      if (focused || dropped) restoreFocus(focus.toggle.current)
    }
    const result = await read({ ...scope, onAccessLost, onNotFound }, attempt, request.signal, target, current)
    if (request.signal.aborted) return
    pending.current = null
    if (scope.marker !== csrfToken()) { scope.expire(); return }
    complete(() => { show(result) }, result.kind === 'ready' ? result.value : undefined)
  }

  function toggleSection(target: 'prompt' | 'raw_output' | 'turns' | Candidate) {
    if (busy || !evidence) return
    const comparing = typeof target === 'object'
    const section = comparing ? 'comparison' : target
    const expanded = comparing ? evidence.comparison?.index === target.candidate_index : evidence[section]
    if (expanded) show({ kind: 'ready', value: { ...evidence, [section]: undefined, comparison: undefined } })
    else void load(target)
  }

  return { focus, open: !!state, busy, evidence, failure: state?.kind === 'failed' ? state : undefined, load, close, toggleSection }
}

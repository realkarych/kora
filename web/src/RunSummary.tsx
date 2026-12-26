import { attemptUpdate, outstanding, reviewRequested, terminal } from './runStates'
import { restoreFocus } from './runNavigation'
import Usage from './Usage'
import { useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import Inbox, { JsonEvidence } from './Inbox'
import RunState from './RunState'
import { boundEnabled } from './api/boundInbox'
import { csrfToken } from './api/currentSession'
import type { RunEvent } from './api/generated/run-events'
import { hasExactKeys, isRecord } from './api/runEvents'
import { readRunResult, type ResultRead, type RunResult } from './api/runResult'
import { localMessages } from './historyFailure'
import { Elapsed, EventDetails, EventKind, HistoryTime } from './EventInspector'
import './runSteps.css'

type Topic = { topic: string; customers: number; message_ids: string[] }
type Saved = Extract<ResultRead, { kind: 'ready' }>
export type ResultAccess = 'checking' | 'unavailable' | 'denied' | 'requestable' | 'reviewer'
type StepProps = {
  mapped: boolean
  events: RunEvent[]
  inspecting: boolean
  inspectStep: (event: RunEvent, stepId: string) => void
}
type Props = StepProps & {
  setFinalAttempt: (attempt?: string) => void
  revision: number
  usage: boolean
  busy: boolean
  syncResult: () => Promise<RunEvent[] | undefined>
  historical: boolean
  observedEnd: ReturnType<typeof terminal>
  namespace: string
  run: string
  graphVersion: string
  marker: string
  expire: () => void
  onAccessLost: () => void
  revokeReview: () => void
  access: ResultAccess | 'refreshing'
}

function label(value: unknown): value is string {
  return typeof value === 'string' && value.trim() !== '' && !/[\p{Cc}\p{Bidi_Control}\p{Zl}\p{Zp}]/u.test(value)
}

function report(output: RunResult['output']): Topic[] | null {
  const { topics } = output
  if (!hasExactKeys(output, ['topics']) || !Array.isArray(topics) || topics.length > 100) return null
  let messages = 0
  const valid = topics.every((item: unknown): item is Topic => {
    if (!isRecord(item) || !hasExactKeys(item, ['topic', 'customers', 'message_ids'])) return false
    const { topic, customers, message_ids } = item
    if (!Array.isArray(message_ids)) return false
    messages += message_ids.length
    return messages <= 1000 && label(topic) && typeof customers === 'number'
      && Number.isSafeInteger(customers) && customers >= 0 && message_ids.every(label)
  })
  return valid ? topics : null
}

function Report({ topics }: { topics: Topic[] }) {
  if (!topics.length) return <p>The report contains no topics.</p>
  const maximum = Math.max(1, ...topics.map(row => row.customers))
  return <table className="topic-report" aria-label="Feedback report">
    <thead><tr>
      <th scope="col">Topic</th>
      <th scope="col">Unique customers</th>
      <th scope="col">Source message IDs</th>
    </tr></thead>
    <tbody>{topics.map(({ topic, customers, message_ids }, index) => <tr key={index}>
      <th scope="row"><bdi>{topic}</bdi></th>
      <td><div className="customer-count">
        {customers}
        <svg width="96" height="8" aria-hidden="true">
          <rect width={`${String(100 * customers / maximum)}%`} height="8" rx="2" />
        </svg>
      </div></td>
      <td><div className="message-ids">
        {message_ids.length ? message_ids.map((id, position) =>
          <code key={position}><bdi>{id}</bdi></code>) : 'None listed'}
      </div></td>
    </tr>)}</tbody>
  </table>
}

function Steps({ mapped, events, result, inspectStep, inspecting }: StepProps & { result?: RunResult }) {
  const list = useRef<HTMLUListElement>(null)
  useLayoutEffect(() => {
    const current = list.current
    return () => {
      const active = document.activeElement
      if (!active || !current?.contains(active)) return
      queueMicrotask(() => {
        if (document.activeElement === document.body) document.getElementById(active.id)?.focus({ preventScroll: true })
      })
    }
  }, [])

  const nodes = new Map<string, RunEvent>()
  for (const event of events) {
    const node = event.node_instance_id
    if (node && !nodes.has(node) && event.kind.startsWith('node.')) nodes.set(node, event)
  }
  if (!nodes.size && !result) return null
  const records = nodes.size > 0 && <>
    <h2>Step events on this page</h2>
    <p>Latest visible updates, ordered by node event</p>
    <ul ref={list}>{Array.from(nodes, ([node, event]) => {
      const update = attemptUpdate(events, event)
      const evidence = update?.event ?? event
      const state = update?.state ?? event.kind.slice('node.'.length)
      const final = result && event.attempt_id === result.attempt_id
      const path = event.node_path ?? evidence.node_path ?? (final ? result.node_path : null)
      const targets = events.find(item => item.kind === 'branch.selected' && item.node_instance_id === node)?.selected_targets
      const stepId = 'step-' + node
      return <li key={node}>
        <div className="step-context" id={stepId + '-context'}>
          <div className="step-status">
            <RunState state={state} observation={update?.observation} review={reviewRequested(events, event)}>
              <EventKind event={evidence} />
            </RunState>
            {update?.note && <span className="step-claim">{update.note}</span>}
          </div>
          <EventDetails event={{ ...evidence, node_path: path }} />
          <Elapsed events={events} end={evidence} />
          {targets && <span className="event-targets">{targets.length === 1 ? 'Branch target' : 'Branch targets'}{' '}
            <code>{targets.join(', ') || 'None'}</code></span>}
        </div>
        <button type="button" className="inspect-step" id={stepId} aria-haspopup="dialog"
          aria-describedby={stepId + '-context ' + stepId + '-time'}
          aria-label={`Inspect step ${node}`} disabled={inspecting} onClick={() => { inspectStep(event, stepId) }}>
          Inspect step <span aria-hidden="true">→</span>
        </button>
        <div className="step-record">
          <span id={stepId + '-time'}><HistoryTime timestamp={evidence.at} /></span>
          <code>{node}</code>
        </div>
      </li>
    })}</ul>
  </>
  return <div className="run-steps">
    {mapped && records ? <details className="recorded-steps"><summary>Recorded step instances</summary>{records}</details> : records}
    {result && <details>
      <summary>Run identifiers</summary>
      <dl>
        <dt>Graph version</dt><dd><code>{result.graph_version_id}</code></dd>
        <dt>Final attempt</dt><dd><code>{result.attempt_id}</code></dd>
      </dl>
    </details>}
  </div>
}

function ReviewResponse({ events }: Pick<Props, 'events'>) {
  const response = events.find(event => event.kind === 'approval.responded')
  if (!response) return null
  const rejected = response.node_instance_id !== null && response.attempt_id === null && events.some(event =>
    event.id > response.id && event.node_instance_id === response.node_instance_id && event.attempt_id === null
    && event.kind === 'node.failed' && event.reason === 'approval_rejected')
  return <p className="review-response">
    Review response recorded (<code>approval.responded</code>).{' '}
    {rejected ? 'The review step reports rejection.' : 'This event omits the decision.'}
  </p>
}

function GraphOutput({ output }: Pick<RunResult, 'output'>) {
  const fields = ['approved', 'supported'].filter(key => Object.hasOwn(output, key) && typeof output[key] === 'boolean')
  if (!fields.length) return null
  const negative = fields.some(key => output[key] === false)
  const detail = ['reason', 'next_step'].find(key => {
    const value = output[key]
    return Object.hasOwn(output, key) && typeof value === 'string' && value.trim() !== ''
  })
  return <div className="graph-output">
    <p className="graph-fields">
      <strong>Graph output</strong>
      {fields.map(key => <code key={key}>{key} = {String(output[key])}</code>)}
    </p>
    {(negative || detail) && <p>
      {negative && 'Execution can succeed when the graph returns false. '}
      {detail && <>See <code>{detail}</code> in the JSON below.</>}
    </p>}
    <p className="output-limits">
      These values alone do not establish independent verification, human approval or permission to publish.
    </p>
  </div>
}

function Output({ saved, usage }: { saved: Saved } & Pick<Props, 'usage'>) {
  const topics = report(saved.result.output)
  const title = saved.full ? 'Result JSON' : 'Output JSON'
  const json = <JsonEvidence copy title={title} json={saved.json} />
  return <>
    <div className="output-heading">
      <h2 id="run-result" tabIndex={-1}>{topics ? 'Feedback report' : title}</h2>
      <span>Final step <code>{saved.result.node_path}</code></span>
    </div>
    <GraphOutput output={saved.result.output} />
    {topics ? <>
      <Report topics={topics} />
      <details><summary>{title}</summary>{json}</details>
    </> : json}
    <Usage result={saved.result} open={usage} />
  </>
}

const denied = 'You need transcript access in this namespace to read saved results.'

function resultConflict(reason: unknown) {
  switch (reason) {
    case 'run_in_progress': return 'The run is still in progress. No result has been saved yet. Check again after the next update.'
    case 'run_failed': return 'The run failed without saving a result. Choose Show run inputs or Show run artifacts if available.'
    case 'run_cancelled': return 'The run was cancelled without saving a result. Choose Show run inputs or Show run artifacts if available.'
    case 'read_projection_too_large': return 'The saved result exceeded the read limit.'
    default: return 'Could not read the saved result.'
  }
}

function Failure({ read }: { read: Exclude<ResultRead, Saved | { kind: 'cancelled' }> }) {
  const code = read.kind === 'client-error' ? read.code : read.error.error.code
  const request = read.requestId ?? (read.kind === 'api-error' ? read.errorRequestId : null)
  const message = read.kind === 'client-error' ? localMessages[read.code]
    : code === 'API001' ? 'No saved result is available for this run.'
      : code === 'API005' ? denied
        : code === 'API002' ? resultConflict(read.error.error.details.reason)
          : 'Could not read the saved result.'
  const waiting = read.kind === 'api-error' && code === 'API002' && read.error.error.details.reason === 'run_in_progress'
  return <p role={waiting ? 'status' : undefined}><code>{code}</code> {message}{request && <> Request <code>{request}</code></>}</p>
}

function runEvent(events: RunEvent[]) {
  return events.find(item => item.node_instance_id === null && item.attempt_id === null && item.kind.startsWith('run.'))
}

function Summary({ mapped, events, inspectStep, inspecting, saved, usage, children }: StepProps & Pick<Props, 'usage'> & {
  saved?: Saved
  children?: React.ReactNode
}) {
  const event = runEvent(events)
  const state = saved?.result.status ?? event?.kind.slice('run.'.length)
  return <section className="run-summary" data-output={!!saved} aria-label="Run summary" tabIndex={-1}>
    <div className="run-output">
      <div className="result-status">
        {state !== undefined
          ? <RunState run state={state}>{event && <EventKind event={event} />}</RunState>
          : <strong>No run state on this page</strong>}
        {event && <EventDetails event={event} />}
        {state === 'cancelled' && outstanding(events) && <span>Cleanup may still be pending. Check attempts in Run cost.</span>}
        {children}
      </div>
      <ReviewResponse events={events} />
      {saved && <Output saved={saved} usage={usage} />}
    </div>
    <Steps mapped={mapped} events={events} result={saved?.result} inspectStep={inspectStep} inspecting={inspecting} />
  </section>
}

function terminalConflict(read: ResultRead | null) {
  if (read?.kind !== 'api-error' || read.error.error.code !== 'API002') return false
  const reason = read.error.error.details.reason
  return reason === 'run_failed' || reason === 'run_cancelled'
}

function Result({ mapped, namespace, run, graphVersion, marker, expire, onAccessLost, revokeReview, events, inspecting, inspectStep, syncResult,
  usage, revision: page, busy, setFinalAttempt }: Props) {
  const [previousPage, setPreviousPage] = useState(page)
  const [revision, check] = useState(0)
  const automatic = runEvent(events)?.kind === 'run.succeeded'
  const autoRead = automatic && revision === 0
  const recheck = useRef(false)
  const [read, setRead] = useState<ResultRead | null>(null)
  const button = useRef<HTMLButtonElement>(null)

  const finalAttempt = read?.kind === 'ready' ? read.result.attempt_id : undefined
  useLayoutEffect(() => {
    setFinalAttempt(finalAttempt)
    return () => { setFinalAttempt(undefined) }
  }, [finalAttempt, setFinalAttempt])

  if (previousPage !== page) {
    setPreviousPage(page)
    check(0)
    if (!automatic || read?.kind !== 'ready') setRead(null)
  }

  useLayoutEffect(() => {
    if (!revision && !autoRead) return
    const request = new AbortController()
    const aborted = () => request.signal.aborted
    async function load() {
      if (csrfToken() !== marker) { expire(); return }
      const response = await readRunResult(namespace, run, graphVersion, request.signal, () => {
        flushSync(() => {
          setRead(null)
          if (csrfToken() === marker) revokeReview()
          else expire()
        })
      }, { marker, expire, onAccessLost })
      if (aborted()) return
      if (csrfToken() !== marker || (response.kind === 'api-error' && response.status === 401)) {
        expire()
        return
      }
      if (revision && (response.kind === 'ready' || (response.kind === 'api-error' && response.error.error.code === 'API002'))) {
        const refreshed = await syncResult()
        if (aborted()) return
        if (marker !== csrfToken()) { expire(); return }
        if (refreshed && terminal(refreshed) && recheck.current && response.kind === 'api-error'
          && response.error.error.details.reason === 'run_in_progress') {
          check(0)
          return
        }
      }
      if ((response.kind === 'ready' || terminalConflict(response)) && button.current === document.activeElement) {
        button.current?.closest('section')?.focus({ preventScroll: true })
      }
      setRead(response)
    }
    queueMicrotask(() => { if (!request.signal.aborted) void load() })
    return () => { request.abort() }
  }, [namespace, run, graphVersion, marker, expire, onAccessLost, revokeReview, page, revision, syncResult, autoRead])

  const loading = (revision > 0 || automatic) && !read
  return <Summary mapped={mapped} usage={usage} events={events} inspectStep={inspectStep} inspecting={inspecting}
    saved={read?.kind === 'ready' ? read : undefined}>
    <div aria-live="polite">
      {loading && 'Loading saved result…'}
      {read?.kind === 'ready' && <span className="result-announcement">Saved result loaded.</span>}
      {read && read.kind !== 'ready' && read.kind !== 'cancelled' && <Failure read={read} />}
    </div>
    {!inspecting && !terminalConflict(read) && read?.kind !== 'ready' && <button ref={button} type="button" aria-disabled={busy || loading} onClick={() => {
      if (busy || loading) return
      recheck.current = !automatic
      setRead(null)
      check(previous => previous + 1)
    }}>{read ? 'Retry result' : 'Check for result'}</button>}
  </Summary>
}

function RunStatus(props: Props) {
  const { access } = props
  if (access === 'refreshing') return null
  if (access === 'checking') return <Summary {...props}>Checking access…</Summary>
  if (access === 'unavailable') return <Summary {...props}>Check your access in Account and access.</Summary>
  if (access === 'denied') return <Summary {...props}>{denied}</Summary>
  if (props.observedEnd === 'run.failed' || props.observedEnd === 'run.cancelled') {
    const outcome = props.observedEnd === 'run.failed' ? 'Run failed. ' : 'Run cancelled. '
    return <Summary {...props}>
      <span>{!terminal(props.events) && outcome}No saved result. Inspect the events, inputs or available artifacts.</span>
    </Summary>
  }
  return <Result {...props} />
}

function RunReview({ namespace, run, graphVersion, marker, expire, access, id }: Props & { id: string }) {
  const [review, open] = useState(false)
  const opener = useRef<HTMLButtonElement>(null)
  const offset = useRef(0)
  if (review) return <Inbox namespace={namespace} marker={marker} expire={expire}
    initial={{ id, run, graphVersion }} checking={access !== 'reviewer'} close={() => {
      flushSync(() => { open(false) })
      window.scrollTo(0, offset.current)
      restoreFocus(opener.current)
    }} />
  return access === 'reviewer' && <div className="review-prompt">
    <strong>A step is waiting for review</strong>
    <button ref={opener} type="button" onClick={() => {
      offset.current = window.scrollY
      open(true)
    }}>Review in Inbox</button>
  </div>
}

export default function RunSummary(props: Props) {
  const { access, events } = props
  const requests = props.observedEnd ? [] : events.filter(event => reviewRequested(events, event))
  const mixed = boundEnabled()
  const id = !mixed && requests.length === 1 ? requests[0]?.node_instance_id : null
  const keepReview = access === 'reviewer' || access === 'checking' || access === 'refreshing'
  return <>
    {mixed && (access === 'reviewer' || access === 'requestable') && requests.length > 0 && !props.historical && !props.inspecting &&
      <p className="review-prompt">Open Your session and choose {access === 'reviewer' ? 'Inbox or Commit reviews' : 'Commit reviews'} to find the request by run ID.</p>}
    {!mixed && access === 'reviewer' && requests.length > 1 && !props.historical && !props.inspecting &&
      <p className="review-prompt">Several steps await review. Open Inbox from Your session to choose a question.</p>}
    {keepReview && id && !props.historical && !props.inspecting && <RunReview key={id} {...props} id={id.slice(5)} />}
    <RunStatus {...props} />
  </>
}

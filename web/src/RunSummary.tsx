import Usage from './Usage'
import { useLayoutEffect, useRef, useState } from 'react'
import Inbox from './Inbox'
import { csrfToken } from './api/currentSession'
import type { RunEvent } from './api/generated/run-events'
import { hasExactKeys, isRecord } from './api/runEvents'
import { readRunResult, type ResultRead, type RunResult } from './api/runResult'
import { localMessages } from './historyFailure'
import { EventKind } from './EventInspector'
import './runSteps.css'

type Topic = { topic: string; customers: number; message_ids: string[] }
type Saved = Extract<ResultRead, { kind: 'ready' }>
export type ResultAccess = 'checking' | 'unavailable' | 'denied' | 'requestable' | 'reviewer'
type StepProps = {
  events: RunEvent[]
  inspecting: boolean
  inspectStep: (event: RunEvent, stepId: string) => void
}
type Props = StepProps & {
  namespace: string
  run: string
  marker: string
  expire: () => void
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

const states = new Map([
  ['succeeded', ['', 'Succeeded']],
  ['failed', ['×', 'Failed']],
  ['cancelled', ['–', 'Cancelled']],
  ['ready', ['●', 'Ready']],
  ['queued', ['●', 'Queued']],
  ['waiting', ['●', 'Waiting']],
  ['started', ['●', 'Started']],
  ['created', ['–', 'Created']],
])

function State({ state, run }: { state: string; run?: boolean }) {
  const word = states.get(state)
  return word && <strong className="run-state" data-state={state}>
    {state === 'succeeded' ? <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M2 8l4 4 8-9" fill="none" stroke="currentColor" strokeWidth="2" />
    </svg> : <span aria-hidden="true">{word[0]}</span>}
    {run ? 'Run ' + state : word[1]}
  </strong>
}

function Steps({ events, result, inspectStep, inspecting }: StepProps & { result?: RunResult }) {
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
  return <div className="run-steps">
    {nodes.size > 0 && <>
      <h2>Step events on this page</h2>
      <p>Latest node event per instance, newest first</p>
      <ul ref={list}>{Array.from(nodes, ([node, event]) => {
        const state = event.kind.slice('node.'.length)
        const final = result && event.attempt_id === 'att_' + result.attempt_id
        const stepId = 'step-' + event.id
        return <li key={node}>
          {states.has(state) ? <State state={state} /> : <EventKind event={event} />}
          {final && <code>{result.node_path}</code>}
          <button type="button" className="inspect-step" id={stepId} aria-haspopup="dialog"
            aria-label={`Inspect step ${node}`} disabled={inspecting} onClick={() => { inspectStep(event, stepId) }}>
            Inspect step <span aria-hidden="true">→</span>
          </button>
          <code>{node}</code>
        </li>
      })}</ul>
    </>}
    {result && <details>
      <summary>Run identifiers</summary>
      <dl>
        <dt>Graph version</dt><dd><code>{result.graph_version_id}</code></dd>
        <dt>Final attempt</dt><dd><code>{result.attempt_id}</code></dd>
      </dl>
    </details>}
  </div>
}

function Output({ saved }: { saved: Saved }) {
  const topics = report(saved.result.output)
  const title = saved.full ? 'Result JSON' : 'Output JSON'
  const json = <pre tabIndex={0} aria-label={title}>{saved.json.replace(/[\p{Bidi_Control}\p{Zl}\p{Zp}]/gu,
    character => '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'))}</pre>
  return <>
    <div className="output-heading">
      <h2>{topics ? 'Feedback report' : title}</h2>
      <span>Final step <code>{saved.result.node_path}</code></span>
    </div>
    {topics ? <>
      <Report topics={topics} />
      <details><summary>{title}</summary>{json}</details>
    </> : json}
    <Usage result={saved.result} />
  </>
}

const denied = 'You need transcript access in this namespace to read saved results.'

function Failure({ read }: { read: Exclude<ResultRead, Saved | { kind: 'cancelled' }> }) {
  const code = read.kind === 'client-error' ? read.code : read.error.error.code
  const request = read.requestId ?? (read.kind === 'api-error' ? read.errorRequestId : null)
  const message = read.kind === 'client-error' ? localMessages[read.code]
    : code === 'API001' ? 'No saved result is available for this run.'
      : code === 'API005' ? denied
        : code === 'API002' ? 'The saved result exceeded the read limit.'
          : 'Could not read the saved result.'
  return <p><code>{code}</code> {message}{request && <> Request <code>{request}</code></>}</p>
}

function runEvent(events: RunEvent[]) {
  return events.find(item => item.node_instance_id === null && item.attempt_id === null && item.kind.startsWith('run.'))
}

function Summary({ events, inspectStep, inspecting, saved, children }: StepProps & {
  saved?: Saved
  children?: React.ReactNode
}) {
  const state = saved?.result.status ?? runEvent(events)?.kind.slice('run.'.length)
  return <section className="run-summary" aria-label="Run summary" tabIndex={-1}>
    <div className="run-output">
      <div className="result-status">
        {state && states.has(state) ? <State run state={state} /> : <strong>Saved result</strong>}
        {children}
      </div>
      {saved && <Output saved={saved} />}
    </div>
    <Steps events={events} result={saved?.result} inspectStep={inspectStep} inspecting={inspecting} />
  </section>
}

function Result({ namespace, run, marker, expire, revokeReview, events, inspecting, inspectStep }: Props) {
  const [revision, check] = useState(() => runEvent(events)?.kind === 'run.succeeded' ? 1 : 0)
  const [read, setRead] = useState<ResultRead | null>(null)
  const button = useRef<HTMLButtonElement>(null)

  useLayoutEffect(() => {
    if (!revision) return
    const request = new AbortController()
    async function load() {
      if (csrfToken() !== marker) { expire(); return }
      const response = await readRunResult(namespace, run, request.signal)
      if (request.signal.aborted) return
      if (csrfToken() !== marker || (response.kind === 'api-error' && response.status === 401)) {
        expire()
        return
      }
      if ((response.kind === 'api-error' && response.status === 403)
        || (response.kind === 'client-error' && response.reason === 'status_envelope')) revokeReview()
      if (response.kind === 'ready' && button.current === document.activeElement) {
        button.current?.closest('section')?.focus({ preventScroll: true })
      }
      setRead(response)
    }
    queueMicrotask(() => { if (!request.signal.aborted) void load() })
    return () => { request.abort() }
  }, [namespace, run, marker, expire, revokeReview, revision])

  const loading = revision > 0 && !read
  return <Summary events={events} inspectStep={inspectStep} inspecting={inspecting}
    saved={read?.kind === 'ready' ? read : undefined}>
    <div aria-live="polite">
      {loading && 'Loading saved result…'}
      {read?.kind === 'ready' && <span className="result-announcement">Saved result loaded.</span>}
      {read && read.kind !== 'ready' && read.kind !== 'cancelled' && <Failure read={read} />}
    </div>
    {!inspecting && read?.kind !== 'ready' && <button ref={button} type="button" aria-disabled={loading} onClick={() => {
      if (loading) return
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
  return <Result {...props} />
}

function RunReview({ namespace, run, marker, expire, access, id }: Props & { id: string }) {
  const [review, open] = useState(false)
  if (review) return <Inbox namespace={namespace} marker={marker} expire={expire}
    initial={{ id, run }} checking={access !== 'reviewer'} close={() => { open(false) }} />
  return access === 'reviewer' && <button type="button" onClick={() => { open(true) }}>Review in Inbox</button>
}

export default function RunSummary(props: Props) {
  const { access, events } = props
  const waiting = events.find(event => event.kind === 'node.waiting' && event.node_instance_id)
  const id = waiting?.node_instance_id
  const requested = id && events.some(event => event.kind === 'approval.requested' && event.node_instance_id === id)
    && events.find(event => event.node_instance_id === id && event.kind.startsWith('node.')) === waiting
  const keepReview = access === 'reviewer' || access === 'checking' || access === 'refreshing'
  return <>
    <RunStatus {...props} />
    {keepReview && requested && !props.inspecting && <RunReview key={id} {...props} id={id.slice(5)} />}
  </>
}

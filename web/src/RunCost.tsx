import Icon from './Icon'
import { useLayoutEffect, useRef, useState } from 'react'
import { csrfToken } from './api/currentSession'
import { readRunCost, type Cost, type CostRead, type CostTree, type Counts, type Price } from './api/runCost'
import { tokenLabels } from './api/runResult'
import { restoreFocus } from './runNavigation'
import { HistoryTime } from './EventInspector'
import { localMessages } from './historyFailure'
import RunState from './RunState'
import './runCost.css'

function labels(values: string[]) {
  return values.map(value => value === 'api_key' ? 'API key' : value.replaceAll('_', ' ')).join(', ')
}

function amount(row: Price) {
  if (row.pricing_status === 'not_billable') return 'Subscription · no USD estimate'
  if (row.usd_estimate !== null) return 'Estimated USD ' + row.usd_estimate
  if (row.known_usd_estimate !== null) return 'Total unknown · known subtotal USD ' + row.known_usd_estimate
  return 'USD unknown'
}

function CostTime({ timestamp }: { timestamp: string }) {
  return <HistoryTime timestamp={timestamp.length === 20 ? timestamp.replace(/Z$/u, '.000000Z') : timestamp} />
}

function Tokens({ counts }: { counts: Counts }) {
  return <dl>{(Object.keys(tokenLabels) as (keyof typeof tokenLabels)[]).map(key => {
    const value = counts[key].toLocaleString('en-US')
    const known = !counts.unknown_token_fields.includes(key)
    return <div key={key}><dt>{tokenLabels[key]}</dt>
      <dd>{known ? value : counts[key] ? 'At least ' + value : 'Unknown'}</dd></div>
  })}</dl>
}

type Attempt = CostTree['nodes'][number]['attempts'][number]

function pendingUsage(cost: Cost, attempts: Attempt[]) {
  if (cost.models.length || cost.missing_report_attempts || !attempts.some(item => item.unsettled)) return null
  return attempts.every(item => item.status === 'created' || item.status === 'claimed')
    ? 'Waiting for attempt to start (no usage recorded yet)'
    : 'No usage recorded yet'
}

function coverage(cost: Cost, attempts: Attempt[]) {
  return pendingUsage(cost, attempts) ?? amount(cost) + ' · ' + cost.completeness + ' usage coverage'
}

function Breakdown({ cost }: { cost: Cost }) {
  return <>
    {cost.observed_at && <p>Oldest observation <CostTime timestamp={cost.observed_at} /></p>}
    {cost.completeness === 'partial' && cost.pricing_status === 'not_billable' && cost.models.length > 0
      && !cost.missing_report_attempts && !cost.attribution_gap_attempts && !cost.observation_gap_attempts
      && <p>Subscription usage — tokens recorded without USD estimate</p>}
    {cost.missing_report_attempts > 0 && <p>Attempts missing reports · {cost.missing_report_attempts}</p>}
    {cost.attribution_gap_attempts > 0 && <p>Attempts with unattributed usage · {cost.attribution_gap_attempts}</p>}
    {cost.observation_gap_attempts > 0 && <p>Attempts with gaps in observations · {cost.observation_gap_attempts}</p>}
    {cost.models.map(row => <div className="cost-model" key={row.model}>
      <div><strong><bdi>{row.model}</bdi></strong>
        <p>{labels(row.billing_classes)} · {labels(row.bases)}</p>
        <p>{amount(row)} · {row.completeness} usage coverage</p>
      </div>
      <Tokens counts={row} />
    </div>)}
  </>
}

type Target = { attempt: string; node: string | null }

function AttemptCost({ item, selected = false }: { item: Attempt; selected?: boolean }) {
  return <div className="cost-attempt">
    <div className="cost-heading">
      <RunState state={item.status} attempt={item.node_path + ' #' + String(item.number)} />
      <span>{coverage(item.cost, [item])}</span>
    </div>
    {item.cancel_cause && <p>Cancellation requested · {item.cancel_cause}</p>}
    {item.unsettled && <p>Unsettled · resource release is unconfirmed.</p>}
    {selected ? <p>Read <CostTime timestamp={item.cost.as_of} /></p> : <code>{item.attempt_id}</code>}
    <Breakdown cost={item.cost} />
  </div>
}

function Ledger({ tree, target }: { tree: CostTree; target?: Target }) {
  const attempts = tree.nodes.flatMap(node => node.attempts)
  if (target) {
    const item = attempts.find(row => row.attempt_id === target.attempt
      && (target.node === null || row.node_instance_id === target.node))
    return item ? <AttemptCost item={item} selected />
      : <p role="status">This attempt is missing from the run cost report.</p>
  }
  const pending = pendingUsage(tree.cost, attempts)
  const interim = tree.cost.models.length > 0 && attempts.some(item => item.unsettled)
  return <>
    <div className="cost-total">
      <div><strong>{interim ? 'Run subtotal · in progress (unsettled)' : 'Run total'}</strong>{pending ? <p>{pending}</p>
        : <><p>{amount(tree.cost)}</p><p>{tree.cost.completeness} usage coverage</p></>}
        <p>Read <CostTime timestamp={tree.cost.as_of} /></p></div>
      {!pending && <Tokens counts={tree.token_totals} />}
    </div>
    <Breakdown cost={tree.cost} />
    {!tree.nodes.length && <p>No attempts recorded.</p>}
    {tree.nodes.map(node => <section key={node.node_path}>
      <h3>Step {node.node_path} · {coverage(node.cost, node.attempts)}</h3>
      {node.attempts.map(item => <AttemptCost key={item.attempt_id} item={item} />)}
    </section>)}
  </>
}

type Failure = Extract<CostRead, { kind: 'api-error' | 'client-error' }>

function CostFailure({ failure }: { failure: Failure }) {
  const code = failure.kind === 'client-error' ? failure.code : failure.error.error.code
  const message = failure.kind === 'client-error' ? localMessages[failure.code] + ' Refresh cost to try again.'
    : code === 'API001' ? 'No cost report was found for this run. Check the run ID.'
      : code === 'API002' ? 'The run cost exceeded the read limit.'
        : code === 'API011' ? 'The cost service is unavailable. Refresh cost later.'
          : 'Could not read the run cost. Refresh cost to try again.'
  const { requestId } = failure
  const other = failure.kind === 'api-error' && failure.errorRequestId
  return <p role="status"><code>{code}</code> {message}
    {requestId && <> Request <code>{requestId}</code></>}
    {other && other !== requestId && <> Error request <code>{other}</code></>}
  </p>
}

type Props = {
  namespace: string
  run: string
  target?: Target
  marker: string
  expire: () => void
  onAccessLost: (status: 401 | 403) => void
  syncing: boolean
  syncHistory?: () => void
  denied: (failure: Failure) => void
}

export default function RunCost({ namespace, run, target, marker, expire, denied, onAccessLost, syncing, syncHistory }: Props) {
  const [view, show] = useState<CostRead | 'loading' | null>(null)
  const pending = useRef<AbortController | null>(null)
  const opener = useRef<HTMLButtonElement>(null)
  useLayoutEffect(() => () => { pending.current?.abort(); pending.current = null }, [])

  async function load() {
    if (marker !== csrfToken()) { expire(); return }
    if (pending.current || syncing) return
    const request = new AbortController()
    pending.current = request
    show('loading')
    const read = await readRunCost(namespace, run, marker, request.signal, onAccessLost)
    if (pending.current !== request) return
    pending.current = null
    if (marker !== csrfToken()) { expire(); return }
    if (read.kind === 'api-error' || read.kind === 'client-error') {
      if (read.status === 401) { expire(); return }
      if (read.status === 403) { denied(read); return }
    }
    show(read)
    if (read.kind === 'ready') syncHistory?.()
  }

  return <section className="run-cost" data-expanded={!!view} aria-label={target ? 'Attempt cost' : 'Run cost'}>
    <div className="cost-heading">
      {!target && <h2>Run cost</h2>}
      <button type="button" ref={opener} data-inspect={target ? undefined : 'Cost'}
        aria-label={!view && !target ? 'Show cost by attempt' : undefined} aria-disabled={syncing || view === 'loading'} onClick={() => { void load() }}>
        {view ? 'Refresh cost' : target ? 'Show attempt cost' : <><Icon name="cost" />Cost</>}</button>
      {view && <button type="button" onClick={() => {
        pending.current?.abort()
        pending.current = null
        show(null)
        queueMicrotask(() => {
          if (opener.current) restoreFocus(opener.current.getClientRects().length ? opener.current : document.getElementById('more-actions'))
        })
      }}>Hide cost</button>}
    </div>
    {view === 'loading' ? <p role="status">Reading recorded usage…</p>
      : view?.kind === 'ready' ? <Ledger tree={view.tree} target={target} />
        : view?.kind === 'api-error' || view?.kind === 'client-error' ? <CostFailure failure={view} /> : null}
  </section>
}

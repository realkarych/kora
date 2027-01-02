import { useCallback, useLayoutEffect, useRef, useState, type ReactNode, type Ref } from 'react'
import { flushSync } from 'react-dom'
import type { RunEvent } from './api/generated/run-events'
import './eventId.css'
import { settlement, terminal } from './runStates'
import { ResultLink, StepFailure } from './StepActions'
import { stepKind } from './stepEvidence'
import TimelineEvents, { Freshness, TimelineInspector } from './TimelineEvents'
import { useRunOverview, type EventScope } from './useRunOverview'
import { changedStep, useRunHistory, type RunHistory } from './useRunHistory'
import Icon from './Icon'
import RunTools from './RunTools'
import RunIdentity from './RunIdentity'
import RunGraph from './RunGraph'
import RunOverview, { TimingPanel } from './RunOverview'
import { useTopology } from './useTopology'
import RunCost from './RunCost'
import RunPatches from './RunPatches'
import { useRunPatches } from './useRunPatches'
import RunReview from './RunReview'
import AttemptTrace from './AttemptTrace'
import type { Detail } from './api/artifacts'
import RunArtifacts from './RunArtifacts'
import { InputPreview, RunInputs, RunVersion } from './RunInputs'
import RunCancellation, { RunCleanup } from './RunCancellation'
import ActionStatus from './ActionStatus'
import './artifacts.css'
import RunDestination from './RunDestination'
import RunSummary, { type ResultAccess } from './RunSummary'
import { restoreFocus, type RunNavigation } from './runNavigation'
import { csrfToken } from './api/currentSession'

type Scope = { namespace: string; run: string }
type TimelineProps = Scope & {
  access: ResultAccess
  unlisted: boolean
  navigation: RunNavigation
  newRun: (graph: string) => void
  graphRuns: (graph: string) => void
  visit: (run: string, offset: number) => boolean
  marker: string
  suspended: boolean
  submitting: boolean
  queues: ReactNode
  runHeading: Ref<HTMLHeadingElement>
  back: ReactNode
  expire: () => void
  refreshed: () => void
  revokeReview: () => void
  denyTranscripts: () => void
}

function GraphNotice({ loading, failure, retry }: ReturnType<typeof useTopology>) {
  if (loading) return <p className="graph-notice" role="status">Loading graph…</p>
  if (!failure) return null
  const missingGraph = failure.status === 404 && failure.code === 'API001'
  return <div className="graph-notice" role="status">
    {failure.status === 503 && failure.code === 'API011'
      ? 'The graph service is temporarily busy' : 'Graph unavailable'} ({failure.code}).
    {missingGraph && ' The catalog has no map for this version. It may be an unpublished candidate.'}
    {' '}Recorded events are still available.
    {failure.requestId && <span>Request <code>{failure.requestId}</code></span>}
    {failure.errorRequestId && failure.errorRequestId !== failure.requestId
      && <span>Error request <code>{failure.errorRequestId}</code></span>}
    {!missingGraph && <button type="button" onClick={retry}>Retry graph</button>}
  </div>
}

function useTranscriptAccess({ namespace, run, marker, expire, access, revokeReview }:
  Pick<TimelineProps, 'namespace' | 'run' | 'marker' | 'expire' | 'access' | 'revokeReview'>) {
  const [inputsDenied, setInputsDenied] = useState(false)
  const [traceDenied, denyTrace] = useState(false)
  const recheck = useCallback(() => {
    setInputsDenied(false)
    denyTrace(false)
  }, [])
  const onAccessLost = useCallback(() => {
    flushSync(() => {
      if (marker !== csrfToken()) expire()
      else denyTrace(true)
    })
  }, [marker, expire])

  const scope = { namespace, run, marker, expire, onAccessLost }
  const resultDenied = useCallback(() => {
    denyTrace(true)
    revokeReview()
  }, [revokeReview])
  const canReadInputs = access !== 'denied' && !inputsDenied
  const denyInputs = () => { setInputsDenied(true) }
  return { scope, canReadInputs, denyInputs, allowed: canReadInputs && !traceDenied, recheck, resultDenied }
}

function useRunEvidence(transcripts: ReturnType<typeof useTranscriptAccess>,
  { display, availability, summary, denyHistory }: Pick<RunHistory, 'display' | 'availability' | 'summary' | 'denyHistory'>,
  denyTranscripts: () => void) {
  const { scope, canReadInputs, denyInputs, allowed } = transcripts
  const { page, observedEnd, historical, finished } = display
  const { inspectable } = availability
  const artifacts = inspectable && document.querySelector('meta[name="kora-artifacts"]')?.getAttribute('content') === 'enabled'
  const completion = artifacts && page && availability.followCompletions
    ? page.items.find(event => (event.kind.startsWith('node.') && settlement(event))
      || (event.kind === observedEnd && !event.node_instance_id && !event.attempt_id))?.id : undefined
  const compare = artifacts && canReadInputs && !!page
  const artifactScope = { ...scope, denyInputs: canReadInputs ? denyInputs : undefined,
    compareInputs: (item: Detail) => compare && <RunInputs scope={scope} page={page} compare={item} deny={denyInputs} /> }
  const success = page?.items.find(event => event.attempt_id
    && (event.kind === 'attempt.succeeded' || event.kind === 'node.succeeded'))?.attempt_id
  const patches = useRunPatches(scope, inspectable && !!availability.evidence
    && !!(success || finished || historical || page?.next_cursor), success ?? undefined, summary.revision,
    () => { denyHistory({ kind: 'denied', requestId: null }) })
  const patchProps = { scope, result: patches.result, allowed,
    deny: () => { denyTranscripts(); patches.refresh() } }

  function attemptTools(attempt: string, node: string | null) {
    if (!inspectable) return null
    return <>
      <RunPatches {...patchProps} attempt={attempt} />
      {artifacts && <RunArtifacts key={attempt} {...artifactScope} attempt={attempt} node={node} />}
      {compare && <RunArtifacts key={JSON.stringify([attempt, page.graph, page.graph_version_id, page.graph_version_number])}
        {...scope} attempt={attempt} node={node}
        denyInputs={denyInputs} comparison={{ page, render: (item, json) => <InputPreview run={scope.run} compare={item} json={json} /> }} />}
      {allowed
        ? <AttemptTrace key={'trace-' + attempt} scope={scope} attempt={attempt} denied={denyTranscripts} />
        : <p className="attempt-context" id="trace-denied" tabIndex={-1} aria-live="polite">
          Transcripts access required to inspect attempt trace.
        </p>}
    </>
  }
  const inspections = page && inspectable && <>
    {canReadInputs && <RunInputs scope={scope} page={page} deny={denyInputs} />}
    {artifacts && <RunArtifacts {...artifactScope} completion={completion} />}
    <ActionStatus {...scope} />
  </>
  return { inspections, artifacts, attemptTools, patches: <RunPatches {...patchProps} /> }
}

type RangeHistory = Pick<RunHistory, 'display' | 'graph' | 'position' | 'availability' | 'focus' | 'denyHistory'>

function useEventRange(scope: EventScope, { display, graph, position, availability, focus, denyHistory }: RangeHistory) {
  const { page, historical, busy } = display
  const { heading } = focus
  const topology = useTopology(scope, page, !!availability.evidence)
  useLayoutEffect(() => {
    if (topology.definition && heading.current?.matches(':focus-visible')) {
      heading.current.scrollIntoView({ block: 'nearest' })
    }
  }, [topology.definition, heading])
  const { nodeFilter, filter } = graph
  const filtered = topology.definition && !position.origin && nodeFilter && page?.items.some(item => item.node_instance_id === nodeFilter)
    ? nodeFilter : null
  if (nodeFilter && !filtered) filter(null)
  const overview = useRunOverview(scope, availability.evidence, historical, requestId => { denyHistory({ kind: 'denied', requestId }) })
  const inactive = busy || !!position.origin || !!position.selection
  const inspect = (event: RunEvent, opener?: string) => { position.inspectRecorded(overview, event, opener) }
  const controls = availability.evidence && (historical || page?.next_cursor || overview.state)
    && <RunOverview overview={overview} busy={inactive} />
  const timing = availability.evidence && <TimingPanel overview={overview} page={availability.evidence} historical={historical}
    inspect={inspect} busy={inactive} />
  return { topology, filtered, snapshot: overview.snapshot, controls, timing, paging: availability.paging || !!overview.state?.loading,
    inspect: overview.snapshot ? inspect : position.inspectNode }
}

type HeaderProps = Pick<TimelineProps, 'run' | 'runHeading' | 'back' | 'submitting'> & {
  display: RunHistory['display']
  paging: Pick<RunHistory['paging'], 'reload' | 'reloadLatest' | 'refreshing'>
  newRun?: TimelineProps['newRun']
  latest: RunHistory['focus']['latest']
  finalAttempt?: string
  inspect?: () => void
}

function TimelineHeader({ display, paging, latest, finalAttempt, run, runHeading, back, inspect, newRun, submitting }: HeaderProps) {
  const { page, historical, observedEnd, busy, stale } = display
  return <div className="run-graph run-header">
    <RunIdentity run={run} page={page} historical={historical} observedEnd={observedEnd}
      finalAttempt={finalAttempt} heading={runHeading} back={back} inspect={inspect} />
    {paging.reload !== undefined && <div className="timeline-actions">
      <span className="refreshing" data-visible={paging.refreshing}>Refreshing…</span>
      {paging.reload && <button type="button" ref={latest} aria-label="Reload latest" title="Reload latest"
        aria-disabled={busy} onClick={() => { paging.reloadLatest() }}><Icon name="refresh" /></button>}
      {page && newRun && <button className="primary" type="button" disabled={!!stale || submitting}
        onClick={() => { newRun(page.graph) }}><Icon name="play" />New run <span>on default</span></button>}
    </div>}
  </div>
}

export default function RunTimeline(props: TimelineProps) {
  const { run, namespace, marker, expire, navigation, suspended, unlisted, access, refreshed, submitting, visit } = props
  const [uncertainCancellation, setUncertainCancellation] = useState(false)
  const [finalAttempt, setFinalAttempt] = useState<string>()
  const [tabs, setTabs] = useState<HTMLDivElement | null>(null)
  const [reviewSlot, setReviewSlot] = useState<HTMLDivElement | null>(null)
  const tools = useRef<HTMLDivElement>(null)

  const transcripts = useTranscriptAccess(props)
  const { scope, recheck } = transcripts
  const history = useRunHistory(scope, { navigation, suspended, unlisted, access, refreshed, recheck })
  const { display, position, graph, paging, focus } = history
  const { page, historical, busy, finished, observedEnd } = display
  const { source, selection, origin } = position
  const { attachGraph, initial, filter } = graph
  const range = useEventRange(scope, history)
  const { topology, snapshot, controls } = range
  const evidence = useRunEvidence(transcripts, history, props.denyTranscripts)
  const { inspectable } = history.availability
  const cancelled = observedEnd === 'run.cancelled'
  const more = !position.active && page && !suspended
  const commands = more && inspectable
  const stepPaging = !origin && !selection && history.availability.evidence
  const inspected = selection ?? origin?.selection
  const destination = page && !suspended && <RunDestination namespace={namespace} run={run} busy={busy || submitting}
    visit={(target, offset) => {
      if (marker !== csrfToken()) { expire(); return false }
      return visit(target, offset)
    }} />

  const cost = history.availability.cost && !origin && <RunCost
    syncing={busy}
    syncHistory={!source && !historical ? paging.syncCost : undefined}
    key={selection?.attempt}
    target={selection?.attempt ? { attempt: selection.attempt, node: selection.node } : undefined}
    {...scope}
    denied={history.denyHistory} />

  function jump(target: 'Result' | 'Inputs' | 'Artifacts' | 'Actions' | 'Version') {
    if (source) flushSync(position.close)
    if (target === 'Result') {
      const result = document.getElementById('run-result')
      result?.focus({ preventScroll: true })
      result?.scrollIntoView({ block: 'start' })
      return
    }
    const button = tools.current?.querySelector<HTMLButtonElement>(`[data-inspect="${target}"]`)
    restoreFocus(button ?? null)
    button?.click()
  }

  function stepActions(event: RunEvent, attempt?: string | null, inspector = false) {
    if (!inspectable || origin || (attempt && attempt !== event.attempt_id)) return null
    if (event.kind === 'node.succeeded' && event.attempt_id === finalAttempt) {
      return <ResultLink inspector={inspector} jump={() => { jump('Result') }} />
    }
    if (event.kind !== 'node.failed') return null
    return <StepFailure event={event} items={page?.items ?? []} kind={stepKind(topology.definition, event.node_path)}
      canReadInputs={transcripts.canReadInputs} artifacts={inspector && evidence.artifacts} jump={jump} />
  }

  return <>
    <TimelineHeader display={display} paging={paging} latest={focus.latest} run={run} runHeading={props.runHeading}
      back={props.back} finalAttempt={finalAttempt} submitting={submitting}
      inspect={commands ? () => { jump('Version') } : undefined}
      newRun={!position.inspecting && !suspended ? props.newRun : undefined} />
    {more && cost && <button type="button" className="skip-tools" onClick={() => {
      const button = tools.current?.querySelector<HTMLButtonElement>('[data-inspect="Cost"]')
      restoreFocus(button?.getClientRects().length ? button : document.getElementById('more-actions'))
    }}>Skip to run tools</button>}
    {page && <div className="page-freshness" aria-live={position.active ? 'off' : 'polite'}><Freshness display={display} /></div>}
    {position.issue === 'step-changed' && <p className="review-prompt" role="status">{changedStep}</p>}
    <GraphNotice {...topology} />
    <div className="run-workspace" data-mapped={!!topology.definition}>
      <RunTools ref={tools} tabs={setTabs} review={setReviewSlot} destination={more && destination} cost={!source && cost}
        inspections={commands && evidence.inspections}>
        {more && <>
          {commands && <RunVersion scope={scope} page={page} />}
          <button type="button" disabled={!!display.stale || submitting} onClick={() => { props.graphRuns(page.graph) }}>
            <Icon name="runs" />Runs for this graph
          </button>
          <button type="button" onClick={() => { restoreFocus(focus.heading.current) }}><Icon name="history" />Events</button>
          {commands && <>
            <RunCancellation {...scope} events={page.items} finished={finished} refresh={paging.reloadLatest} uncertain={setUncertainCancellation} />
            {cancelled && <RunCleanup {...scope} uncertain={setUncertainCancellation} />}
          </>}
        </>}
      </RunTools>
      {uncertainCancellation && inspectable && !source && <p className="delivery-warning" role="status">
        Cancellation delivery is unknown. {cancelled ? 'Check cleanup for this run.' : finished
          ? 'Reload latest to check the run status.' : 'Preview cancellation again to check this run.'}
      </p>}
      {!topology.definition && !topology.loading && controls && <div className="graph-context">{controls}</div>}
      {page && topology.definition && <RunGraph tabs={tabs} key={page.graph_version_id} definition={topology.definition}
        ref={attachGraph} version={page.graph_version_id} initial={initial?.version === page.graph_version_id ? initial : undefined}
        events={snapshot?.events ?? page.items} finished={snapshot ? !!terminal(snapshot.events) : finished}
        historical={historical} context={controls} overview={!!snapshot}
        queues={props.queues} paging={range.paging} busy={busy} inspect={range.inspect} stepActions={stepActions}
        earlierPage={stepPaging && page.next_cursor != null ? () => { paging.earlier(true) } : undefined}
        latestPage={stepPaging && historical ? () => { paging.reloadLatest(true) } : undefined}
        filtered={range.filtered} filter={filter} />}
      <div className="run-report">
        {commands && !historical && !unlisted &&
          <RunReview slot={reviewSlot} key={namespace + run + page.graph_version_id + marker + access} {...scope} version={page.graph_version_id} visit={visit} />}
        {evidence.patches}
        {page && history.availability.summary && <RunSummary mapped={!!topology.definition} key={page.graph_version_id} graphVersion={page.graph_version_id}
          historical={historical} {...scope} observedEnd={observedEnd} {...history.summary} busy={busy}
          events={page.items} revokeReview={transcripts.resultDenied} inspectStep={position.inspectNode} setFinalAttempt={setFinalAttempt}
          access={history.availability.summary} inspecting={position.inspecting} />}
        {range.timing}
      </div>
      <TimelineEvents display={display} notice={history.notice} focus={focus} paging={paging} position={position}
        filtered={range.filtered} clearFilter={() => { filter(null) }} compact={!!topology.definition}>
        {!suspended && <TimelineInspector display={display} paging={paging} position={position} run={run} cost={cost}
          stepActions={source && stepActions(source, selection?.attempt, true)}
          attemptTools={inspected?.attempt && evidence.attemptTools(inspected.attempt, inspected.node)}>
          {destination}
        </TimelineInspector>}
      </TimelineEvents>
    </div>
  </>
}

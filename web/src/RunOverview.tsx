import { HistoryTime } from './HistoryTime'
import type { useRunOverview } from './useRunOverview'

type Props = { overview: ReturnType<typeof useRunOverview>; busy: boolean }

export default function RunOverview({ overview, busy }: Props) {
  const { state, snapshot, load, clear } = overview
  const loading = state?.loading
  const inactive = busy || !!loading
  return <div className="overview-controls">
    <button type="button" aria-pressed={!!snapshot} disabled={busy}
      onClick={() => { if (loading || snapshot) clear(); else void load() }}>
      {loading ? 'Cancel overview' : 'Run overview'}
    </button>
    <span role="status">
      {snapshot ? <>
        <strong>{snapshot.earlier ? 'Earlier range · partial' : snapshot.complete ? 'Complete snapshot' : 'Partial snapshot'}</strong>
        {' · '}{snapshot.events.length} events across {snapshot.pages} {snapshot.pages === 1 ? 'page' : 'pages'}
        {' · '}<HistoryTime timestamp={snapshot.observed} />
        {state?.stale && <strong> · Latest events changed</strong>}
        {snapshot.earlier && ' · Newer events excluded.'}
        {snapshot.interrupted ? ' · Could not verify the next page.' : snapshot.next && ' · Older events excluded.'}
      </> : 'States from this event page. Choose Run overview to check across pages.'}
      {loading && ' Reading events…'}
      {state?.failed && ' Could not load this range. Try again.'}
    </span>
    {snapshot && <>
      {(snapshot.next || snapshot.earlier) && <button type="button" aria-disabled={inactive || !snapshot.next}
        onClick={() => { if (!inactive && snapshot.next) void load(snapshot.next) }}>Earlier range</button>}
      <button type="button" aria-disabled={inactive} onClick={() => { if (!inactive) void load() }}>
        {snapshot.earlier ? 'Latest overview' : 'Refresh overview'}
      </button>
    </>}
  </div>
}

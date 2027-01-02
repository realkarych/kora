import { useLayoutEffect, useRef, type Dispatch, type RefObject, type SetStateAction } from 'react'
import type { Matrix } from './api/benchmark'
import { restoreFocus } from './runNavigation'
import BenchmarkScatter, { type Axis } from './BenchmarkScatter'
import { HistoryTime } from './HistoryTime'

export type History = {
  open: boolean
  expanded: Set<string>
  axes: Map<string, Axis>
}

function matrixSummary(report: Matrix) {
  const others = report.scores.filter(score => score.id !== report.baseline && score.id !== 'code').map(score => score.id)
  const shown = others.slice(0, 2).join(', ')
  const extra = others.length > 2 ? ' +' + String(others.length - 2) : ''
  return shown ? report.baseline + ' vs ' + shown + extra : report.baseline
}

type Props = {
  matrices: Matrix[]
  history: History
  change: Dispatch<SetStateAction<History>>
  pendingFocusRef: RefObject<string | null>
}

export default function BenchmarkHistory({ matrices, history, change, pendingFocusRef }: Props) {
  const details = useRef<HTMLDetailsElement>(null)
  const { open, expanded, axes } = history
  useLayoutEffect(() => {
    const focus = pendingFocusRef.current
    if (!focus) return
    pendingFocusRef.current = null
    if (!details.current?.open || !expanded.has(focus) || document.activeElement !== document.body) return
    const buttons = details.current.querySelectorAll<HTMLButtonElement>('button[data-history-key]')
    const match = Array.from(buttons).find(button => button.dataset.historyKey === focus)
    if (!match) return
    restoreFocus(match)
    queueMicrotask(() => {
      if (document.activeElement === match) match.scrollIntoView({ block: 'nearest' })
    })
  }, [pendingFocusRef, matrices, expanded])

  function toggle(key: string) {
    change(previous => {
      const expanded = new Set(previous.expanded)
      if (!expanded.delete(key)) expanded.add(key)
      return { ...previous, expanded }
    })
  }

  function plot(report: Matrix) {
    return <BenchmarkScatter key={report.key} report={report} axis={axes.get(report.key)}
      setAxis={axis => { change(previous => ({ ...previous, axes: new Map(previous.axes).set(report.key, axis) })) }} />
  }

  const latest = matrices.find(report => report.state === 'finished')
  const older = matrices.filter(report => report.state === 'finished' && report !== latest)
  return <>
    {matrices.filter(report => report.state !== 'finished' || report === latest).map(plot)}
    {older.length > 0 && <details ref={details} className="benchmark-history" open={open}
      onToggle={event => {
        const open = event.currentTarget.open
        change(previous => ({ ...previous, open }))
      }}>
      <summary>Older completed Quality vs Cost results ({older.length})</summary>
      {open && <ul className="benchmark-history-list">{older.map(report => {
        const shown = expanded.has(report.key)
        return <li key={report.key}>
          <button type="button" data-history-key={report.key} aria-expanded={shown} onClick={() => { toggle(report.key) }}>
            <span className="benchmark-history-head">
              {report.at && <HistoryTime timestamp={report.at} />}
              <strong><bdi>{matrixSummary(report)}</bdi></strong>
            </span>
            <span className="benchmark-history-meta">{report.mode === 'live' ? 'Live' : 'Recorded'} · {report.state} · {report.completed}/{report.trials} trials · {report.scores.length} variants</span>
            <span className="benchmark-history-foot">
              <code title={report.key}><bdi>{report.key}</bdi></code>
              <span>{shown ? 'Hide plot' : 'Show plot'}</span>
            </span>
          </button>
          {shown && plot(report)}
        </li>
      })}</ul>}
    </details>}
  </>
}

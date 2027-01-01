import { useCallback, useLayoutEffect, useRef } from 'react'
import type { Inspection } from './runInspection'
import { inView, restoreFocus } from './runNavigation'

function stepTarget(active: Element | null) {
  return !active || active === document.body || active.id === 'step-title' || !!active.closest('.step-paging')
}

export function useHistoryFocus(view: { kind: 'loading' | 'ready' | 'failed' | 'unlisted' }, suspended: boolean) {
  const earlier = useRef<HTMLButtonElement>(null)
  const latest = useRef<HTMLButtonElement>(null)
  const retryButton = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const restore = useRef<'history' | 'cancellation' | 'step' | null>(null)

  useLayoutEffect(() => {
    if (view.kind === 'unlisted') restore.current = 'history'
    if (view.kind === 'loading' || !restore.current) return
    const mode = restore.current
    restore.current = null
    if (suspended || document.querySelector('dialog[open]')) return
    if (mode === 'cancellation') {
      if (document.activeElement === document.body) restoreFocus(document.getElementById('check-cleanup') ?? heading.current)
      return
    }
    if (mode === 'step') {
      if (stepTarget(document.activeElement)) restoreFocus(document.getElementById('step-title') ?? heading.current)
      return
    }
    const target = view.kind === 'ready' ? heading.current : retryButton.current ?? latest.current ?? heading.current
    target?.focus()
  }, [view, suspended])

  const focusHistory = useCallback(() => { restore.current = 'history' }, [])
  const trackFocus = useCallback((fromStep: boolean, signal: AbortSignal) => {
    let keepStepFocus = fromStep
    const movedFocus = (event: FocusEvent) => {
      if (!(event.target instanceof Element) || !event.target.closest('.step-paging')) keepStepFocus = false
    }
    if (fromStep) document.addEventListener('focusin', movedFocus, { capture: true, signal })

    function release() {
      if (fromStep) document.removeEventListener('focusin', movedFocus, true)
    }

    function failed(target?: Inspection) {
      const active = document.activeElement
      const lostOpener = target && (!active || active === document.body || active.id === target.exact?.opener)
      if (lostOpener || (active && (active === earlier.current || active === latest.current || active === retryButton.current
        || active.closest('.history-layout, .open-run, .run-destination, .run-cost')))
        || (keepStepFocus && stepTarget(active))) focusHistory()
    }

    function ready(finished: boolean, lastPage: boolean) {
      const active = document.activeElement
      restore.current = active && active === retryButton.current ? 'history' : keepStepFocus && stepTarget(active) ? 'step' : null
      if (finished && active?.id === 'preview-cancellation' && inView(active)) restore.current = 'cancellation'
      if (lastPage && active && active === earlier.current) latest.current?.focus()
    }

    function denied() {
      if (keepStepFocus && stepTarget(document.activeElement)) focusHistory()
    }

    return { release, failed, ready, denied }
  }, [focusHistory])

  return { earlier, latest, retryButton, heading, focusHistory, trackFocus }
}

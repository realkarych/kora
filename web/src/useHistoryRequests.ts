import { useCallback, useLayoutEffect, useRef, useState, type RefObject } from 'react'
import { flushSync } from 'react-dom'
import type { ListRunEventsResponse, RunEvent } from './api/generated/run-events'
import { csrfToken } from './api/currentSession'
import type { Inspection } from './runInspection'
import { readEventPage, type EventScope } from './useRunOverview'

export type HistoryAction = 'read' | 'initial' | 'focus' | 'traverse' | 'cost' | 'poll' | 'result' | Inspection

export function useHistoryRequests({ namespace, run, marker, expire, onAccessLost }: EventScope) {
  const owned = useRef<AbortController | null>(null)
  const poll = useRef<AbortController | null>(null)
  const [polling, setPolling] = useState(false)

  const abort = useCallback(() => {
    owned.current?.abort()
    owned.current = null
  }, [])

  const stopPoll = useCallback(() => {
    if (!poll.current) return
    poll.current.abort()
    if (owned.current === poll.current) owned.current = null
    poll.current = null
    setPolling(false)
  }, [])

  const begin = useCallback((action: HistoryAction) => {
    if (action !== 'poll') stopPoll()
    if (action === 'result') abort()
    if (owned.current !== null) return
    if (csrfToken() !== marker) { expire(); return }
    const request = new AbortController()
    const { signal } = request
    owned.current = request
    if (action === 'poll') {
      poll.current = request
      setPolling(true)
    }
    const current = () => !signal.aborted && owned.current === request
    const finishPoll = () => {
      if (poll.current !== request) return
      poll.current = null
      setPolling(false)
    }

    let timer: number | undefined
    const clear = () => { window.clearTimeout(timer) }
    signal.addEventListener('abort', clear, { once: true })
    function read(cursor: string | null, denied: (requestId: string | null) => void, delayed?: () => void) {
      if (delayed) timer = window.setTimeout(() => { if (current()) delayed() }, 1000)
      const onDenied = (requestId: string | null) => {
        if (!current()) return
        if (csrfToken() !== marker) { expire(); return }
        flushSync(() => { finishPoll(); denied(requestId) })
      }
      return readEventPage({ namespace, run, marker, expire, onDenied, onAccessLost },
        signal, cursor, action === 'initial')
    }

    function finish() {
      clear()
      if (!current()) return false
      owned.current = null
      finishPoll()
      return true
    }

    return { signal, read, finish }
  }, [abort, stopPoll, namespace, run, marker, expire, onAccessLost])

  return { polling, begin, abort, stopPoll }
}

export function useHistoryRefresh(
  livePage: ListRunEventsResponse | undefined,
  requested: RefObject<string | null>,
  load: (cursor: string | null, action: 'initial' | 'focus' | 'poll') => Promise<RunEvent[] | undefined>,
  { abort, stopPoll }: ReturnType<typeof useHistoryRequests>,
) {
  useLayoutEffect(() => {
    let current = true
    const focus = () => {
      abort()
      flushSync(() => { void load(requested.current, 'focus') })
    }
    queueMicrotask(() => { if (current) void load(null, 'initial') })
    window.addEventListener('focus', focus)
    return () => { current = false; abort(); window.removeEventListener('focus', focus) }
  }, [load, requested, abort])

  useLayoutEffect(() => {
    if (!livePage) return
    let timer: number | undefined
    const schedule = () => {
      window.clearTimeout(timer)
      if (document.visibilityState === 'visible') {
        timer = window.setTimeout(() => {
          if (document.visibilityState === 'visible') void load(null, 'poll')
        }, 2500)
      } else stopPoll()
    }
    schedule()
    document.addEventListener('visibilitychange', schedule)
    return () => {
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', schedule)
      stopPoll()
    }
  }, [livePage, load, stopPoll])
}

import { useEffectEvent, useLayoutEffect, useState } from 'react'
import { flushSync } from 'react-dom'
import type { Inspection, RunScope } from './api/artifacts'
import { csrfToken, readAuthMode } from './api/currentSession'
import { readRunPatches, type PatchSummary } from './api/runPatches'

export function useRunPatches({ namespace, run, marker, expire }: RunScope, inspectable: boolean,
  completion: string | undefined, revision: number, denyHistory: () => void) {
  const enabled = inspectable && readAuthMode() === 'oidc'
  const [result, show] = useState<Inspection<PatchSummary[]>>()
  const [retry, refresh] = useState(0)
  const denied = useEffectEvent(denyHistory)
  if (!enabled && result) show(undefined)

  useLayoutEffect(() => {
    if (!enabled) return
    const request = new AbortController()
    const onAccessLost = (status: 401 | 403) => {
      flushSync(() => {
        if (status === 401 || csrfToken() !== marker) expire()
        else denied()
      })
    }
    async function load() {
      const response = await readRunPatches({ namespace, run, marker, expire, onAccessLost })(request.signal)
      if (request.signal.aborted) return
      if (csrfToken() !== marker) { expire(); return }
      flushSync(() => { show(response) })
    }
    queueMicrotask(() => { if (!request.signal.aborted) void load() })
    return () => { request.abort() }
  }, [namespace, run, marker, expire, enabled, completion, revision, retry])

  return { result, refresh: () => { refresh(value => value + 1) } }
}

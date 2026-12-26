import { useLayoutEffect, useState } from 'react'
import { csrfToken } from './api/currentSession'
import type { Inspection, RunScope } from './api/artifacts'
import { readTopology, type GraphDefinition } from './api/graphTopology'
import type { PinnedGraph } from './api/runInputs'

export const topologyEnabled = document.querySelector('meta[name="kora-topology"]')?.getAttribute('content') === 'enabled'

export function useTopology({ namespace, run, marker, expire, onAccessLost }: RunScope, page: PinnedGraph | undefined, allowed: boolean) {
  const graph = page?.graph
  const version = page?.graph_version_id
  const number = page?.graph_version_number
  const enabled = topologyEnabled && allowed && !!graph && !!version && !!number
  const [result, show] = useState<Inspection<GraphDefinition>>()
  const [revision, refresh] = useState(0)
  const key = enabled ? [namespace, run, graph, version, number, revision].join('/') : null
  const [current, update] = useState(key)
  if (current !== key) {
    update(key)
    show(undefined)
  }
  useLayoutEffect(() => {
    if (!enabled) return
    const request = new AbortController()
    const task = readTopology({ namespace, run, marker, expire, onAccessLost },
      { graph, graph_version_id: version, graph_version_number: number })
    async function load() {
      const response = await task(request.signal)
      if (request.signal.aborted) return
      if (csrfToken() !== marker || (response.kind === 'failed' && response.status === 401)) {
        expire()
        return
      }
      show(response)
    }
    queueMicrotask(() => { if (!request.signal.aborted) void load() })
    return () => { request.abort() }
  }, [enabled, namespace, run, graph, version, number, marker, expire, onAccessLost, revision])
  return {
    loading: enabled && !result,
    definition: enabled && result?.kind === 'ready' ? result.value : undefined,
    failure: enabled && result?.kind === 'failed' ? result : undefined,
    retry: () => { refresh(value => value + 1) },
  }
}

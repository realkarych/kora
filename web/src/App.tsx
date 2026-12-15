import { useCallback, useLayoutEffect, useState } from 'react'
import { flushSync } from 'react-dom'
import { validRunEventsScope } from './api/runEvents'
import { RunNavigation } from './runNavigation'
import RunPage from './RunPage'

export default function App() {
  const [route, setRoute] = useState<{ path: string | null; generation: number }>(
    () => ({ path: window.location.pathname, generation: 0 }),
  )
  const [navigation] = useState(() => new RunNavigation())
  const change = useCallback((path: string | null) => {
    flushSync(() => {
      setRoute(previous => ({ path, generation: previous.generation + 1 }))
    })
  }, [])
  useLayoutEffect(() => {
    const restoration = history.scrollRestoration
    history.scrollRestoration = 'manual'
    const events = ['popstate', 'pagehide', 'pageshow'] as const
    const navigate = (event: Event) => {
      if (event.type === 'pageshow' && event instanceof PageTransitionEvent && !event.persisted) return
      const path = event.type === 'pagehide' ? null : window.location.pathname
      if (event.type !== 'popstate') navigation.clear()
      navigation.traverse()
      change(path)
    }
    for (const event of events) window.addEventListener(event, navigate)
    return () => {
      navigation.clear()
      history.scrollRestoration = restoration
      for (const event of events) window.removeEventListener(event, navigate)
    }
  }, [change, navigation])

  if (route.path === null) return null
  if (route.path.startsWith('/console/')) {
    if (route.path === '/console/session') return <RunPage key={route.generation} navigation={navigation} generation={route.generation} />
    const [prefix, namespace, run, extra] = route.path.slice('/console/'.length).split('/')
    if (prefix === 'runs' && namespace !== undefined && run !== undefined && extra === undefined
      && validRunEventsScope(namespace, run)) {
      return <RunPage navigation={navigation} generation={route.generation} scope={{ namespace, run }}
        visit={(destination, offset) => {
          if (!navigation.open(namespace, destination, offset)) return false
          change(window.location.pathname)
          return true
        }} />
    }
    return <main className="run-timeline"><h1>Run history</h1><p>This run link is invalid.</p></main>
  }

  return (
    <main>
      <h1>kora</h1>
      <p>A control plane for coding-agent sessions.</p>
    </main>
  )
}

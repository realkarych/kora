import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { validRunEventsScope } from './api/runEvents'
import KoraLogo from './KoraLogo'
import { RunNavigation } from './runNavigation'
import RunPage from './RunPage'

export default function App() {
  const [route, setRoute] = useState<{ path: string | null; generation: number }>(
    () => ({ path: window.location.pathname, generation: 0 }),
  )
  const [navigation] = useState(() => new RunNavigation())
  const active = useRef(0)
  const change = useCallback((path: string | null) => {
    const generation = ++active.current
    flushSync(() => {
      setRoute({ path, generation })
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
      history.scrollRestoration = restoration
      for (const event of events) window.removeEventListener(event, navigate)
    }
  }, [change, navigation])

  if (route.path === null) return null
  if (route.path.startsWith('/console/')) {
    const navigate = (move: () => boolean) => {
      if (active.current !== route.generation || !move()) return false
      change(window.location.pathname)
      return true
    }
    const page = { navigation, navigate, generation: route.generation }
    if (route.path === '/console/session') return <RunPage {...page} />
    const [prefix, namespace, run, extra] = route.path.slice('/console/'.length).split('/')
    if (prefix === 'runs' && namespace !== undefined && run !== undefined && extra === undefined
      && validRunEventsScope(namespace, run)) {
      return <RunPage {...page} scope={{ namespace, run }} />
    }
    return <main className="run-timeline">
      <h1>Run history</h1>
      <p>This run link is invalid.</p>
      <p className="sign-in-guide">Choose Runs beside your namespace or use Open run by ID if you know the run ID.</p>
      <a className="sign-in-link" href="/console/session">Go to your session</a>
    </main>
  }

  return (
    <main>
      <h1><KoraLogo /></h1>
      <p>A control plane for coding-agent sessions.</p>
    </main>
  )
}

import { useLayoutEffect } from 'react'
import RunTimeline from './RunTimeline'

type RunAddress = { namespace: string; run: string; navigation: number }

export default function RunPage({ namespace, run, navigation }: RunAddress) {
  useLayoutEffect(() => {
    document.title = `Run history · ${namespace} · kora`
    return () => { document.title = 'kora' }
  }, [namespace])

  return <main className="run-timeline">
    <header className="run-header">
      <div className="run-brand">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeWidth="2" aria-hidden="true">
          <path d="M5 6v12m0-6c8 0 6-7 12-7M5 12c8 0 6 7 12 7" />
          <circle cx="18" cy="5" r="2" /><circle cx="18" cy="19" r="2" />
        </svg>
        <strong>kora</strong>
        <span>Namespace</span><code>{namespace}</code>
      </div>
      <h1 tabIndex={-1}>Run history</h1>
      <code className="run-id">{run}</code>
    </header>
    <RunTimeline namespace={namespace} run={run} navigation={navigation} />
  </main>
}

type Phase = 'build' | 'production-smoke' | 'development-smoke' | 'run-result' | 'live-run'
  | 'topology' | 'steps' | 'authentication' | 'graph-launch' | 'launch-rejection'
  | 'launch-refresh' | 'launch-reload' | 'failure-probes' | 'ownership' | 'cancellation'
  | 'forced-cancellation' | 'report-collision' | 'artifact-limits' | 'network' | 'cleanup'

const sources = new Set([
  'artifacts', 'attempt-trace', 'auth-mode', 'bound-inbox', 'build', 'candidates', 'checked-review',
  'evaluations', 'event-ids', 'experiments', 'failure', 'graph-launch', 'inbox-focus', 'limits',
  'live-run', 'mapped-attempt', 'navigation-response', 'negative', 'network', 'ownership', 'ownership-checks', 'page', 'personal-inbox', 'proxy',
  'process-review', 'resources', 'review-page', 'review-responses', 'run', 'run-artifacts', 'run-benchmarks',
  'run-cost', 'run-events-api', 'run-history', 'run-inspection', 'run-list', 'run-map', 'run-overview',
  'run-patches', 'run-result', 'run-steps', 'run-topology', 'runner-checks', 'runner-mode', 'server',
  'session-run', 'smoke', 'step-inspection', 'team-bound-inbox', 'team-driver', 'team-experiments', 'team-inbox',
  'team-release', 'topology-fixture', 'trace-details',
])

export function failureSite(error: Error): { source: string; line: number } | undefined {
  const root = new URL('.', import.meta.url).href
  const frameSite = (frame: string) => {
    if (!frame.startsWith('    at ')) return undefined
    const start = frame.lastIndexOf(root)
    if (start < 0) return undefined
    const match = /^([a-z-]{1,32})\.ts:([1-9]\d{0,4}):\d{1,5}\)?$/u.exec(frame.slice(start + root.length))
    if (match?.[1] && sources.has(match[1])) return { source: match[1], line: Number(match[2]) }
    return undefined
  }
  const frames = error.stack?.slice(0, 16384).split('\n', 64) ?? []
  for (const [index, frame] of frames.entries()) {
    const site = frameSite(frame)
    if (!site) continue
    if (site.source === 'page' && frame.endsWith(')')
      && frame.slice(0, frame.lastIndexOf(root)) === '    at Diagnostics.check (') {
      return frameSite(frames[index + 1] ?? '') ?? site
    }
    return site
  }
  return undefined
}

export async function checkPhase<T>(
  phase: Phase, operation: () => Promise<T>,
  write: (line: string) => void = line => { process.stdout.write(line) },
): Promise<T> {
  const started = performance.now()
  const record = (status: 'started' | 'passed' | 'failed') => {
    const milliseconds = Math.round(performance.now() - started)
    write(`${JSON.stringify({ event: 'browser.phase', phase, status, milliseconds })}\n`)
  }
  record('started')
  let passed = false
  try {
    const result = await operation()
    passed = true
    return result
  } finally {
    record(passed ? 'passed' : 'failed')
  }
}

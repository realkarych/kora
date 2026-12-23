import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, readdirSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { checkPhase, failureSite } from './check-phase.ts'
import { childEnvironment } from './ownership.ts'
import { parseRunnerMode } from './runner-mode.ts'

async function checkPhaseRecords() {
  const lines: string[] = []
  const emit = (line: string) => lines.push(line)
  const failure = new Error('private failure details')
  const assertion = new Error('private assertion payload')
  assertion.stack = `AssertionError: private details\n    at sessionReadChecks (${new URL('./live-run.ts', import.meta.url).href}:118:7)`
  const external = new Error('not an approved test source')
  const nested = new Error('private nested failure')
  nested.stack = `    at ${new URL('./experiments.ts', import.meta.url).href}:21:7\n    at ${new URL('./graph-launch.ts', import.meta.url).href}:51:4`
  external.stack = `    at ${new URL('./private.ts', import.meta.url).href}:1:2\n    at https://example.invalid/live-run.ts:3:4`

  const value = await checkPhase('live-run', () => Promise.resolve('private result'), emit)
  await assert.rejects(checkPhase('topology', () => Promise.reject(failure), emit), error => error === failure)
  const site = failureSite(failure)

  assert.equal(value, 'private result')
  assert(site && site.source === 'runner-checks' && site.line > 0)
  assert.deepEqual(Object.keys(site), ['source', 'line'])
  assert.deepEqual(failureSite(assertion), { source: 'live-run', line: 118 })
  assert.deepEqual(failureSite(nested), { source: 'experiments', line: 21 })
  assert.equal(failureSite(external), undefined)
  assert.equal(lines.length, 4)
  for (const line of lines) {
    assert.match(line, /^\{"event":"browser\.phase","phase":"(?:live-run|topology)","status":"(?:started|passed|failed)","milliseconds":\d+\}\n$/u)
  }
  assert(lines[1]?.includes('"live-run","status":"passed"'))
  assert(lines[3]?.includes('"topology","status":"failed"'))
}

export async function runnerChecks(): Promise<void> {
  await checkPhaseRecords()
  const invalid = [['--calibrate'], ['--diagnostic'], ['--control=cycle-8'], ['--smoke', '--smoke'], ['--calibrate', '--smoke'], ['--argument-marker-secret']]
  const spawned = [['--argument-marker-secret'], ['--smoke', '--smoke'], ['--smoke', '--calibrate']]

  assert.equal(parseRunnerMode([]), 'checks')
  assert.equal(parseRunnerMode(['--smoke']), 'smoke')
  for (const arguments_ of invalid) assert.throws(() => parseRunnerMode(arguments_), { message: 'invalid-browser-mode' })

  const root = mkdtempSync(join(tmpdir(), 'kora-browser-checks-'))
  try {
    for (const arguments_ of spawned) {
      const result = spawnSync(process.execPath, [fileURLToPath(new URL('./run.ts', import.meta.url)), ...arguments_], {
        env: { ...childEnvironment(), TMPDIR: root, KORA_BROWSER_OUTPUT: join(root, 'output') }, encoding: 'utf8', timeout: 10000, maxBuffer: 65536,
      })

      assert.equal(result.error, undefined)
      assert.equal(result.status, 1)
      assert.equal(result.stdout, '')
      assert(result.stderr.includes('invalid-browser-mode'))
      assert(!`${result.stdout}${result.stderr}`.includes('argument-marker-secret'))
      assert.deepEqual(readdirSync(root), [])
    }
  } finally { rmSync(root, { recursive: true, force: true }) }
}

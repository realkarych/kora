import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, readdirSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { checkPhase, failureSite } from './check-phase.ts'
import { navigationResponse, type ReadResponse } from './navigation-response.ts'
import { childEnvironment } from './ownership.ts'
import { Diagnostics } from './page.ts'
import { parseRunnerMode } from './runner-mode.ts'

async function checkPhaseRecords() {
  const lines: string[] = []
  const emit = (line: string) => lines.push(line)
  const failure = new Error('private failure details')
  const assertion = new Error('private assertion payload')
  assertion.stack = `AssertionError: private details\n    at sessionReadChecks (${new URL('./live-run.ts', import.meta.url).href}:118:7)`
  const external = new Error('not an approved test source')
  const patch = new Error('private patch details')
  patch.stack = `    at ${new URL('./run-patches.ts', import.meta.url).href}:255:7\n    at ${new URL('./run-inspection.ts', import.meta.url).href}:12:3`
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
  assert.deepEqual(failureSite(patch), { source: 'run-patches', line: 255 })
  assert.deepEqual(failureSite(nested), { source: 'experiments', line: 21 })
  assert.equal(failureSite(external), undefined)
  assert.equal(lines.length, 4)
  for (const line of lines) {
    assert.match(line, /^\{"event":"browser\.phase","phase":"(?:live-run|topology)","status":"(?:started|passed|failed)","milliseconds":\d+\}\n$/u)
  }
  assert(lines[1]?.includes('"live-run","status":"passed"'))
  assert(lines[3]?.includes('"topology","status":"failed"'))
}

function checkDiagnosticsSite() {
  const diagnostics = new Diagnostics()
  diagnostics.add('private kind', 'private detail')
  const root = new URL('.', import.meta.url).href
  const wrapper = `    at Diagnostics.check (${root}page.ts:31:5)`
  const caller = `    at scenario (${root}live-run.ts:72:9)`
  const known = new Error()
  known.stack = `${wrapper}\n${caller}`
  const unknown = new Error()
  unknown.stack = `${wrapper}\n    at ${root}private.ts:2:3\n${caller}`
  const keyboard = new Error()
  keyboard.stack = `    at checkKeyboardFocus (${root}page.ts:55:3)\n${caller}`
  let site: ReturnType<typeof failureSite>

  try {
    diagnostics.check()
  } catch (error) {
    assert(error instanceof assert.AssertionError)
    site = failureSite(error)
  }

  assert.match(JSON.stringify(site), /^\{"source":"runner-checks","line":[1-9]\d{0,4}\}$/u)
  assert.deepEqual(failureSite(known), { source: 'live-run', line: 72 })
  assert.deepEqual(failureSite(unknown), { source: 'page', line: 31 })
  assert.deepEqual(failureSite(keyboard), { source: 'page', line: 55 })
}

function checkNavigationResponse() {
  const prefix = 'https://127.0.0.1/console/api/v1/namespaces/default/runs/other/events?'
  const url = prefix + 'limit=20'
  const events = { requestId: 'events', response: { url, status: 200, headers: { 'Content-Length': '420' } } }
  const access = { requestId: 'access', response: { ...events.response, url: 'https://127.0.0.1/api/v1/auth/current-session' } }
  const completed: ReadResponse[] = []
  const observer = navigationResponse(prefix, response => completed.push(response), () => assert.fail())
  let refusals = 0
  const duplicate = navigationResponse(prefix, () => assert.fail(), () => { refusals++ })

  observer.received(events)
  observer.received(access)
  observer.finished(access)
  const beforeEvents = completed.length
  observer.finished(events)
  duplicate.received(events)
  duplicate.received({ ...events, requestId: 'repeated' })

  assert.equal(beforeEvents, 0)
  assert.deepEqual(completed, [{ requestId: 'events', url, status: 200, length: 420 }])
  assert.equal(refusals, 1)
}

export async function runnerChecks(): Promise<void> {
  await checkPhaseRecords()
  checkDiagnosticsSite()
  checkNavigationResponse()
  const invalid = [['--calibrate'], ['--diagnostic'], ['--control=cycle-8'], ['--smoke', '--smoke'], ['--calibrate', '--smoke'], ['--argument-marker-secret']]
  const spawned = [['--argument-marker-secret'], ['--smoke', '--smoke'], ['--smoke', '--calibrate']]

  assert.equal(parseRunnerMode([]), 'checks')
  assert.equal(parseRunnerMode(['--smoke']), 'smoke')
  for (const arguments_ of invalid) assert.throws(() => parseRunnerMode(arguments_), { message: 'invalid-browser-mode' })

  const suites = ['./run-wait-reasons.test.ts', './timing-evidence.test.ts']
    .map(file => fileURLToPath(new URL(file, import.meta.url)))
  const evidence = spawnSync(process.execPath, ['--test', ...suites], {
    cwd: fileURLToPath(new URL('../..', import.meta.url)),
    env: childEnvironment(), encoding: 'utf8', timeout: 30000, maxBuffer: 262144,
  })
  assert.equal(evidence.error, undefined)
  assert.equal(evidence.status, 0, evidence.stderr || evidence.stdout)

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

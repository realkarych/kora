import assert from 'node:assert/strict'
import { join } from 'node:path'
import { holdDeniedTraceBody } from './attempt-trace.ts'
import { checkKeyboardFocus } from './page.ts'
import { journey, origin, root } from './run-list.ts'
import { events, saved } from './run-result.ts'

const { run_id, attempt_id, node_path } = saved
const path = origin + root + 'runs/' + run_id
const endpoint = path + '/attempts/' + attempt_id + '/trace'
const url = origin + '/console/runs/default/' + run_id + '#' + attempt_id
const header = { namespace: 'default', run_id, attempt_id, node_path, node_kind: 'agent', attempt_number: 1,
  subgraph_attempt: 0, status: 'failed', error_class: 'artifact_invalid' }
const info = { instruction_digest: null, schema_digest: 'b'.repeat(64), harness_wrapper_note: null, request_state: 'dispatched' }
const present = { availability: 'present', source_bytes: null, retained_bytes: null, digest: null }
const masked = { ...present, availability: 'masked' }
const diagnosis = { stage: 'schema', rule: 'type', instance_path: '/items/2/count', expected: 'integer',
  actual: 'string', line: null, column: null }
const timestamp = '2026-12-16T09:00:00+00:00'
const span = { span_id: attempt_id, parent_span_id: null, kind: 'attempt', name: node_path, status: 'error',
  started_at: timestamp, ended_at: '2026-12-16T09:00:01Z', duration_ms: 1000 }
const child = { ...span, parent_span_id: attempt_id, duration_ms: null }
const outline = { ...header, ...info, view: 'outline', harness: 'recorded', model: 'test-model',
  sections: { prompt: present, validation: present, raw_output: present, turns: masked },
  validation_diagnosis: diagnosis, turn_count: 3, tool_call_count: 1, next_recommended_view: 'validation',
  spans: [span, { ...child, kind: 'request_prepare', span_id: 'request', started_at: null },
    { ...child, kind: 'model_turn', span_id: 'model', started_at: '2026-12-16T09:00:00.250000Z',
      ended_at: '2026-12-16T09:00:00.75Z' },
    { ...child, kind: 'tool_call', span_id: 'call', ended_at: null, duration_ms: 100 },
    { ...child, kind: 'validation', span_id: 'check', started_at: span.ended_at, ended_at: timestamp }] }
const validation = { ...header, view: 'validation', schema_digest: info.schema_digest, candidate_index: 0, diagnosis }
const turn = { seq: 0, role: 'user', kind: 'message', call_id: null, tool_name: null, is_error: false,
  text: '<img>\u202e', truncated: false, masked: false, timestamp }
const call = { ...turn, seq: 1, role: 'assistant', kind: 'tool_call', tool_name: 'lookup', call_id: 'abc',
  text: 'begin', timestamp: null }
const result = { ...call, seq: 2, role: 'tool', kind: 'tool_result', is_error: true, masked: true, text: '[masked]' }
const turns = { ...header, view: 'turns', availability: 'masked', turns: [turn, call], truncated: true, next_cursor: 'turn2' }

function raw(content_chunk: string) {
  return { ...header, view: 'raw_output', availability: 'present', candidate_index: 0, content_chunk, offset_bytes: 0,
    total_bytes: Buffer.byteLength(content_chunk), truncated: false, masked: false, next_cursor: null }
}

function prompt(prompt_chunk: string) {
  return { ...header, ...info, view: 'prompt', render_profile: 'literal', prompt_chunk, offset_bytes: 0,
    total_bytes: Buffer.byteLength(prompt_chunk), truncated: false, resolved_inputs: null,
    resolved_inputs_truncated: false, next_cursor: null }
}

export async function checkTraceDetails(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const history = events(run_id, true)
    const items = history.items.slice(0, 2).map((item, index) => ({ ...item, kind: index ? 'attempt.failed' : 'run.failed' }))
    const spans = [
      { ...span, ended_at: timestamp, duration_ms: 0 },
      { ...child, span_id: 'micro', started_at: '2026-12-16T09:00:00.000123Z', ended_at: '2026-12-16T09:00:00.000579Z' },
      { ...child, span_id: 'seconds', ended_at: '2026-12-16T09:00:30.930788Z', duration_ms: 30930 },
      { ...child, span_id: 'minutes', started_at: '2026-12-16T09:00:30.930788Z', ended_at: '2026-12-16T09:03:00.930789Z' },
      { ...child, span_id: 'hours', started_at: '2026-12-16T09:03:00Z', ended_at: '2026-12-16T10:33:00Z' },
      { ...child, span_id: 'long', started_at: '2026-12-16T10:33:00Z', ended_at: '2426-12-16T10:33:00.000001Z' },
    ]
    const timing = page.getByRole('list', { name: 'Attempt timing' })
    await page.route(path + '/events?**', route => route.fulfill({ json: { ...history, items } }))
    await page.route(endpoint + '?view=outline', route => route.fulfill({ json: { ...outline, spans } }))
    await page.setViewportSize({ width: 320, height: 844 })

    await page.goto(url)
    await page.getByRole('button', { name: 'Show attempt trace' }).press('Enter')
    await timing.waitFor()
    await page.evaluate(async () => { await document.fonts.ready })

    assert.deepEqual(await timing.locator('li > p, summary').allTextContents(), [
      'Start +0 ms Duration 0 ms', 'Start +123 µs Duration 456 µs', 'Start +0 ms Duration 30.9 s',
      'Start +30.9 s Duration 2.5 min', 'Start +3.0 min Duration 1.5 h', 'Start +1.6 h Duration 3506328.0 h',
    ])

    for (const summary of await timing.locator('summary').all()) await summary.press('Enter')

    assert.deepEqual(await timing.locator('details[open] p').allTextContents(), [
      'Start +0.123 ms Duration 0.456 ms', 'Start +0 ms Duration 30930.788 ms',
      'Start +30930.788 ms Duration 150000.001 ms', 'Start +180000 ms Duration 5400000 ms',
      'Start +5580000 ms Duration 12622780800000.001 ms',
    ])
    assert(await timing.evaluate(list => list.scrollWidth <= list.clientWidth && list.getBoundingClientRect().right <= innerWidth))
    diagnostics.check()
  })

  for (const personal of [true, false]) {
    await journey('disabled', async (page, diagnostics) => {
      const history = events(run_id, true)
      const items = history.items.slice(0, 2).map((item, index) => ({ ...item, kind: index ? 'attempt.failed' : 'run.failed' }))
      const trace = page.locator('.attempt-trace')
      const absent = { ...present, availability: 'unavailable' }
      await page.route(path + '/events?**', route => route.fulfill({ json: { ...history, items } }))
      await page.goto(url)
      for (const [harness, error_class, request_state, hint] of [
        ['claude', 'harness_error', 'unknown', personal],
        ['claude', 'config_error', 'unknown', personal],
        ['claude', 'harness_error', 'dispatched', false],
        ['pi', 'harness_error', 'unknown', false],
      ] as const) {
        await page.route(endpoint + '?view=outline', route => route.fulfill({ json: {
          ...outline, harness, error_class, request_state, model: null, spans: [], validation_diagnosis: null,
          sections: { prompt: present, validation: absent, raw_output: absent, turns: absent },
          turn_count: null, tool_call_count: null, next_recommended_view: 'prompt',
        } }), { times: 1 })

        await trace.getByRole('button', { name: 'Show attempt trace' }).press('Enter')
        await trace.getByText(request_state, { exact: true }).waitFor()

        assert.equal(await trace.getByText('claude auth status', { exact: true }).count(), hint ? 1 : 0)
        await trace.getByRole('button', { name: 'Hide attempt trace' }).press('Enter')
      }
      assert.deepEqual(diagnostics.events, [])
    }, personal)
  }

  await journey('disabled', async (page, diagnostics) => {
    const history = events(run_id, true)
    const items = history.items.slice(0, 2).map((item, index) => ({ ...item, kind: index ? 'attempt.failed' : 'run.failed' }))
    const trace = page.locator('.attempt-trace')
    const panel = page.locator('#event-inspector')
    const press = (name: string) => trace.getByRole('button', { name, exact: true }).press('Enter')
    const candidate = trace.getByRole('region', { name: 'Candidate 0 raw output' })
    const diff = trace.getByRole('region', { name: 'Line differences' })
    const text = '🧪<script>\u202e' + 'long'.repeat(200)
    const first = { ...raw(text), availability: 'masked', total_bytes: Buffer.byteLength(text) + 3, next_cursor: 'part' }
    const second = { ...first, content_chunk: 'end', offset_bytes: Buffer.byteLength(text), next_cursor: 'next' }
    const last = { ...raw('[masked]'), availability: 'masked', candidate_index: 1, masked: true }
    const calls: string[] = []
    const pages = new Map<string, object>([
      ['outline', { ...outline, sections: { ...outline.sections, raw_output: masked } }],
      ['validation', { ...validation, candidate_index: 1 }],
      ['raw_output', first], ['raw_output&cursor=part', second], ['raw_output&cursor=next', last],
      ['turns&limit=20', turns], ['turns&cursor=turn2&limit=20', { ...turns, next_cursor: null,
        turns: [{ ...call, text: ' end' }, result] }],
    ])
    await page.route(path + '/events?**', route => route.fulfill({ json: { ...history, items } }))
    await page.route(endpoint + '?**', async (route, request) => {
      assert.equal(request.method(), 'GET')
      assert.equal(await request.headerValue('authorization'), null)
      const key = new URL(request.url()).search.slice('?view='.length)
      calls.push(key)
      const json = pages.get(key)
      assert(json)
      await route.fulfill({ json })
    })
    await page.setViewportSize({ width: 390, height: 844 })
    const appearance = async (name: string) => {
      for (const colorScheme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme })

        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
        assert(await panel.evaluate(node => [node, ...node.querySelectorAll('.attempt-trace, pre')]
          .every(item => item.scrollWidth <= item.clientWidth)))
        await page.screenshot({ path: join(output, 'trace-' + name + '-' + colorScheme + '.png') })
      }
    }

    await page.goto(url)
    await press('Show attempt trace')
    const timing = trace.getByRole('list', { name: 'Attempt timing' })
    await timing.waitFor()

    assert.deepEqual(calls, ['outline'])
    assert.equal(await timing.getByText('Unknown timing').count(), 3)
    assert.deepEqual(await timing.locator('.trace-track span').evaluateAll(bars =>
      bars.map(bar => [bar.style.marginInlineStart, bar.style.width])), [['0%', '100%'], ['25%', '50%']])
    assert.match(await trace.innerText(), /Turns 3/u)
    assert.match(await trace.innerText(), /Tool calls 1/u)
    await appearance('timing')

    await press('Show raw output')
    await candidate.waitFor()

    assert.deepEqual(calls.slice(1), ['validation', 'raw_output'])
    await checkKeyboardFocus(candidate)
    assert.equal(await candidate.textContent(), text.replace('\u202e', '\\u202e'))
    assert.equal(await trace.locator('.trace-candidate .trace-validation').count(), 0)
    await appearance('raw')

    await press('Load more')
    await trace.getByText('Offset ' + String(second.offset_bytes), { exact: false }).waitFor()
    await press('Load more')
    await trace.getByRole('region', { name: 'Candidate 1 raw output' }).waitFor()

    assert.equal(await candidate.textContent(), text.replace('\u202e', '\\u202e') + 'end')
    assert.match(await trace.locator('.trace-candidate').last().innerText(), /Masked/u)
    assert.equal(await trace.locator('.trace-candidate').last().getByText(diagnosis.instance_path).count(), 1)
    assert.equal(await trace.locator('script, img').count(), 0)

    await press('Show turns')
    await trace.getByRole('region', { name: 'Turn 1 text' }).waitFor()
    await press('Load more')
    const list = trace.getByRole('list', { name: 'Recorded turns' })
    await list.getByText('Error', { exact: true }).waitFor()

    assert.deepEqual(await list.locator('pre').allTextContents(), ['<img>\\u202e', 'begin end', '[masked]'])
    assert.equal(await list.locator('time').count(), 1)
    assert.match(await list.innerText(), /Call ID abc · Result in turn 2/u)
    assert.match(await list.innerText(), /Call ID abc · Call in turn 1/u)
    assert.equal(await list.getByText('Masked', { exact: true }).count(), 1)
    assert.equal(await trace.getByText('Truncated', { exact: true }).count(), 1)
    await appearance('turns')
    await press('Hide turns')
    pages.set('turns&limit=20', { ...turns, next_cursor: null, turns: [
      { ...call, seq: 0, text: '' }, { ...result, seq: 1 }, { ...turn, seq: 2 },
    ] })

    await press('Show turns')
    const firstTurn = list.getByRole('listitem').first()
    await firstTurn.getByText('No text recorded.').waitFor()

    await checkKeyboardFocus(firstTurn)
    assert.equal(await firstTurn.locator('pre').count(), 0)
    assert.match(await firstTurn.innerText(), /Result in turn 1/u)
    await press('Hide attempt trace')

    const unavailable = { ...outline.sections, raw_output: { ...present, availability: 'expired' },
      turns: { ...present, availability: 'missing' } }
    pages.set('outline', { ...outline, sections: unavailable, turn_count: null, tool_call_count: null })

    await press('Show attempt trace')
    await trace.getByText('expired', { exact: true }).waitFor()

    assert(await trace.getByText('missing', { exact: true }).isVisible())
    assert.equal(await trace.getByRole('button', { name: /Show raw output|Show turns/u }).count(), 0)
    await press('Hide attempt trace')

    const openPair = async (before = 'same\nold\n', after = 'same\n<img>\u202e\n') => {
      pages.set('prompt', prompt(before))
      pages.set('raw_output', raw(after))
      await press('Show attempt trace')
      await press('Show prompt & inputs')
      await trace.getByRole('region', { name: 'Rendered Kora prompt' }).waitFor()
      await press('Show raw output')
      await candidate.waitFor()
    }
    pages.set('outline', outline)
    pages.set('validation', validation)
    await openPair()

    await press('Compare with prompt')
    await diff.waitFor()

    assert.deepEqual(calls.slice(-2), ['prompt', 'raw_output'])
    assert.deepEqual(await diff.getByRole('group').allTextContents(), [' same\n', '-old\n', '+<img>\\u202e\n'])
    assert.equal(await trace.locator('img').count(), 0)
    await checkKeyboardFocus(diff)
    await appearance('diff')
    await press('Close comparison')
    assert.equal(await diff.count(), 0)
    pages.set('raw_output', raw('different'))

    await press('Compare with prompt')
    await trace.getByText(/trace response was invalid/u).waitFor()

    assert.equal(await diff.count(), 0)
    assert.equal(await candidate.count(), 0)
    await press('Hide attempt trace')

    for (const value of ['x\n'.repeat(2001), '🧪'.repeat(16384) + 'x', 'partial']) {
      const truncated = value === 'partial'
      const body = truncated ? { ...raw(value), truncated: true } : value.length > 30000
        ? { ...raw(value.slice(0, -1)), total_bytes: 65537, next_cursor: 'tail' } : raw(value)
      await page.route(endpoint + '?view=raw_output', route => route.fulfill({ json: body }), { times: 1 })
      pages.set('raw_output&cursor=tail', { ...raw('x'), total_bytes: 65537, offset_bytes: 65536 })

      await openPair()
      if (body.next_cursor) await press('Load more')
      await trace.getByText(truncated ? /requires complete/u : /limited to 64 KiB/u).waitFor()

      assert.equal(await trace.getByRole('button', { name: 'Compare with prompt' }).count(), 0)
      assert.equal(await candidate.textContent(), value)
      await press('Hide attempt trace')
    }

    await openPair('x\n'.repeat(1100), 'y\n'.repeat(1100))

    await press('Compare with prompt')
    await trace.getByText(/edit or time limit/u).waitFor()

    assert.equal(await diff.count(), 0)
    assert(await candidate.isVisible())
    await press('Hide attempt trace')
    await openPair('a\nb\n', 'b\na\n')
    await page.evaluate(() => {
      let now = Date.now()
      Date.now = () => now += 200
    })

    await press('Compare with prompt')
    await trace.getByText(/edit or time limit/u).waitFor()

    assert.equal(await diff.count(), 0)
    assert(await candidate.isVisible())
    await page.reload()
    await openPair()
    await press('Compare with prompt')
    await diff.waitFor()

    await panel.locator('.relation').press('Enter')

    assert.equal(await diff.count(), 0)
    assert.doesNotMatch(await panel.innerText(), /test-model|<img>/u)
    await panel.locator('.relation').press('Enter')
    await openPair()
    await press('Compare with prompt')
    await diff.waitFor()

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })

    assert.equal(await diff.count(), 0)
    assert.equal(await candidate.count(), 0)
    await openPair()
    await press('Compare with prompt')
    await diff.waitFor()

    await press('Hide attempt trace')

    assert.equal(await diff.count(), 0)
    assert.equal(await candidate.count(), 0)

    await page.clock.install({ time: 1000 })
    const pauseClock = async () => page.clock.pauseAt(await page.evaluate(() => Date.now() + 4000))
    for (const replacement of [prompt('same\nnew\n'), { ...prompt('same\nold\n'), truncated: true }]) {
      await openPair()
      pages.set('prompt', replacement)
      const start = calls.length
      await pauseClock()

      await press('Compare with prompt')
      await trace.getByText(/trace response was invalid/u).waitFor()

      assert.deepEqual(calls.slice(start), ['prompt'])
      assert.equal(await trace.locator('pre, .trace-step, .trace-validation').count(), 0)
      assert.equal(await candidate.count(), 0)
      assert.equal(await diff.count(), 0)
      await page.clock.resume()
      await press('Hide attempt trace')
    }

    for (const [view, status] of [['prompt', 404], ['raw_output', 404], ['turns&limit=20', 403], ['turns&limit=20', 401]] as const) {
      await openPair()
      if (status !== 404) {
        await press('Compare with prompt')
        await diff.waitFor()
        await pauseClock()
        await holdDeniedTraceBody(page, endpoint + '?view=' + view)
      }
      await page.route(endpoint + '?view=' + view, route => route.fulfill({ status, json: { error: {
        code: status === 404 ? 'API001' : 'API005', details: { reason: 'trace_expired' },
        location: null, request_id: 'req_test', message: 'private', retryable: false,
      } } }), { times: 1 })

      await press(status === 404 ? 'Compare with prompt' : 'Show turns')
      if (status === 404) await trace.getByText(/This trace has expired/u).waitFor()
      else if (status === 403) await panel.getByText(/Transcripts access required/u).waitFor()
      else await page.getByText(/Sign in to view/u).waitFor()

      assert.equal(await diff.count(), 0)
      assert.equal(await candidate.count(), 0)
      assert.doesNotMatch(await page.locator('body').innerText(), /private|test-model|<img>/u)
      if (status === 404) {
        await press('Hide attempt trace')
        continue
      }
      assert.equal(await trace.count(), 0)
      assert.equal(await page.locator('body').getAttribute('data-trace-aborted'), String(status))
      await page.clock.resume()
      if (status === 403) {
        assert(await panel.getByRole('button', { name: 'Show attempt cost' }).isVisible())
        await page.reload()
      }
    }
    assert.deepEqual(diagnostics.events.map(event => event.kind), Array.from({ length: 4 }, () => ['http', 'console']).flat())
  })
}

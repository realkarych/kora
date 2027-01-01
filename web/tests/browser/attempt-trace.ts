import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import type { Page } from 'playwright'
import { checkKeyboardFocus } from './page.ts'
import { journey, origin, root, withPatchListing } from './run-list.ts'
import { eventGraph, saved } from './run-result.ts'

export async function holdDeniedTraceBody(page: Page, endpoint: string) {
  await page.evaluate(url => {
    const fetch = window.fetch.bind(window)
    window.fetch = async (input, init) => {
      const request = new Request(input, init)
      const response = await fetch(input, init)
      if (request.url !== url || (response.status !== 401 && response.status !== 403)) return response
      const bytes = await response.bytes()
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(bytes)
          request.signal.addEventListener('abort', () => {
            document.body.dataset.traceAborted = String(response.status)
            controller.error(new TypeError('Aborted'))
          }, { once: true })
        },
      })
      return new Response(body, { status: response.status, headers: response.headers })
    }
  }, endpoint)
}

export async function checkAttemptTrace(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const run = saved.run_id
    const path = origin + root + 'runs/' + run
    const at = '2026-12-16T09:00:00.123456Z'
    const key = (id: number) => String(id).padStart(26, '0')
    const step = 'desk@2.writer'
    const prior = 'att_' + key(1)
    const row = (id: number, kind: string, node: number, node_path: string | null, attempt_id: string | null = null) => ({
      id: 'event_' + key(id), kind, run_id: run, at, node_path, attempt_id,
      actor: { kind: 'system', component: 'scheduler' }, node_instance_id: node ? 'node_' + key(node) : null,
    })
    const items = [
      row(9, 'run.failed', 0, null),
      { ...row(8, 'node.failed', 1, 'desk'), reason: 'attempt_failed' },
      row(7, 'subgraph.exhausted', 6, 'elsewhere'),
      { ...row(4, 'branch.selected', 2, 'desk@2.gate'), selected_targets: ['$fail_attempt'] },
      row(3, 'node.succeeded', 3, step, saved.attempt_id),
      { ...row(2, 'attempt.failed', 3, step, prior), reason: 'artifact_invalid' },
      { ...row(1, 'branch.selected', 4, 'desk@1.gate'), selected_targets: [] },
    ]
    const header = { namespace: 'default', run_id: run, attempt_id: prior, node_path: step, node_kind: 'agent',
      attempt_number: 1, subgraph_attempt: 2, status: 'failed', error_class: 'artifact_invalid' }
    const info = { request_state: 'prepared', instruction_digest: 'a'.repeat(64), schema_digest: 'b'.repeat(64),
      harness_wrapper_note: 'The harness adds wrapper instructions.' }
    const present = { availability: 'present', source_bytes: null, retained_bytes: null, digest: null }
    const absent = { ...present, availability: 'unavailable' }
    const diagnosis = { stage: 'schema', rule: 'type', instance_path: '/items/2/count', expected: 'integer',
      actual: 'number', line: null, column: null }
    const outline = { ...header, ...info, view: 'outline', harness: 'recorded', model: 'test-model',
      sections: { prompt: present, validation: present, raw_output: absent, turns: absent },
      validation_diagnosis: diagnosis, spans: [], turn_count: null, tool_call_count: null, next_recommended_view: 'prompt' }
    const text = '<img>🧪\u202e' + 'word'.repeat(200)
    const offset = new TextEncoder().encode(text).length
    const first = { ...header, ...info, view: 'prompt', render_profile: 'literal', prompt_chunk: text,
      truncated: true, next_cursor: 'more.2', offset_bytes: 0, total_bytes: offset + 3, resolved_inputs: { id: 'private-input' },
      resolved_inputs_truncated: false }
    const next = { ...first, prompt_chunk: 'end', next_cursor: null, offset_bytes: offset, truncated: false, resolved_inputs: null }
    const endpoint = path + '/attempts/' + prior + '/trace'
    const calls: string[] = []
    const press = (name: string) => page.getByRole('button', { name, exact: true }).press('Enter')
    const panel = page.locator('#event-inspector')
    const choose = (id: string) => panel.locator('.relation').filter({ hasText: id }).press('Enter')
    const trace = panel.locator('.attempt-trace')
    const sections = trace.locator('.trace-sections')
    const showsStatus = (label: string, status: string) => sections.locator('div').filter({ hasText: label })
      .getByText(status, { exact: true }).isVisible()
    const prompt = trace.getByRole('region', { name: 'Rendered Kora prompt' })
    const inputs = trace.getByRole('region', { name: 'Resolved inputs' })
    const open = async () => {
      await press('Show attempt trace')
      await press('Show prompt & inputs')
      await inputs.waitFor()
    }
    await page.route(path + '/events?**', route => route.fulfill({ json: { ...eventGraph, items, observed_at: at, next_cursor: null } }))
    await page.route(endpoint + '?**', async (route, request) => {
      assert.equal(request.method(), 'GET')
      assert.equal(await request.headerValue('authorization'), null)
      const query = new URL(request.url()).search
      calls.push(query)
      await route.fulfill({ json: query === '?view=outline' ? outline : query === '?view=prompt' ? first : next })
    })
    const rounds = panel.locator('.round-history')
    const inspectAttempt = async () => {
      await Promise.all([
        page.waitForEvent('requestfinished', request => request.url() === origin + '/api/v1/auth/current-session?limit=100'),
        withPatchListing(page, () => page.goto(origin + '/console/runs/default/' + run)),
      ])
      await press('Inspect step node_' + key(3))
      await choose(prior)
      await page.evaluate(async () => { await document.fonts.ready })
    }
    for (const graph of ['linear', 'branching']) {
      const retry = 'att_' + key(2)
      const history = [
        row(5, 'run.failed', 0, null),
        { ...row(4, 'node.failed', 3, 'writer'), reason: 'harness_error' },
        { ...row(3, 'attempt.failed', 3, 'writer', retry), reason: 'harness_error' },
        { ...row(2, 'attempt.failed', 3, 'writer', prior), reason: 'artifact_invalid' },
        ...(graph === 'branching' ? [{ ...row(1, 'branch.selected', 2, 'gate'), selected_targets: ['writer'] }] : []),
      ]
      const missing = { ...absent, availability: 'missing' }
      const initial = { ...outline, node_path: 'writer', subgraph_attempt: 0, next_recommended_view: 'validation',
        sections: { ...outline.sections, raw_output: missing, turns: missing } }
      const failedRetry = { ...initial, attempt_id: retry, attempt_number: 2, error_class: 'harness_error',
        validation_diagnosis: null, next_recommended_view: 'prompt', sections: { ...outline.sections, validation: absent } }
      const reads: string[] = []
      await page.route(path + '/events?**', route => route.fulfill({ json: {
        ...eventGraph, graph, items: history, observed_at: at, next_cursor: null,
      } }), { times: 1 })
      for (const attempt of [initial, failedRetry]) {
        await page.route(path + '/attempts/' + attempt.attempt_id + '/trace?**', async (route, request) => {
          reads.push(attempt.attempt_id + new URL(request.url()).search)
          await route.fulfill({ json: attempt })
        }, { times: 1 })
      }
      await page.setViewportSize({ width: graph === 'linear' ? 320 : 390, height: 844 })
      await page.emulateMedia({ colorScheme: graph === 'linear' ? 'light' : 'dark' })
      await inspectAttempt()

      await press('Show attempt trace')
      await trace.getByText(diagnosis.instance_path).waitFor()

      assert(await showsStatus('Validation', 'present'))
      assert(await showsStatus('Raw output', 'missing (reason unknown)'))
      assert(await showsStatus('Turns', 'missing'))

      await panel.locator('.relation').press('Enter')
      await choose(retry)
      await press('Show attempt trace')
      await sections.waitFor()

      assert.match(await trace.innerText(), /Step attempt 2 \(retry\) · failed/u)
      assert(await showsStatus('Validation', 'unavailable (reason unknown)'))
      assert(await showsStatus('Raw output', 'unavailable (reason unknown)'))
      assert.doesNotMatch(await trace.innerText(), /harness_error|artifact_invalid|items\/2/u)
      assert.equal(await trace.getByRole('button', { name: /Show raw output|Show validation diagnosis/u }).count(), 0)
      await checkKeyboardFocus(trace.getByRole('button', { name: 'Hide attempt trace' }))
      assert(await sections.evaluate(element => element.scrollWidth <= element.clientWidth))
      await sections.screenshot({ path: join(output, 'retry-sections-' + graph + '.png') })
      assert.deepEqual(reads, [prior + '?view=outline', retry + '?view=outline'])
    }
    for (const [kind, message] of [
      ['subgraph.exhausted', 'The subgraph exhausted its retry limit.'],
      ['subgraph.retry_denied', 'The retry policy did not allow another round.'],
      ['subgraph.sibling_failed', 'A sibling step failed, so the subgraph could not retry.'],
    ] as const) {
      const history = [...items.slice(0, 3), row(6, kind, 1, 'desk'), ...items.slice(3)]
      await page.route(path + '/events?**', route => route.fulfill({ json: {
        ...eventGraph, items: history, observed_at: at, next_cursor: null,
      } }), { times: 1 })

      await inspectAttempt()

      assert((await rounds.innerText()).includes(message))
      assert.doesNotMatch(await rounds.innerText(), /cannot tell/u)
      const cause = page.locator('.history-list li').filter({ has: page.locator('[id="event_' + key(6) + '"]') })
      assert((await cause.innerText()).includes(message))
      assert.equal(await cause.locator('strong').getAttribute('data-symbol'), 'error')
    }

    await inspectAttempt()

    assert.equal(calls.length, 0)
    assert.match(await panel.locator('.round-history').innerText(), /Round 2 .*Rejected by desk@2.gate/u)
    assert.doesNotMatch(await panel.locator('.round-history').innerText(), /Rejected by desk@1/u)
    assert.match(await panel.locator('.round-history').innerText(), /Subgraph stopped/u)
    assert.match(await rounds.innerText(), /cannot tell whether the retry limit was exhausted/u)
    assert.doesNotMatch(await rounds.innerText(), /exhausted its retry limit/u)

    await press('Show attempt trace')
    await trace.getByText(diagnosis.instance_path).waitFor()

    assert.deepEqual(calls, ['?view=outline'])
    assert(await showsStatus('Raw output', 'unavailable (reason unknown)'))
    assert(await showsStatus('Turns', 'unavailable'))
    assert.equal(await prompt.count(), 0)

    await press('Show prompt & inputs')
    await inputs.waitFor()

    assert.equal(await prompt.textContent(), text.replace('\u202e', '\\u202e'))
    assert.equal(await trace.locator('img').count(), 0)
    await checkKeyboardFocus(prompt)
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })

      assert(await panel.evaluate(element => [element, ...element.querySelectorAll('pre, .attempt-trace')]
        .every(node => node.scrollWidth <= node.clientWidth)))
      await page.screenshot({ path: join(output, 'attempt-trace-' + colorScheme + '.png') })
    }

    await press('Load more')
    await trace.getByRole('button', { name: 'Load more' }).waitFor({ state: 'detached' })

    assert.equal(calls.at(-1), '?view=prompt&cursor=more.2')
    assert(await prompt.evaluate(node => node.textContent.endsWith('end')))
    assert.match(await inputs.innerText(), /private-input/u)

    await panel.locator('.relation').press('Enter')
    await choose(saved.attempt_id)

    assert.equal(await prompt.count(), 0)
    assert.doesNotMatch(await panel.innerText(), /private-input|test-model|items\/2/u)

    await panel.locator('.relation').press('Enter')
    await choose(prior)
    const summary = endpoint + '?view=outline'
    await page.route(summary, route => route.fulfill({ json: { ...outline, validation_diagnosis: null } }), { times: 1 })
    await page.route(endpoint + '?view=validation', route => route.fulfill({ json: {
      ...header, view: 'validation', schema_digest: info.schema_digest, candidate_index: null, diagnosis: {
        stage: 'parse', rule: 'invalid_json', instance_path: null, expected: null, actual: null, line: 3, column: 7,
      },
    } }), { times: 1 })
    await page.route(endpoint + '?view=prompt', route => route.fulfill({ json: {
      ...first, resolved_inputs: null, resolved_inputs_truncated: true,
    } }), { times: 1 })

    await press('Show attempt trace')
    await press('Show validation diagnosis')
    await trace.getByText('invalid_json').waitFor()
    await press('Show prompt & inputs')
    await trace.getByText(/Resolved inputs were truncated/u).waitFor()

    assert.deepEqual(await trace.locator('.trace-validation dd').allTextContents(), ['parse', 'invalid_json', '3', '7'])
    assert.equal(await inputs.count(), 0)
    await press('Hide attempt trace')

    let nested: unknown = 'deep-value'
    for (let depth = 1; depth < 32; depth++) nested = [nested]
    const boundary = { initial: nested }
    const deeper = { initial: [nested] }
    for (const truncated of [false, true]) {
      const chunk = JSON.stringify(truncated ? deeper : boundary)
      await page.route(endpoint + '?view=prompt', route => route.fulfill({ json: {
        ...first, prompt_chunk: chunk, total_bytes: chunk.length, truncated: false, next_cursor: null,
        resolved_inputs: truncated ? null : boundary, resolved_inputs_truncated: truncated,
      } }), { times: 1 })

      await press('Show attempt trace')
      await press('Show prompt & inputs')
      await prompt.waitFor()

      assert.equal(await prompt.textContent(), chunk)
      if (truncated) {
        assert.equal(await inputs.count(), 0)
        assert(await trace.getByText(/Resolved inputs were truncated/u).isVisible())
      } else {
        assert.equal(await inputs.textContent(), JSON.stringify(boundary, null, 2))
      }
      await press('Hide attempt trace')
    }

    await page.route(endpoint + '?view=prompt', route => route.fulfill({ json: {
      ...first, resolved_inputs: deeper,
    } }), { times: 1 })

    await press('Show attempt trace')
    await press('Show prompt & inputs')
    await trace.getByText(/The trace response was invalid/u).waitFor()

    assert.equal(await inputs.count(), 0)
    assert.equal(await prompt.count(), 0)
    await press('Hide attempt trace')

    for (const change of [
      { validation_diagnosis: { ...diagnosis, rule: 'private' } },
      { validation_diagnosis: { ...diagnosis, instance_path: '/invalid~escape' } },
      { validation_diagnosis: { ...diagnosis, expected: 'private' } },
      { validation_diagnosis: { ...diagnosis, line: 1048578 } },
      { spans: [{ span_id: prior, parent_span_id: null, kind: 'attempt', name: step, status: 'error',
        started_at: '2026-02-30T12:00:00Z', ended_at: null, duration_ms: null }] },
    ]) {
      await page.route(summary, route => route.fulfill({ json: { ...outline, ...change } }), { times: 1 })

      await press('Show attempt trace')
      await trace.getByText(/The trace response was invalid/u).waitFor()

      assert.doesNotMatch(await trace.innerText(), /private|test-model|items\/2/u)
      await press('Hide attempt trace')
    }

    for (const [status, reason, message] of [
      [404, 'trace_expired', 'This trace has expired.'],
      [404, 'trace_unavailable', 'No trace data is available for this request.'],
      [404, undefined, 'Attempt trace not found.'],
      [503, undefined, 'The trace service is unavailable.'],
    ] as const) {
      await page.route(summary, route => route.fulfill({ status, json: { error: {
        code: status === 404 ? 'API001' : 'API011', details: { reason }, location: null, request_id: 'req_test',
        message: status === 404 ? 'private' : 'Required service is unavailable.', retryable: status === 503,
      } } }), { times: 1 })

      await press('Show attempt trace')
      await trace.getByText(message).waitFor()

      assert.doesNotMatch(await trace.innerText(), /private|test-model|items\/2/u)
      assert.equal(await trace.getByRole('button', { name: 'Retry trace' }).count(), status === 503 ? 1 : 0)
      await press('Hide attempt trace')
    }

    await open()
    const release = new AbortController()
    const more = endpoint + '?view=prompt&cursor=more.2'
    await page.route(more, async route => {
      await once(release.signal, 'abort')
      await route.fulfill({ json: next })
    }, { times: 1 })
    const pending = page.waitForRequest(more)
    await press('Load more')
    const held = await pending
    const stopped = page.waitForEvent('requestfailed', { predicate: request => request === held })

    await panel.locator('.relation').press('Enter')
    await choose(saved.attempt_id)
    release.abort()

    assert.equal((await stopped).failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await inputs.count(), 0)
    assert.equal(await prompt.count(), 0)

    await panel.locator('.relation').press('Enter')
    await choose(prior)
    await open()
    await page.clock.install({ time: 1000 })
    await page.clock.pauseAt(5000)
    await holdDeniedTraceBody(page, more)
    await page.route(more, route => route.fulfill({ status: 403, contentType: 'application/json', body: 'private' }), { times: 1 })

    await press('Load more')
    await panel.getByText(/Transcripts access required/u).waitFor()

    assert.equal(await page.locator('body').getAttribute('data-trace-aborted'), '403')
    assert.equal(await trace.count(), 0)
    assert(await panel.getByRole('button', { name: 'Show attempt cost' }).isVisible())
    assert(await panel.getByRole('list', { name: 'Related events' }).isVisible())
    assert.doesNotMatch(await panel.innerText(), /private|test-model|items\/2/u)

    await withPatchListing(page, async () => {
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      await page.clock.runFor(10)
    })
    await open()
    await page.route(more, route => route.fulfill({ status: 401, body: 'private' }), { times: 1 })

    await press('Load more')
    await page.getByText(/Sign in to view/u).waitFor()

    assert.equal(await page.locator('body').getAttribute('data-trace-aborted'), '401')
    assert.equal(await panel.count(), 0)
    assert.deepEqual(diagnostics.events.map(event => event.kind), [
      ...Array.from({ length: 4 }, () => ['http', 'console']).flat(), 'requestfailed', 'http', 'console', 'http', 'console',
    ])
  })
  await checkCommandAttemptTrace(output)
  await checkLiveAttemptTraceRefresh()
}

async function checkCommandAttemptTrace(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const run = saved.run_id
    const path = origin + root + 'runs/' + run
    const start = '2026-12-16T09:00:00.081456Z'
    const at = '2026-12-16T09:00:00.123456Z'
    const end = '2026-12-16T09:00:00.165456Z'
    const key = (id: number) => String(id).padStart(26, '0')
    const step = 'verify'
    const attempt = 'att_' + key(2)
    const prior = 'att_' + key(1)
    const node = 'node_' + key(2)
    const items = [
      { id: 'event_' + key(3), kind: 'attempt.succeeded', run_id: run, at: end, node_path: step, attempt_id: attempt,
        actor: { kind: 'system', component: 'scheduler' }, node_instance_id: node },
      { id: 'event_' + key(2), kind: 'attempt.failed', run_id: run, at, node_path: step, attempt_id: prior,
        reason: 'nonzero_exit', actor: { kind: 'system', component: 'scheduler' }, node_instance_id: node },
      { id: 'event_' + key(1), kind: 'node.queued', run_id: run, at: start, node_path: step, attempt_id: null,
        actor: { kind: 'system', component: 'scheduler' }, node_instance_id: node },
    ]
    const empty = { availability: 'unavailable', source_bytes: null, retained_bytes: null, digest: null }
    const span = (span_id: string, status: 'ok' | 'error', started_at: string, ended_at: string) => ({
      span_id, parent_span_id: null, kind: 'attempt', name: step, status,
      started_at, ended_at, duration_ms: 42,
    })
    const baseOutline = {
      namespace: 'default', run_id: run, attempt_id: attempt, node_path: step, node_kind: 'command',
      attempt_number: 2, subgraph_attempt: 1, status: 'succeeded', error_class: null, view: 'outline',
      request_state: 'unavailable', instruction_digest: null, schema_digest: null, harness_wrapper_note: null,
      harness: null, model: null,
      sections: { prompt: empty, validation: empty, raw_output: empty, turns: empty },
      validation_diagnosis: null, spans: [span(attempt, 'ok', at, end)], turn_count: null, tool_call_count: null, next_recommended_view: null,
    }
    const failedOutline = {
      ...baseOutline, attempt_id: prior, attempt_number: 1, status: 'failed', error_class: 'command_failed',
      spans: [span(prior, 'error', start, at)],
    }
    const calls: string[] = []
    let currentOutline: Record<string, unknown> = baseOutline
    const panel = page.locator('#event-inspector')
    const trace = panel.locator('.attempt-trace')
    const press = (name: string) => page.getByRole('button', { name, exact: true }).press('Enter')

    await page.route(path + '/events?**', route => route.fulfill({ json: { ...eventGraph, items, observed_at: end, next_cursor: null } }))
    for (const id of [attempt, prior]) {
      await page.route(path + '/attempts/' + id + '/trace?**', async (route, request) => {
        assert.equal(currentOutline.attempt_id, id)
        calls.push(new URL(request.url()).search)
        await route.fulfill({ json: currentOutline })
      })
    }
    await page.setViewportSize({ width: 375, height: 812 })
    await Promise.all([
      page.waitForEvent('requestfinished', request => request.url() === origin + '/api/v1/auth/current-session?limit=100'),
      page.goto(origin + '/console/runs/default/' + run),
    ])
    await press('Inspect step ' + node)
    const choose = (id: string) => panel.locator('.relation').filter({ hasText: id }).press('Enter')
    await choose(attempt)
    await page.evaluate(async () => { await document.fonts.ready })

    await press('Show attempt trace')
    await trace.getByRole('heading', { name: 'Command step' }).waitFor()

    assert.deepEqual(calls, ['?view=outline'])
    assert.match(await trace.innerText(), /verify[\s\S]*Step attempt 2 \(retry\) · succeeded/u)
    assert(await trace.getByRole('heading', { name: 'Timing' }).isVisible())
    assert(await trace.getByText('This trace shows status and timing. Look for saved command output in the artifacts for this attempt or run.').isVisible())
    assert.doesNotMatch(await trace.innerText(), /\bunavailable\b/iu)
    assert.equal(await trace.getByRole('heading', { name: 'Kora request' }).count(), 0)
    assert.equal(await trace.locator('details summary', { hasText: 'Request digests' }).count(), 0)
    assert.equal(await trace.locator('.trace-sections').count(), 0)
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })

      assert(await panel.evaluate(element => [element, ...element.querySelectorAll('.attempt-trace')]
        .every(target => target.scrollWidth <= target.clientWidth)))
      await page.screenshot({ path: join(output, 'command-trace-' + colorScheme + '.png') })
    }
    await press('Hide attempt trace')

    await panel.locator('.relation').press('Enter')
    await choose(prior)
    currentOutline = failedOutline
    await press('Show attempt trace')
    await trace.getByRole('heading', { name: 'Command step' }).waitFor()

    assert.match(await trace.innerText(), /verify[\s\S]*Step attempt 1 · failed/u)
    assert.equal(await trace.locator('.trace-list [data-state="error"]').textContent(), 'error')
    assert(await trace.getByText('This trace shows status and timing. Look for saved command output in the artifacts for this attempt or run.').isVisible())
    assert.doesNotMatch(await trace.innerText(), /\bunavailable\b|access|permission|denied/iu)
    await press('Hide attempt trace')

    currentOutline = { ...failedOutline, spans: [] }
    await press('Show attempt trace')
    await trace.getByRole('heading', { name: 'Command step' }).waitFor()

    assert.equal(await trace.getByRole('heading', { name: 'Timing' }).count(), 0)
    assert(await trace.getByText('No timing spans were recorded. Look for saved command output in the artifacts for this attempt or run.').isVisible())
    assert.doesNotMatch(await trace.innerText(), /\bunavailable\b/iu)
    await press('Hide attempt trace')

    await panel.locator('.relation').press('Enter')
    await choose(attempt)
    const present = { availability: 'present', source_bytes: null, retained_bytes: null, digest: null }
    const diagnosis = { stage: 'schema', rule: 'type', instance_path: '/ok', expected: 'boolean', actual: 'string', line: null, column: null }
    for (const [patch, marker] of [
      [{ sections: { ...baseOutline.sections, validation: { ...empty, availability: 'expired' } } }, 'expired'],
      [{ sections: { ...baseOutline.sections, raw_output: { ...empty, availability: 'expired' } } }, 'expired'],
      [{ sections: { ...baseOutline.sections, raw_output: { ...empty, availability: 'missing' } } }, 'missing'],
      [{ sections: { ...baseOutline.sections, raw_output: { availability: 'truncated', source_bytes: 120, retained_bytes: 64, digest: null } } }, 'Show raw output'],
      [{ sections: { ...baseOutline.sections, turns: { ...empty, availability: 'masked' } } }, 'Show turns'],
      [{ sections: { ...baseOutline.sections, validation: present }, validation_diagnosis: diagnosis }, 'Validation diagnosis'],
      [{ turn_count: 1 }, 'Turns 1'],
      [{ tool_call_count: 2 }, 'Tool calls 2'],
      [{ request_state: 'prepared' }, 'Kora prepared the request.'],
      [{ harness: 'codex' }, 'codex'],
      [{ model: 'test-model' }, 'test-model'],
      [{ instruction_digest: 'a'.repeat(64) }, 'Request digests'],
      [{ schema_digest: 'b'.repeat(64) }, 'Request digests'],
      [{ harness_wrapper_note: 'Wrapper note.' }, 'Wrapper note.'],
      [{ next_recommended_view: 'prompt' }, 'Kora request'],
      [{ sections: { ...baseOutline.sections, prompt: { ...empty, source_bytes: 12 } } }, 'Kora request'],
      [{ node_kind: 'unknown' }, 'Kora request'],
      [{ node_kind: 'agent' }, 'Kora request'],
    ] as const) {
      currentOutline = { ...baseOutline, ...patch }

      await press('Show attempt trace')
      await trace.getByRole('heading', { name: 'Kora request' }).waitFor()

      assert.equal(await trace.getByRole('heading', { name: 'Command step' }).count(), 0)
      assert(await trace.getByText(marker, { exact: marker === 'expired' }).first().isVisible())
      await press('Hide attempt trace')
    }

    assert.equal(calls.length, 21)
    assert(calls.every(query => query === '?view=outline'))
    assert.deepEqual(diagnostics.events, [])
  })
}

async function checkLiveAttemptTraceRefresh() {
  await journey('disabled', async (page, diagnostics) => {
    const run = saved.run_id
    const path = origin + root + 'runs/' + run
    const at = '2026-12-16T09:00:00.123456Z'
    const key = (id: number) => String(id).padStart(26, '0')
    const step = 'desk'
    const attempt = 'att_' + key(1)
    const node = 'node_' + key(1)
    const items = [
      { id: 'event_' + key(2), kind: 'attempt.claimed', run_id: run, at, node_path: step, attempt_id: attempt,
        actor: { kind: 'system', component: 'scheduler' }, node_instance_id: node },
      { id: 'event_' + key(1), kind: 'node.queued', run_id: run, at, node_path: step, attempt_id: null,
        actor: { kind: 'system', component: 'scheduler' }, node_instance_id: node },
    ]
    const present = { availability: 'present', source_bytes: null, retained_bytes: null, digest: null }
    const absent = { ...present, availability: 'unavailable' }
    const header = { namespace: 'default', run_id: run, attempt_id: attempt, node_path: step, node_kind: 'agent',
      attempt_number: 1, subgraph_attempt: 1, status: 'queued' as const, error_class: null }
    const info = { request_state: 'prepared' as const, instruction_digest: 'a'.repeat(64), schema_digest: 'b'.repeat(64),
      harness_wrapper_note: null }
    const queuedOutline = { ...header, ...info, view: 'outline', harness: 'recorded', model: 'test-model',
      sections: { prompt: absent, validation: absent, raw_output: absent, turns: absent },
      validation_diagnosis: null, spans: [], turn_count: null, tool_call_count: null, next_recommended_view: null }
    const runningOutline = { ...queuedOutline, status: 'running',
      sections: { ...queuedOutline.sections, prompt: present }, next_recommended_view: 'prompt' }
    const succeededOutline = { ...runningOutline, status: 'succeeded', request_state: 'dispatched',
      sections: { prompt: present, validation: absent, raw_output: present, turns: present },
      turn_count: 1, tool_call_count: 0, next_recommended_view: 'turns' }
    const failedWithoutTurns = { ...runningOutline, status: 'failed', error_class: 'harness_error',
      sections: { prompt: present, validation: absent, raw_output: absent, turns: absent }, next_recommended_view: 'prompt' }
    const turnsPage = { ...header, status: 'succeeded', view: 'turns', availability: 'present', truncated: false,
      next_cursor: null, turns: [{ seq: 0, role: 'assistant', kind: 'message', call_id: null, tool_name: null,
        is_error: false, text: 'Completed reply.', truncated: false, masked: false, timestamp: at }] }
    const promptPage = { ...header, ...info, status: 'running', view: 'prompt', render_profile: 'literal',
      prompt_chunk: 'Prompt snapshot.', truncated: false, next_cursor: null, offset_bytes: 0, total_bytes: 16,
      resolved_inputs: null, resolved_inputs_truncated: false }
    const endpoint = path + '/attempts/' + attempt + '/trace'
    const summary = endpoint + '?view=outline'
    const calls: string[] = []
    let currentOutline: Record<string, unknown> = queuedOutline
    const panel = page.locator('#event-inspector')
    const trace = panel.locator('.attempt-trace')
    const stepHeader = trace.locator('.trace-step')
    const refresh = trace.getByRole('button', { name: 'Refresh trace', exact: true })
    const digests = trace.locator('details summary', { hasText: 'Request digests' })
    const promptRegion = trace.getByRole('region', { name: 'Rendered Kora prompt' })
    const costButton = panel.getByRole('button', { name: 'Show attempt cost', exact: true })
    const press = (name: string) => page.getByRole('button', { name, exact: true }).press('Enter')
    const holdRefresh = async (fulfill: Parameters<Parameters<Page['route']>[1]>[0]['fulfill'] extends (opts: infer O) => unknown ? O : never) => {
      const gate = new AbortController()
      await page.route(summary, async route => {
        await once(gate.signal, 'abort')
        await route.fulfill(fulfill)
      }, { times: 1 })
      const pending = page.waitForRequest(summary)
      await refresh.focus()
      await refresh.press('Enter')
      await pending
      return gate
    }

    await page.route(path + '/events?**', route => route.fulfill({ json: { ...eventGraph, items, observed_at: at, next_cursor: null } }))
    await page.route(endpoint + '?**', async (route, request) => {
      const query = new URL(request.url()).search
      calls.push(query)
      await route.fulfill({ json: query === '?view=outline' ? currentOutline : query === '?view=prompt' ? promptPage : turnsPage })
    })
    await page.setViewportSize({ width: 320, height: 568 })
    await Promise.all([
      page.waitForEvent('requestfinished', request => request.url() === origin + '/api/v1/auth/current-session?limit=100'),
      page.goto(origin + '/console/runs/default/' + run),
    ])
    await press('Inspect step ' + node)
    await panel.locator('.relation').filter({ hasText: attempt }).press('Enter')
    await page.evaluate(async () => { await document.fonts.ready })

    await press('Show attempt trace')
    await refresh.waitFor()

    assert.deepEqual(calls, ['?view=outline'])
    assert.match(await stepHeader.innerText(), /Step attempt 1 · queued/u)
    assert(await trace.getByText('This view does not update automatically. Refresh to check for new details.').isVisible())
    assert.equal(await trace.getByRole('button', { name: 'Show turns' }).count(), 0)
    assert.equal(await trace.getByRole('button', { name: 'Show raw output' }).count(), 0)
    for (const width of [320, 375]) {
      await page.setViewportSize({ width, height: 760 })
      for (const colorScheme of ['light', 'dark'] as const) {
        await page.emulateMedia({ colorScheme })

        assert(await panel.evaluate(element => [element, ...element.querySelectorAll('.attempt-trace')]
          .every(target => target.scrollWidth <= target.clientWidth)))
      }
    }

    currentOutline = runningOutline
    await refresh.focus()
    await refresh.press('Enter')
    await stepHeader.filter({ hasText: 'running' }).waitFor()

    assert.deepEqual(calls, ['?view=outline', '?view=outline'])
    assert.match(await stepHeader.innerText(), /Step attempt 1 · running/u)
    assert(await trace.getByText('This view does not update automatically. Refresh to check for new details.').isVisible())
    assert.equal(await trace.getByRole('button', { name: 'Show turns' }).count(), 0)
    assert.equal(await trace.getByRole('button', { name: 'Show raw output' }).count(), 0)
    await checkKeyboardFocus(refresh)

    currentOutline = succeededOutline
    await refresh.press('Enter')
    await trace.getByRole('button', { name: 'Show turns' }).waitFor()

    assert.deepEqual(calls, ['?view=outline', '?view=outline', '?view=outline'])
    assert.match(await stepHeader.innerText(), /Step attempt 1 · succeeded/u)
    assert.equal(await refresh.count(), 0)
    assert.equal(await trace.locator('.trace-snapshot').count(), 0)
    assert(await trace.getByRole('button', { name: 'Show raw output' }).isVisible())
    await checkKeyboardFocus(stepHeader)

    await press('Show turns')
    await trace.getByText('Completed reply.').waitFor()

    assert.equal(calls.at(-1), '?view=turns&limit=20')
    await press('Hide attempt trace')

    currentOutline = runningOutline
    await press('Show attempt trace')
    await refresh.waitFor()
    currentOutline = failedWithoutTurns
    await refresh.focus()
    await refresh.press('Enter')
    await stepHeader.filter({ hasText: 'failed' }).waitFor()

    assert.equal(await refresh.count(), 0)
    assert.equal(await trace.getByRole('button', { name: 'Show turns' }).count(), 0)
    assert.equal(await trace.getByRole('button', { name: 'Show raw output' }).count(), 0)
    await checkKeyboardFocus(stepHeader)
    await press('Hide attempt trace')

    currentOutline = runningOutline
    await press('Show attempt trace')
    await refresh.waitFor()
    const release = new AbortController()
    await page.route(summary, async route => {
      await once(release.signal, 'abort')
      await route.fulfill({ json: succeededOutline })
    }, { times: 1 })
    const pending = page.waitForRequest(summary)
    await refresh.press('Enter')
    const held = await pending
    const stopped = page.waitForEvent('requestfailed', { predicate: request => request === held })

    await press('Hide attempt trace')
    release.abort()

    assert.equal((await stopped).failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await stepHeader.count(), 0)

    await press('Show attempt trace')
    await refresh.waitFor()
    const unavailable = { status: 503, json: { error: {
      code: 'API011', details: {}, location: null, request_id: 'req_test',
      message: 'Required service is unavailable.', retryable: true,
    } } }
    const failDigests = await holdRefresh(unavailable)
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(digests)

    failDigests.abort()
    await trace.getByText(/The trace service is unavailable/u).waitFor()

    assert.equal(await stepHeader.count(), 0)
    assert(await trace.getByRole('button', { name: 'Retry trace' }).isVisible())
    await checkKeyboardFocus(trace.getByRole('button', { name: 'Hide attempt trace' }))
    await press('Hide attempt trace')

    await press('Show attempt trace')
    await refresh.waitFor()
    const keepDigests = await holdRefresh({ json: succeededOutline })
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(digests)

    keepDigests.abort()
    await trace.getByRole('button', { name: 'Show turns' }).waitFor()

    await checkKeyboardFocus(digests)
    await press('Hide attempt trace')

    await press('Show attempt trace')
    await refresh.waitFor()
    await press('Show prompt & inputs')
    await promptRegion.waitFor()
    const dropPrompt = await holdRefresh({ json: succeededOutline })
    await page.keyboard.press('Tab')
    await page.keyboard.press('Tab')
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(promptRegion)

    dropPrompt.abort()
    await trace.getByRole('button', { name: 'Show turns' }).waitFor()

    assert.equal(await promptRegion.count(), 0)
    await checkKeyboardFocus(stepHeader)
    await press('Hide attempt trace')

    await press('Show attempt trace')
    await refresh.waitFor()
    const outsideFocus = await holdRefresh(unavailable)
    await costButton.focus()
    await page.keyboard.press('Shift+Tab')
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(costButton)

    outsideFocus.abort()
    await trace.getByText(/The trace service is unavailable/u).waitFor()

    await checkKeyboardFocus(costButton)
    await press('Hide attempt trace')

    await press('Show attempt trace')
    await refresh.waitFor()
    await holdDeniedTraceBody(page, summary)
    const deniedDigests = await holdRefresh({ status: 403, contentType: 'application/json', body: 'private' })
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(digests)

    deniedDigests.abort()
    await panel.getByText(/Transcripts access required/u).waitFor()

    assert.equal(await page.locator('body').getAttribute('data-trace-aborted'), '403')
    assert.equal(await trace.count(), 0)
    assert.doesNotMatch(await panel.innerText(), /private|test-model/u)
    await checkKeyboardFocus(panel.locator('#trace-denied'))
    assert.deepEqual(diagnostics.events.map(event => event.kind), [
      'requestfailed', 'http', 'console', 'http', 'console', 'http', 'console',
    ])
  })
}

import assert from 'node:assert/strict'
import { once } from 'node:events'
import type { Outline } from '../../src/api/attemptTrace.ts'
import type { GraphTopology, RunEvent } from '../../src/api/generated/run-events'
import { checkKeyboardFocus } from './page.ts'
import { journey, origin, root } from './run-list.ts'
import { eventGraph, saved } from './run-result.ts'

const run = saved.run_id
const path = origin + root + 'runs/' + run
const pin = { ...eventGraph, graph: 'workflow' }
const at = '2026-12-16T09:00:00.123456Z'
const key = (n: number) => String(n).padStart(26, '0')
const first = 'att_' + key(105)
const retry = 'att_' + key(106)
const mapped = 'mapped__item0'
const skipped = 'mapped__item1'
const reports = Array.from({ length: 25 }, (_, i) => 'report_' + String(i))
const agent = (id: string) => ({ id, kind: 'agent', body: null } as const)
const input = (source: string, target: string, name: string) => ({ source, target, input: name, kinds: ['input' as const] })
const topology: GraphTopology = {
  graph: pin.graph, graph_version_id: pin.graph_version_id, number: pin.graph_version_number,
  root: {
    nodes: [
      { id: 'picked', kind: 'subgraph', body: 'choose' }, { id: 'mapped__batch', kind: 'command', body: null },
      agent(mapped), agent(skipped), { id: 'mapped', kind: 'command', body: null }, ...reports.map(agent),
    ],
    edges: [
      input('picked', 'mapped__batch', 'items'), input('mapped__batch', mapped, 'row'), input('mapped__batch', skipped, 'row'),
      input('mapped__batch', 'mapped', 'batch'), input(mapped, 'mapped', 'item0'), input(skipped, 'mapped', 'item1'),
      ...reports.map((id, i) => input(reports[i - 1] ?? 'mapped', id, 'data')),
    ],
  },
  subgraphs: { choose: {
    nodes: [agent('ready'), { id: 'gate', kind: 'branch', body: null }, agent('accept')],
    edges: [
      input('ready', 'gate', 'chosen'), input('ready', 'accept', 'chosen'),
      { source: 'gate', target: 'accept', kinds: ['branch', 'control'] },
      { source: 'gate', target: '$fail_attempt', kinds: ['branch'] },
    ],
  } },
}

function history() {
  const events: RunEvent[] = []
  function record(kind: string, node_path: string | null = null, node?: number, attempt_id: string | null = null) {
    const event: RunEvent = {
      id: 'event_' + key(events.length + 1), kind, at, run_id: run, actor: { kind: 'system', component: 'scheduler' },
      node_path, node_instance_id: node === undefined ? null : 'node_' + key(node), attempt_id,
    }
    events.push(event)
    return event
  }
  record('run.started')
  record('branch.selected', 'picked@1.gate', 1).selected_targets = ['$fail_attempt']
  record('branch.selected', 'picked@2.gate', 2).selected_targets = ['accept']
  record('node.succeeded', 'picked@2.accept', 3, 'att_' + key(3))
  record('node.succeeded', 'picked', 4)
  record('node.succeeded', 'mapped__batch', 5, 'att_' + key(4))
  const neighbor = record('node.skipped', skipped, 7)
  record('node.queued', mapped, 6, first)
  record('attempt.claimed', mapped, 6, first)
  record('attempt.failed', mapped, 6, first).reason = 'artifact_invalid'
  record('node.queued', mapped, 6, retry)
  record('attempt.claimed', mapped, 6, retry)
  record('attempt.succeeded', mapped, 6, retry)
  const success = record('node.succeeded', mapped, 6, retry)
  record('node.succeeded', 'mapped', 8, 'att_' + key(7))
  for (const [i, report] of reports.entries()) {
    const attempt = 'att_' + key(i + 8)
    const outcome = i === reports.length - 1 ? 'failed' : 'succeeded'
    for (const kind of ['node.queued', 'attempt.claimed', 'attempt.' + outcome, 'node.' + outcome]) {
      record(kind, report, i + 9, attempt)
    }
  }
  record('run.failed')
  events.reverse()
  return { latest: events.slice(0, 100), earlier: events.slice(100), success, neighbor }
}

function traceIdentity(attempt: string) {
  const failed = attempt === first
  return {
    namespace: 'default', run_id: run, attempt_id: attempt, node_path: mapped, node_kind: 'agent',
    attempt_number: failed ? 1 : 2, subgraph_attempt: 1, status: failed ? 'failed' : 'succeeded',
    error_class: failed ? 'artifact_invalid' : null, request_state: 'dispatched',
    instruction_digest: 'a'.repeat(64), schema_digest: 'b'.repeat(64), harness_wrapper_note: null,
  } as const
}

function outline(attempt: string): Outline {
  const absent = { availability: 'unavailable', source_bytes: null, retained_bytes: null, digest: null } as const
  return {
    ...traceIdentity(attempt), view: 'outline', harness: 'codex', model: 'recorded',
    sections: { prompt: { ...absent, availability: 'present' }, validation: absent, raw_output: absent, turns: absent },
    validation_diagnosis: null, spans: [], turn_count: null, tool_call_count: null, next_recommended_view: 'prompt',
  }
}

export async function checkMappedAttempt() {
  await journey('disabled', async (page, diagnostics) => {
    const { latest, earlier, success, neighbor } = history()
    const reads: string[] = []
    const traces: string[] = []
    const version = origin + root + 'launchable-graphs/workflow/topology?graph_version=' + pin.graph_version_id
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const inspector = page.locator('#event-inspector')
    const choices = inspector.getByRole('button', { name: /Inspect attempt/u })
    const source = inspector.locator('li:has(.source-marker)')
    const trace = inspector.locator('.trace-step')
    const related = inspector.getByRole('list', { name: 'Related events' }).getByText(/^event_/u)
    const eventIds = (attempt: string) => earlier.filter(event => event.attempt_id === attempt).map(event => event.id)
    const prompt = inspector.getByRole('region', { name: 'Rendered Kora prompt' })
    const inputs = inspector.getByRole('region', { name: 'Resolved inputs' })
    const endpoint = (id: string) => path + '/attempts/' + id + '/trace?view='
    const firstOutline = endpoint(first) + 'outline'
    const retryOutline = endpoint(retry) + 'outline'
    const retryPrompt = endpoint(retry) + 'prompt'
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(path + '/events?**', async (route, request) => {
      const query = new URL(request.url()).search
      reads.push(query)
      const older = query === '?limit=100&cursor=batch'
      await route.fulfill({ json: {
        ...pin, observed_at: at, items: older ? earlier : latest, next_cursor: older ? null : 'batch',
      } })
    })
    const text = 'Inspect row one'
    await page.route(path + '/attempts/*/trace?**', async (route, request) => {
      const url = request.url()
      traces.push(url)
      assert.equal(request.method(), 'GET')
      assert.equal(await request.headerValue('authorization'), null)
      if (url === retryPrompt) {
        await route.fulfill({ json: {
          ...traceIdentity(retry), view: 'prompt', render_profile: 'literal', prompt_chunk: text,
          offset_bytes: 0, total_bytes: text.length, truncated: false, next_cursor: null,
          resolved_inputs: { row: { id: 'one' } }, resolved_inputs_truncated: false,
        } })
      } else if (url === firstOutline || url === retryOutline) {
        await route.fulfill({ json: outline(url === firstOutline ? first : retry) })
      } else await route.abort()
    })
    await page.setViewportSize({ width: 375, height: 844 })
    await page.goto(origin + '/console/runs/default/' + run)
    await page.locator('#map-' + mapped).press('Enter')

    await button('Earlier event page').press('Enter')
    await page.locator('#map-' + mapped).getByText('Succeeded').waitFor()

    await checkKeyboardFocus(page.locator('#step-title'))
    assert.equal(await page.locator('#step-title').innerText(), mapped)
    assert(await page.locator('#map-' + skipped).getByText('Skipped').isVisible())
    assert.equal(await page.locator('option[value="picked@2"]').textContent(), 'choose · picked@2')
    assert.deepEqual(reads, ['?limit=100', '?limit=100&cursor=batch'])

    await button('Inspect step and attempts').press('Enter')

    assert.equal(await inspector.locator('.inspected-id').textContent(), success.node_instance_id)
    assert.equal(await source.locator('.step-path').textContent(), mapped)
    assert(await source.getByText(success.id, { exact: true }).isVisible())
    assert.deepEqual(await choices.locator('code').allTextContents(), [retry, first])
    assert.deepEqual(traces, [])

    await choices.filter({ hasText: first }).press('Enter')
    await button('Show attempt trace').press('Enter')
    await trace.getByText('Step attempt 1 · failed').waitFor()

    assert.equal(await inspector.locator('.inspected-id').textContent(), first)
    assert.deepEqual(await related.allTextContents(), eventIds(first))
    assert.deepEqual(traces, [firstOutline])

    await inspector.getByRole('button', { name: /Node instance/u }).press('Enter')
    await choices.filter({ hasText: retry }).press('Enter')
    await button('Show attempt trace').press('Enter')
    await trace.getByText('Step attempt 2 (retry) · succeeded').waitFor()
    await button('Show prompt & inputs').press('Enter')
    await inputs.waitFor()

    assert.equal(await inspector.locator('.inspected-id').textContent(), retry)
    assert.deepEqual(await related.allTextContents(), eventIds(retry))
    assert.equal(await trace.locator('strong').textContent(), mapped)
    assert.equal(await prompt.textContent(), text)
    assert.deepEqual(JSON.parse(await inputs.innerText()), { row: { id: 'one' } })
    assert(await source.getByText(success.id, { exact: true }).isVisible())
    assert.doesNotMatch(await inspector.innerText(), /artifact_invalid/u)
    assert.deepEqual(traces, [firstOutline, retryOutline, retryPrompt])
    await checkKeyboardFocus(prompt)
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })

      assert(await inspector.evaluate(panel => [panel, ...panel.querySelectorAll('pre, .attempt-trace')]
        .every(node => node.scrollWidth <= node.clientWidth)))
    }

    const release = new AbortController()
    await page.route(path + '/events?**', async route => {
      if (!release.signal.aborted) await once(release.signal, 'abort')
      await route.fallback()
    }, { times: 1 })
    try {
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      await inspector.getByText(/Stale history/u).waitFor()

      assert.equal(await inspector.locator('.attempt-trace').count(), 0)
    } finally {
      release.abort()
    }
    await button('Show attempt trace').waitFor()

    assert.equal(await inspector.locator('.inspected-id').textContent(), retry)
    assert.deepEqual(reads, ['?limit=100', '?limit=100&cursor=batch', '?limit=100&cursor=batch'])

    await button('Show attempt trace').press('Enter')
    await trace.getByText('Step attempt 2 (retry) · succeeded').waitFor()

    assert.equal(await inputs.count(), 0)
    assert.deepEqual(traces, [firstOutline, retryOutline, retryPrompt, retryOutline])

    await page.keyboard.press('Escape')
    await page.locator('#map-' + skipped).press('Enter')
    await button('Inspect step and attempts').press('Enter')

    assert.equal(await inspector.locator('.inspected-id').textContent(), neighbor.node_instance_id)
    assert.equal(await source.locator('.step-path').textContent(), skipped)
    assert(await source.getByText(neighbor.id, { exact: true }).isVisible())
    assert.equal(await choices.count(), 0)
    assert.equal(await inspector.locator('.attempt-trace').count(), 0)
    assert.doesNotMatch(await inspector.innerText(), /att_|mapped__item0/u)
    assert.deepEqual(traces, [firstOutline, retryOutline, retryPrompt, retryOutline])
    await page.keyboard.press('Escape')
    await button('Run overview').press('Enter')
    await page.getByText('Complete snapshot').waitFor()
    await button('Reload latest').press('Enter')
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()

    assert(await page.locator('#map-' + skipped).getByText('Skipped').isVisible())
    assert.equal(await page.locator('.overview-attempts').count(), 0)
    await page.getByRole('combobox', { name: 'Graph body' }).selectOption('picked@2')
    assert(await page.locator('#map-accept').getByText('Succeeded').isVisible())
    await page.getByRole('combobox', { name: 'Graph body' }).selectOption('picked@1')
    assert(await page.locator('#map-accept').getByText('No event').isVisible())
    await page.getByRole('combobox', { name: 'Graph body' }).selectOption('')
    await page.locator('#map-' + mapped).press('Enter')
    await button('Inspect attempt ' + first).press('Enter')
    await button('Show attempt trace').press('Enter')
    await trace.getByText('Step attempt 1 · failed').waitFor()

    assert.equal(await inspector.locator('.inspected-id').textContent(), first)
    assert.equal(await source.locator('.step-path').textContent(), mapped)
    assert.deepEqual(await related.allTextContents(), eventIds(first))
    assert.deepEqual(traces, [firstOutline, retryOutline, retryPrompt, retryOutline, firstOutline])
    assert.deepEqual(reads.slice(3), ['?limit=100', '?limit=100&cursor=batch', '?limit=100', '?limit=100&cursor=batch'])
    diagnostics.check()
  }, true, true)
}

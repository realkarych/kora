import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import { checkEventDenial } from './event-ids.ts'
import { checkKeyboardFocus } from './page.ts'
import { journey, origin, root, withPatchListing } from './run-list.ts'
import { eventGraph, saved } from './run-result.ts'

const run = saved.run_id
const path = origin + root + 'runs/' + run
const url = origin + '/console/runs/default/' + run
const endpoint = path + '/events?**'
const version = origin + root + 'launchable-graphs/report/topology?graph_version=' + saved.graph_version_id
const at = '2026-12-16T09:00:00.123456Z'
const prior = 'att_' + '1'.repeat(26)
const step = 'mapped__item0'
const skipped = 'mapped__item1'
const topology = {
  graph: eventGraph.graph, graph_version_id: saved.graph_version_id, number: 1, subgraphs: {},
  root: { nodes: [step, skipped, 'report'].map(id => ({ id, kind: 'command', body: null })),
    edges: [step, skipped].map(source => ({ source, target: 'report', kinds: ['input'] })) },
}

function row(index: number, kind: string, node = 0, node_path: string | null = null, attempt_id: string | null = null) {
  const timestamp = new Date(Date.UTC(2026, 11, 16, 8, 0, index)).toISOString().replace('Z', '456Z')
  return { id: 'event_' + String(index).padStart(26, '0'), run_id: run, kind, at: timestamp, node_path, attempt_id,
    node_instance_id: node ? 'node_' + String(node).padStart(26, '0') : null, actor: { kind: 'system', component: 'scheduler' } }
}

const pin = { ...eventGraph, observed_at: at }
const latest = { ...pin, next_cursor: 'middle', items: [row(11, 'run.failed'), row(10, 'node.failed', 3, 'report')] }
const middle = { ...pin, next_cursor: 'first', items: [
  row(9, 'node.skipped', 2, skipped), row(8, 'node.succeeded', 1, step, saved.attempt_id),
  row(7, 'attempt.succeeded', 1, step, saved.attempt_id),
  row(6, 'attempt.claimed', 1, step, saved.attempt_id),
] }
const failure = row(4, 'attempt.failed', 1, step, prior)
const first = { ...pin, next_cursor: null, items: [
  row(5, 'node.queued', 1, step, saved.attempt_id), failure,
  row(3, 'attempt.claimed', 1, step, prior), row(2, 'node.queued', 1, step, prior), { ...row(1, 'node.waiting', 1, step), reason: 'concurrency_limit' },
] }
const empty = { availability: 'unavailable', source_bytes: null, retained_bytes: null, digest: null }

async function checkOverviewPaging() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const overview = button('Run overview')
    const account = page.getByRole('button', { name: /Account and access/u })
    const retry = button('Retry page')
    const release = new AbortController()
    const held = once(release.signal, 'abort')
    let fail = false
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(endpoint, async (route, request) => {
      const cursor = new URL(request.url()).searchParams.get('cursor')
      if (cursor === 'middle') await held
      if (cursor === 'first' && fail) {
        fail = false
        await route.fulfill({ status: 503, json: { error: {
          code: 'API011', message: 'Required service is unavailable.', location: null, details: {}, request_id: 'req_reread', retryable: true,
        } } })
        return
      }
      await route.fulfill({ json: cursor === 'first' ? first : cursor === 'middle' ? middle : latest })
    })
    await page.goto(url)
    await overview.waitFor()

    try {
      await button('Earlier events').press('Enter')
      await page.locator('.timing-panel[inert]').waitFor()
      await account.press('Enter')
      await page.getByRole('dialog', { name: 'Account and access' }).waitFor()

      assert.equal(await page.locator('.overview-controls, .timing-panel, .graph-stage').count(), 0)
    } finally {
      release.abort()
    }
    await page.locator('.timeline-observed').getByText('4 on this page').waitFor()
    await page.keyboard.press('Escape')
    await overview.waitFor()

    await checkKeyboardFocus(account)
    assert.equal(await overview.getAttribute('aria-pressed'), 'false')
    diagnostics.check()

    for (const source of ['attempt', 'timing']) {
      await button('Reload latest').press('Enter')
      await page.locator('.timeline-observed').getByText('2 on this page').waitFor()
      await page.locator('#map-' + step).press('Enter')
      await overview.press('Enter')
      await page.getByText('Complete snapshot').waitFor()
      if (source === 'timing') await page.locator('.timing-panel summary').press('Enter')
      const opener = source === 'attempt' ? button('Inspect attempt ' + prior)
        : page.getByRole('region', { name: 'Run timing' }).getByRole('button', { name: /Inspect attempt.*111111/u })

      fail = true
      await opener.press('Enter')
      await retry.waitFor()

      await checkKeyboardFocus(retry)
      assert.equal(await page.locator('#event-inspector, .overview-controls, .timing-panel').count(), 0)
      await retry.press('Enter')
      await page.locator('.timeline-observed').getByText('5 on this page').waitFor()
      await checkKeyboardFocus(page.getByRole('heading', { name: 'Events', exact: true }))
      assert.equal(await overview.getAttribute('aria-pressed'), 'false')
    }
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'http', 'console'])
  }, true, true)
}

export async function checkRunOverview(output: string) {
  await checkOverviewPaging()
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const inspect = (id: string) => button('Inspect attempt ' + id)
    const panel = page.locator('#event-inspector')
    const status = page.locator('.overview-controls [role="status"]')
    const canvas = page.locator('.map-plane')
    const transform = () => canvas.evaluate(node => getComputedStyle(node).transform)
    const unload = async () => {
      await page.locator('#map-' + step).waitFor()
      await page.evaluate(async () => { await document.fonts.ready })
      await page.goto('about:blank')
    }
    const reads: Array<string | null> = []
    const traces: string[] = []
    let changed = false
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(endpoint, async (route, request) => {
      const query = new URL(request.url()).searchParams
      const cursor = query.get('cursor')
      reads.push(cursor)
      assert.equal(query.get('limit'), '100')
      const oldest = changed ? { ...first, items: [{ ...failure, node_path: skipped }] } : first
      await route.fulfill({ json: cursor === 'first' ? oldest : cursor === 'middle' ? middle : latest })
    })
    for (const attempt of [prior, saved.attempt_id]) {
      await page.route(path + '/attempts/' + attempt + '/trace?view=outline', async route => {
        traces.push(attempt)
        const retry = attempt !== prior
        await route.fulfill({ json: {
          namespace: 'default', run_id: run, attempt_id: attempt, node_path: step, node_kind: 'command',
          attempt_number: retry ? 2 : 1, subgraph_attempt: 1, status: retry ? 'succeeded' : 'failed',
          error_class: retry ? null : 'command_failed', view: 'outline', spans: [],
          request_state: 'unavailable', instruction_digest: null, schema_digest: null, harness_wrapper_note: null,
          harness: null, model: null, sections: { prompt: empty, validation: empty, raw_output: empty, turns: empty },
          validation_diagnosis: null, turn_count: null, tool_call_count: null, next_recommended_view: null,
        } })
      })
    }
    await page.setViewportSize({ width: 1280, height: 900 })
    await withPatchListing(page, () => page.goto(url))
    await page.locator('#map-' + step).press('Enter')
    await button('Zoom in').press('Enter')
    await page.getByRole('region', { name: 'Graph canvas' }).press('ArrowRight')
    const before = await transform()

    await button('Run overview').press('Enter')
    await status.getByText('Complete snapshot').waitFor()

    assert.match(await status.innerText(), /11 events across 3 pages/u)
    assert.deepEqual(reads, [null, 'middle', 'first'])
    assert.equal(await transform(), before)
    assert.equal(await page.locator('.history-list li').count(), 2)
    assert.match(await page.locator('#map-' + step).innerText(), /Succeeded/u)
    assert.match(await page.locator('#map-' + skipped).innerText(), /Skipped/u)
    assert.equal(await page.locator('.step-overview button[aria-haspopup="dialog"]').count(), 2)
    assert.equal(await button('Inspect recorded event').count(), 0)
    await page.screenshot({ path: join(output, 'overview-light.png') })

    for (const [attempt, event, number] of [[prior, failure, 1], [saved.attempt_id, middle.items[1], 2]] as const) {
      await withPatchListing(page, () => inspect(attempt).press('Enter'))
      await panel.waitFor()

      assert.equal(await panel.locator('.inspected-id').innerText(), attempt)
      assert.equal(await page.locator('.history-list li.selected button.inspect-event').getAttribute('id'), event?.id)
      assert.equal(traces.length, number - 1)
      await button('Show attempt trace').press('Enter')
      await panel.getByText('Step attempt ' + String(number), { exact: false }).waitFor()
      assert.equal(traces.at(-1), attempt)
      await page.keyboard.press('Escape')
      await panel.waitFor({ state: 'detached' })
      await checkKeyboardFocus(inspect(attempt))
      assert.equal(await transform(), before)
      assert.equal(page.url(), url)
    }
    assert.deepEqual(reads, [null, 'middle', 'first', 'first', 'middle'])

    await page.locator('#map-' + skipped).press('Enter')
    assert.equal(await page.locator('.step-overview button[aria-haspopup="dialog"]').count(), 1)
    await withPatchListing(page, () => button('Inspect recorded event').press('Enter'))
    await panel.waitFor()

    assert.equal(await page.locator('.overview-attempts').count(), 0)
    assert.equal(await button('Show attempt trace').count(), 0)
    assert.equal(await panel.locator('.inspected-id').innerText(), middle.items[0]?.node_instance_id)
    await page.keyboard.press('Escape')
    await panel.waitFor({ state: 'detached' })
    await checkKeyboardFocus(button('Inspect recorded event'))

    await page.locator('#map-' + step).press('Enter')
    const chart = page.getByRole('region', { name: 'Run timing' })
    const firstLane = chart.getByRole('button', { name: /Inspect attempt.*111111/u })
    const wait = chart.getByRole('button', { name: /Inspect wait/u })
    await page.locator('.timing-panel summary').press('Enter')
    await wait.waitFor()
    await chart.scrollIntoViewIfNeeded()

    assert.match(await chart.innerText(), /2 attempts.*1 wait/su)
    assert.match(await chart.innerText(), /Longest measured queue 1.0 s/u)
    assert.equal(await chart.locator('.timing-track [data-phase="Execution"]').count(), 2)
    assert.equal(await chart.locator('.timing-warning').count(), 0)
    await page.evaluate(() => { window.scrollTo(0, 0) })
    await page.screenshot({ path: join(output, 'timing-light.png'), fullPage: true })

    await withPatchListing(page, () => firstLane.press('Enter'))
    await panel.waitFor()

    assert.equal(await panel.locator('.inspected-id').innerText(), prior)
    assert.equal(await page.locator('.history-list li.selected button.inspect-event').getAttribute('id'), first.items[3]?.id)
    await page.keyboard.press('Escape')
    await panel.waitFor({ state: 'detached' })
    await checkKeyboardFocus(firstLane)

    await withPatchListing(page, () => wait.press('Enter'))
    await panel.waitFor()

    assert.equal(await page.locator('.history-list li.selected button.inspect-event').getAttribute('id'), first.items[4]?.id)
    assert.equal(await button('Show attempt trace').count(), 0)
    await page.keyboard.press('Escape')
    await panel.waitFor({ state: 'detached' })
    await checkKeyboardFocus(wait)
    await page.setViewportSize({ width: 320, height: 740 })
    await page.emulateMedia({ colorScheme: 'dark' })
    await page.locator('.map-steps').waitFor()
    await page.evaluate(() => { window.scrollTo(0, 0) })
    await page.screenshot({ path: join(output, 'timing-dark-mobile.png'), fullPage: true })
    await page.locator('.map-steps #map-' + step).press('Enter')
    await inspect(prior).focus()

    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await page.screenshot({ path: join(output, 'overview-dark-mobile.png') })
    changed = true
    await withPatchListing(page, () => inspect(prior).press('Enter'))
    await page.locator('.history-notice').getByText(/no longer on this page/u).waitFor()

    assert.equal(await panel.count(), 0)
    assert.deepEqual(traces, [prior, saved.attempt_id])
    changed = false
    await unload()
    reads.length = 0
    await withPatchListing(page, () => page.goto(url + '#' + prior))
    await panel.waitFor()

    assert.equal(await panel.locator('.inspected-id').innerText(), prior)
    assert.deepEqual(reads, [null, 'middle', 'first'])
    assert.deepEqual(traces, [prior, saved.attempt_id])
    await unload()
    await withPatchListing(page, () => page.goto(url + '#att_' + '2'.repeat(26)))
    await page.locator('.history-notice').getByText(/linked attempt was not found/u).waitFor()

    assert.equal(await panel.count(), 0)
    assert.equal(await button('Show attempt trace').count(), 0)
    assert.deepEqual(traces, [prior, saved.attempt_id])
    diagnostics.check()
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const overview = page.getByRole('button', { name: 'Run overview', exact: true })
    const status = page.locator('.overview-controls [role="status"]')
    const reads: number[] = []
    let mode = 'limit'
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(endpoint, async (route, request) => {
      const index = Number(new URL(request.url()).searchParams.get('cursor'))
      reads.push(index)
      if (index && mode === 'deny') {
        await route.fulfill({ status: 403, body: 'unreadable' })
        return
      }
      const items = Array.from({ length: index === 10 ? 30 : 100 }, (_, i) => {
        const sequence = 2000 - 100 * index - i
        return sequence === 2000 ? row(sequence, 'run.failed')
          : row(sequence, 'node.queued', sequence, 'step_' + String(sequence), 'att_' + String(sequence).padStart(26, '0'))
      })
      if (index === 10) {
        await route.fulfill({ json: { ...first, items: [...items, ...first.items] } })
        return
      }
      await route.fulfill({ json: { ...pin, graph_version_number: mode === 'mismatch' && index ? 2 : 1,
        items, next_cursor: mode === 'repeat' && index ? '1' : String(index + 1) } })
    })
    await withPatchListing(page, () => page.goto(url))
    await page.locator('#map-report').waitFor()

    await overview.press('Enter')
    await status.getByText('Partial snapshot').waitFor()

    assert.match(await status.innerText(), /1000 events across 10 pages.*Older events excluded/u)
    assert.deepEqual(reads, Array.from({ length: 10 }, (_, i) => i))
    assert.equal(await page.locator('.history-list li').count(), 100)
    const chart = page.getByRole('region', { name: 'Run timing' })
    await page.locator('.timing-panel summary').press('Enter')
    await chart.getByText('Rows 1–25 of 999').waitFor()
    assert.equal(await chart.locator('.timing-lane').count(), 25)
    assert.match(await chart.innerText(), /Partial history/u)
    await chart.getByRole('button', { name: 'Next rows' }).press('Enter')
    await chart.getByText('Rows 26–50 of 999').waitFor()
    assert.equal(reads.length, 10)
    const earlier = page.getByRole('button', { name: 'Earlier range' })
    await earlier.press('Enter')
    await status.getByText('Earlier range · partial').waitFor()

    await checkKeyboardFocus(earlier)
    assert.equal(await earlier.getAttribute('aria-disabled'), 'true')
    assert.equal(await page.locator('.history-list li').count(), 100)
    assert.match(await status.innerText(), /35 events across 1 page.*Newer events excluded/u)
    assert.equal(reads.length, 11)
    assert.equal(await chart.locator('.timing-lane').count(), 25)
    assert.match(await chart.innerText(), /Partial history/u)
    await chart.getByText('Rows 1–25 of 33').waitFor()
    await chart.getByRole('button', { name: 'Next rows' }).press('Enter')
    await chart.getByText('Rows 26–33 of 33').waitFor()
    const lane = chart.locator('.timing-lane').first()
    const opener = await lane.getAttribute('id')
    await withPatchListing(page, () => lane.press('Enter'))
    await page.locator('#event-inspector').waitFor()
    await page.keyboard.press('Escape')
    await page.locator('#event-inspector').waitFor({ state: 'detached' })

    await checkKeyboardFocus(lane)
    assert.equal(await lane.getAttribute('id'), opener)
    assert.equal(reads.at(-1), 10)
    await withPatchListing(page, () => page.getByRole('button', { name: 'Reload latest' }).press('Enter'))
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
    assert(await chart.getByText('Rows 26–33 of 33').isVisible())
    await page.locator('#map-' + step).press('Enter')
    await page.getByRole('button', { name: 'Inspect attempt ' + prior }).waitFor()
    for (const failure of ['mismatch', 'repeat']) {
      mode = failure
      const count: number = reads.length
      await page.getByRole('button', { name: failure === 'mismatch' ? 'Latest overview' : 'Refresh overview' }).press('Enter')
      await page.locator('.overview-controls button[aria-disabled="false"]').filter({ hasText: 'Refresh overview' }).waitFor()
      await status.getByText(/Could not verify/u).waitFor()

      assert.equal(reads.length, count + 1)
      assert.match(await status.innerText(), /100 events across 1 page/u)
      assert(await chart.getByText('Rows 1–25 of 99').isVisible())
      assert.equal(await earlier.count(), 0)
      assert.equal(await page.locator('.overview-attempts').count(), 0)
    }
    diagnostics.check()
    mode = 'deny'
    await checkEventDenial(page, diagnostics, path + '/events?limit=100&cursor=1', async () => {
      await page.getByRole('button', { name: 'Refresh overview' }).press('Enter')
      await page.locator('.history-notice').getByText(/Access to this run was denied/u).waitFor()
    })

    assert.equal(await page.locator('.graph-stage, .history-list, .step-overview, .overview-controls').count(), 0)
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const chart = page.getByRole('region', { name: 'Run timing' })
    const waits = (last: number, length: number) => Array.from({ length }, (_, i) =>
      row(last - i, 'node.waiting', last - i, 'step_' + String(last - i)))
    let progress = false
    let interrupted = false
    await page.clock.install({ time: 1000 })
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(endpoint, async (route, request) => {
      const earlier = new URL(request.url()).searchParams.has('cursor')
      const items = earlier ? waits(31, 31) : progress ? waits(63, 32) : waits(62, 31)
      await route.fulfill({ json: { ...pin, items, next_cursor: earlier && !interrupted ? null : 'older' } })
    })
    await page.goto(url)
    await page.locator('#map-report').waitFor()
    await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000))
    await page.locator('.timing-panel summary').press('Enter')
    await button('Next rows').press('Enter')
    await chart.getByText('Rows 26–31 of 31').waitFor()

    progress = true
    await page.clock.runFor(2500)
    await chart.getByText('Rows 26–32 of 32').waitFor()

    await button('Earlier events').press('Enter')
    await chart.getByText('Rows 1–25 of 31').waitFor()
    await button('Next rows').press('Enter')
    await chart.getByText('Rows 26–31 of 31').waitFor()
    await button('Run overview').press('Enter')
    await chart.getByText('Rows 1–25 of 63').waitFor()
    await button('Next rows').press('Enter')
    await chart.getByText('Rows 26–50 of 63').waitFor()
    const refresh = button('Refresh overview')
    const group = chart.locator('.timing-pages [role="status"]')
    const firstLane = chart.locator('.timing-lane').first()
    const reread = page.waitForResponse(response => response.url().endsWith('cursor=older'))

    await refresh.press('Enter')
    await reread
    await page.locator('.overview-controls button[aria-disabled="false"]').filter({ hasText: 'Refresh overview' }).waitFor()

    assert.equal(await group.textContent(), 'Rows 26–50 of 63')
    assert.equal(await firstLane.getAttribute('id'), 'timing-' + row(26, 'node.waiting').id)

    interrupted = true
    await refresh.press('Enter')
    await page.getByText(/Could not verify the next page/u).waitFor()

    assert.equal(await group.textContent(), 'Rows 1–25 of 32')
    assert.equal(await firstLane.getAttribute('id'), 'timing-' + row(32, 'node.waiting').id)
    await checkKeyboardFocus(refresh)

    await button('Next rows').press('Enter')
    await chart.getByText('Rows 26–32 of 32').waitFor()
    interrupted = false
    await refresh.press('Enter')
    await page.getByText('Complete snapshot').waitFor()

    assert.equal(await group.textContent(), 'Rows 1–25 of 63')
    assert.equal(await firstLane.getAttribute('id'), 'timing-' + row(1, 'node.waiting').id)
    await button('Run overview').press('Enter')
    await chart.getByText('Rows 1–25 of 31').waitFor()

    assert.equal(await button('Previous rows').getAttribute('aria-disabled'), 'true')
    diagnostics.check()
  }, true, true)

  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const status = page.locator('.overview-controls [role="status"]')
    const held = new AbortController()
    let interrupted = false
    let changed = false
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(endpoint, async (route, request) => {
      const cursor = new URL(request.url()).searchParams.get('cursor')
      if (cursor && interrupted) {
        await once(held.signal, 'abort')
        await route.fulfill({ status: 401, body: 'expired' })
        return
      }
      const newest = changed ? { ...latest, items: [row(12, 'run.failed')] } : latest
      await route.fulfill({ json: cursor === 'first' ? first : cursor === 'middle' ? middle : newest })
    })
    await withPatchListing(page, () => page.goto(url))
    await button('Run overview').press('Enter')
    await status.getByText('Complete snapshot').waitFor()

    changed = true
    await withPatchListing(page, () => button('Reload latest').press('Enter'))
    await status.getByText(/Latest events changed/u).waitFor()

    assert.equal(await page.locator('.history-list li').count(), 1)
    assert.match(await page.locator('#map-' + step).innerText(), /Succeeded/u)
    interrupted = true
    const reading = page.waitForRequest(endpoint)
    const aborted = page.waitForEvent('requestfailed', request => request.url().endsWith('cursor=middle'))
    await button('Refresh overview').press('Enter')
    await reading

    try {
      await withPatchListing(page, () => page.evaluate(() => { window.dispatchEvent(new Event('focus')) }))
      await aborted
      await page.locator('#map-' + step).getByText('No event').waitFor()
    } finally {
      held.abort()
    }

    assert.equal(await button('Run overview').getAttribute('aria-pressed'), 'false')
    assert.equal(await page.locator('.overview-attempts, #event-inspector').count(), 0)
    assert.equal(await page.locator('.history-list li').count(), 1)
    assert.deepEqual(diagnostics.events, [{ kind: 'requestfailed', detail: 'net::ERR_ABORTED' }])
  }, false, true)
}

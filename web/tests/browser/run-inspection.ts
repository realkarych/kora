import assert from 'node:assert/strict'
import { join } from 'node:path'
import type { Route } from 'playwright'
import { checkAttemptTrace } from './attempt-trace.ts'
import { checkRunPatches } from './run-patches.ts'
import { checkTraceDetails } from './trace-details.ts'
import { costReport } from './run-cost.ts'
import { journey, origin, root, session } from './run-list.ts'
import { eventGraph, nestedOutput, saved } from './run-result.ts'

export async function runInspectionChecks(output: string) {
  await checkRunPatches(output)
  await checkAttemptTrace(output)
  await checkTraceDetails(output)
  await journey('enabled', async (page, diagnostics) => {
    const run = saved.run_id
    const path = origin + root + 'runs/' + run
    const pin = { ...eventGraph, graph: 'feedback', graph_version_number: 7 }
    const observed = '2026-12-16T09:00:00.123456Z'
    const cost = costReport(run, 'att_01JCE8H63M86YBS2P0NN4R3JDM', saved.attempt_id)
    const attempt = cost.nodes[0].attempts[1]
    assert(attempt)
    const node = attempt.node_instance_id
    const event = (id: number, kind: string, step: boolean) => ({
      id: 'event_' + String(id).padStart(26, '0'), kind, run_id: run, at: observed,
      actor: { kind: 'system', component: 'scheduler' }, node_instance_id: step ? node : null,
      attempt_id: step ? saved.attempt_id : null, node_path: step ? 'triage' : null,
    })
    const pending = [{ ...event(2, 'node.queued', true), at: '2026-12-16T08:58:55.123456Z' }, event(1, 'run.started', false)]
    const stopped = [
      { ...event(6, 'run.failed', false), reason: 'worker_shutdown' },
      { ...event(5, 'node.failed', true), reason: 'worker_shutdown' },
      { ...event(4, 'attempt.failed', true), reason: 'nonzero_exit' },
      { ...event(3, 'branch.selected', true), selected_targets: ['reroute', 'report'] },
      ...pending,
    ]
    const envelope = { observed_at: observed, next_cursor: null }
    const inputs = { ...pin, run_id: run, truncated: false, params: { id: 123, name: '<img>\u202etext' } }
    const query = new URLSearchParams()
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const dialog = page.getByRole('dialog')
    const alert = dialog.getByRole('alert')
    const summary = page.getByRole('region', { name: 'Run summary' })
    const list = page.getByRole('list', { name: 'Run events' })
    const ledger = page.getByRole('region', { name: 'Run cost' })
    let finished = false
    let reads = 0
    let schemaReads = 0
    let respond = (route: Route) => route.fulfill({
      contentType: 'application/json', body: JSON.stringify(inputs).replace('123', '9007199254740993'),
    })
    await page.route(path + '/events?**', route => route.fulfill({ json: {
      ...pin, ...envelope, items: finished ? stopped : pending,
    } }))
    await page.route(path + '/inputs', async (route, request) => {
      assert.equal(await request.headerValue('authorization'), null)
      assert.equal(request.method(), 'GET')
      reads++
      await respond(route)
    })
    await page.route(origin + root + 'launchable-graphs/feedback?**', async (route, request) => {
      schemaReads++
      assert.equal(request.method(), 'GET')
      assert.equal(new URL(request.url()).search, '?graph_version=' + pin.graph_version_id)
      await route.fulfill({ json: {
        graph: pin.graph, graph_version_id: pin.graph_version_id, number: 7, params_schema: { required: ['message'] },
      } })
    })
    await page.route(path + '/cost', route => route.fulfill({ json: { ...cost,
      nodes: [{ ...cost.nodes[0], attempts: [{ ...attempt, status: finished ? 'failed' : 'running', unsettled: !finished }] }],
    } }))
    await page.route(origin + root + 'runs?**', async (route, request) => {
      new URL(request.url()).searchParams.forEach((value, key) => { query.set(key, value) })
      await route.fulfill({ json: { ...envelope, items: [] } })
    })

    await page.goto(origin + '/console/runs/default/' + run)
    await button('Show run inputs').waitFor()

    assert.equal(reads, 0)
    assert.equal(schemaReads, 0)
    assert(await button('Inspect version v7').isVisible())
    await page.locator('.run-ids summary').press('Enter')
    assert(await page.getByText(pin.graph_version_id, { exact: true }).isVisible())
    assert(await page.locator('.run-version [data-state="started"]').isVisible())
    assert(await summary.getByText('triage').isVisible())
    assert(await list.getByText('triage').isVisible())

    await button('More').press('Enter')
    assert.equal(schemaReads, 0)
    await button('Inspect version').click()
    await dialog.getByRole('region', { name: 'Published input schema JSON' }).waitFor()

    assert.equal(schemaReads, 1)
    assert.match(await dialog.innerText(), /message/u)
    assert.equal(reads, 0)
    await dialog.getByRole('button', { name: 'Show run inputs' }).click()
    const preview = dialog.getByRole('region', { name: 'Run inputs JSON' })
    await preview.waitFor()

    assert.equal(await preview.innerText(), '{\n  "id": 9007199254740993,\n  "name": "<img>\\u202etext"\n}')
    await dialog.locator('.inspection-head summary').press('Enter')
    assert(await dialog.locator('.inspection-head').getByText(run, { exact: true }).isVisible())
    assert.equal(await dialog.locator('img').count(), 0)
    await page.keyboard.press('Escape')
    assert.equal(await preview.count(), 0)

    for (const invalid of [
      { graph_version_number: 6 }, { graph: 'other' }, { run_id: 'run_' + '0'.repeat(26) },
      { truncated: true }, { params: 1.5 }, { params: { data: 'x'.repeat(16384) } }, { params: nestedOutput('array', 33) },
    ]) {
      respond = route => route.fulfill({ json: { ...inputs, ...invalid } })

      await button('Show run inputs').press('Enter')
      await alert.waitFor()

      assert.match(await alert.innerText(), /CLT003/u)
      assert.equal(await preview.count(), 0)
      await page.keyboard.press('Escape')
    }
    respond = route => route.fulfill({ json: { ...inputs, truncated: true, params: null } })

    await button('Show run inputs').press('Enter')
    await dialog.getByText(/Run inputs truncated/u).waitFor()

    assert.equal(await preview.count(), 0)
    assert(await dialog.getByText(/Keep a local copy/u).isVisible())
    await page.keyboard.press('Escape')
    respond = route => route.fulfill({ status: 403, contentType: 'application/json', body: 'private' })

    await button('Show run inputs').press('Enter')
    await alert.waitFor()

    assert.match(await alert.innerText(), /transcript access/u)
    assert.doesNotMatch(await alert.innerText(), /private/u)

    await page.keyboard.press('Escape')
    await button('Show run inputs').waitFor({ state: 'detached' })

    assert.equal(await preview.count(), 0)

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await button('Show run inputs').waitFor()

    assert.equal(await dialog.count(), 0)

    await button('Show cost by attempt').click()
    await ledger.getByText('triage #2 · running').waitFor()
    await page.locator('.run-version [data-state="started"]').waitFor()

    assert(await ledger.getByText('Run subtotal · in progress (unsettled)').isVisible())
    assert.equal(await summary.getByText(/Elapsed|Branch target/u).count(), 0)
    finished = true

    await button('Refresh cost').click()
    await ledger.getByText('triage #2 · failed').waitFor()
    await page.locator('.run-version [data-state="failed"]').waitFor()

    assert.equal(await button('Check for result').count(), 0)
    assert(await summary.getByText(/No saved result/u).isVisible())
    assert.equal(await summary.getByText(/Run started|Queued/u).count(), 0)
    assert(await summary.locator('.run-steps').getByText('worker_shutdown').isVisible())
    assert(await ledger.getByText('Run total').isVisible())
    assert(await summary.getByText('Elapsed 1m 5s from queue').isVisible())
    assert.equal(await summary.locator('.event-targets').textContent(), 'Branch targets reroute, report')
    assert(await list.getByText('reroute, report').isVisible())
    assert(await list.getByText('nonzero_exit').isVisible())
    assert.equal(await list.getByText('triage', { exact: true }).count(), 4)
    for (const width of [1280, 320]) {
      await page.setViewportSize({ width, height: 900 })

      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      await page.screenshot({ path: join(output, 'history-detail-' + String(width) + '.png') })
    }

    assert.equal(await button('Preview cancellation').count(), 0)
    const refreshed = page.waitForResponse(path + '/events?**')
    await button('Reload latest').press('Enter')
    await refreshed
    await page.locator('.history-list ol[aria-busy="false"]').waitFor()

    assert(await ledger.getByText('triage #2 · failed').isVisible())
    await button('Inspect step ' + node).press('Enter')
    const related = dialog.getByRole('list', { name: 'Related events' })
    const attemptButton = dialog.getByRole('button', { name: /Inspect attempt/u })
    await related.getByText('nonzero_exit').waitFor()

    assert(await related.getByText('worker_shutdown').isVisible())
    assert.match(await attemptButton.innerText(), /Failed[\s\S]*Reason nonzero_exit/u)
    assert.doesNotMatch(await attemptButton.innerText(), /worker_shutdown/u)
    assert(await dialog.getByText('reroute, report').isVisible())
    assert.equal(await dialog.getByText('triage', { exact: true }).count(), 4)
    assert.equal(await dialog.locator('.source-marker').textContent(), 'Inspecting')

    await attemptButton.press('Enter')
    const outcome = dialog.locator('.attempt-outcome-summary')

    assert(await dialog.getByText('Elapsed 1m 5s from queue').isVisible())
    assert.match(await outcome.innerText(), /Failed[\s\S]*Reason nonzero_exit/u)
    assert.doesNotMatch(await outcome.innerText(), /worker_shutdown/u)
    assert(await related.getByText('worker_shutdown').isVisible())
    assert(await related.getByText('nonzero_exit').isVisible())

    respond = route => route.fulfill({ json: inputs })

    await button('Run inputs').press('Enter')
    await preview.waitFor()

    assert.match(await preview.innerText(), /123/u)
    assert.equal(await page.locator('#event-inspector').count(), 0)

    await page.keyboard.press('Escape')

    await page.route(origin + root + 'launchable-graphs/feedback', route => route.fulfill({
      headers: { 'X-Kora-Start': 'request' },
      json: { graph: pin.graph, graph_version_id: pin.graph_version_id, number: 8, params_schema: {} },
    }))

    await button('New run on default').click()
    await page.getByText('Pinned version · v8').waitFor()

    assert(await button('Start run').isVisible())

    await page.goBack()
    await button('More').press('Enter')
    await button('Runs for this graph').press('Enter')
    await page.getByText(/No runs match/u).waitFor()

    assert.equal(page.url(), session)
    assert.equal(await page.getByLabel('Graph', { exact: true }).inputValue(), 'feedback')
    assert.deepEqual(Object.fromEntries(query), { limit: '50', graph: 'feedback' })
    assert.deepEqual(diagnostics.events.map(item => item.kind), ['http', 'console'])
  })
}

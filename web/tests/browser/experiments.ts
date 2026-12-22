import assert from 'node:assert/strict'
import { appearance, csrf, journey, origin, root, session } from './run-list.ts'

export async function experimentChecks(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const graph = 'support_topic'
    const version = { graph, number: 1, graph_version_id: 'gv_' + '0'.repeat(26) }
    const url = origin + root + 'graphs/' + graph + '/experiments'
    const plan_id = 'ev_' + '1'.repeat(26)
    const digest = 'a'.repeat(64)
    const item = '2'.repeat(26)
    const deadline = '2026-12-22T10:00:00.000000Z'
    const source = { message: 'My shipping label says paid but the box is late.' }
    const ticket = 'e'.repeat(32)
    const series = { plan_id, environment: 'recorded_staging', intake_until: deadline, cutoff: deadline, expires_at: deadline,
      role: 'required', hypothesis: 'Improve classification.', baseline: { number: 1 }, trial: { number: 2 } }
    const arm = { assigned: 1, correct: 0, incorrect: 0, unknown: 1, labeled: 0, rate_bounds: [0, 1], late: 0, failed: 0, cancelled: 0,
      unverified: 0, mean_response_seconds: 3, usd_per_correct: null, cost: { completeness: 'partial', usd_estimate: null } }
    const report = { planned: 2, unassigned: 0, baseline: arm, trial: arm, difference_bounds: [-1, 1], difference: null, interval95: null,
      imbalance_p: 1, recommend_b: false, release_allowed: false, blockers: ['incomplete_labels'] }
    const writes: unknown[] = []
    let revision = 0
    let reads = 0
    let sealed = false
    let invalid = false
    await page.route(origin + root + 'launchable-graphs?**', route => route.fulfill({ json: { items: [version], next_cursor: null } }))
    await page.route(origin + root + 'launchable-graphs/' + graph, route => route.fulfill({
      headers: { 'X-Kora-Start': 'request', 'X-Kora-Experiments': 'recorded' }, json: { ...version, params_schema: {} },
    }))
    await page.route(url + '**', async (route, request) => {
      assert.equal(await request.headerValue('authorization'), null)
      if (request.method() === 'POST') {
        assert.equal(await request.headerValue('x-csrf-token'), csrf)
        const body: unknown = request.postDataJSON()
        writes.push(body)
        if (writes.length === 1) {
          await route.fulfill({ json: { action: 'deliver', plan_id, digest, item, arm: 'B' } })
        } else {
          revision++
          await route.fulfill({ json: { action: 'label', item, revision, at: deadline } })
        }
      } else if (request.url() === url + '?queue=labels') {
        await route.fulfill({ json: { instructions: 'Use only this first message.', items: [{ item, revision, deadline, source }],
          ...(invalid ? { recommendation: 'private' } : {}) } })
      } else {
        reads++
        await route.fulfill({ json: { plan_id, digest, series, history: null, state: sealed ? 'closed' : 'open', planned: 2,
          assigned: sealed ? 2 : writes.length, actions: sealed ? [] : ['deliver', 'pause', 'stop'], report: sealed ? report : null } })
      }
    })

    await page.goto(session)
    await page.getByRole('button', { name: 'default' }).press('Enter')
    await page.getByRole('button', { name: 'support_topic Version 1' }).press('Enter')
    const intake = page.getByRole('button', { name: 'Experiments', exact: true })
    const dialog = page.getByRole('dialog')
    await intake.press('Enter')
    await dialog.getByLabel(/Persistent ticket/u).fill(ticket)
    await dialog.getByLabel('Idempotency key').fill('delivery-1')
    await dialog.getByLabel('First message').fill(source.message)
    await appearance(page, output, 'experiment-intake')
    await dialog.getByRole('button', { name: 'Deliver ticket' }).press('Enter')
    await dialog.getByText('1 of 2 assigned').waitFor()
    assert.deepEqual(writes[0], { plan_id, digest, key: 'delivery-1', action: 'deliver', source, ticket })
    sealed = true
    await dialog.getByRole('button', { name: 'Refresh queue' }).press('Enter')
    await dialog.getByText(/Bounds for B minus A/u).waitFor()
    assert.equal(await dialog.getByText(/Agresti/u).count(), 0)
    await appearance(page, output, 'experiment-report')
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    assert(await intake.evaluate(element => document.activeElement === element))
    const before = reads
    await page.getByRole('button', { name: 'Blind labels' }).press('Enter')
    await dialog.getByText(source.message).waitFor()
    assert.doesNotMatch(await dialog.innerText(), /candidate|assigned|recommend|price|baseline/iu)
    await appearance(page, output, 'experiment-labels')
    await dialog.getByLabel('Topic').selectOption('delivery')
    await dialog.getByRole('button', { name: 'Save label' }).press('Enter')
    await dialog.getByRole('button', { name: 'Correct label' }).waitFor()
    assert.equal(await dialog.getByLabel('Topic').inputValue(), '')
    invalid = true
    await dialog.getByRole('button', { name: 'Refresh queue' }).press('Enter')
    await dialog.getByText(/Could not verify/u).waitFor()

    assert.equal(reads, before)
    assert.equal(await dialog.getByText(source.message).count(), 0)
    assert.equal(writes.length, 2)
    assert.deepEqual(writes[1], { item, action: 'label', revision: 0, label: { topic: 'delivery' }, key: (writes[1] as Record<string, unknown>).key })
    diagnostics.check()
  })
}

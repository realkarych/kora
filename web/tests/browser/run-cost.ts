import assert from 'node:assert/strict'
import { join } from 'node:path'
import type { Page } from 'playwright'

export function costReport(run: string, first: string, retry: string) {
  const at = '2026-12-16T09:00:00.123456Z'
  const counts = {
    input_tokens: 120, cached_input_tokens: 0, cache_creation_tokens: 0, output_tokens: 60, reasoning_tokens: 30,
    unknown_token_fields: ['cache_creation_tokens'],
  }
  const totals = { ...counts, input_tokens: 240, output_tokens: 120, reasoning_tokens: 60 }
  const priced = { usd_estimate: '0.25', known_usd_estimate: '0.25', pricing_status: 'estimated', completeness: 'complete' }
  const plan = { ...priced, usd_estimate: null, known_usd_estimate: null, pricing_status: 'not_billable' }
  const mixed = { ...priced, usd_estimate: null, pricing_status: 'partially_priced' }
  const common = {
    version: 1, as_of: at, observed_at: at, missing_report_attempts: 0,
    attribution_gap_attempts: 0, observation_gap_attempts: 0,
  }
  const model = { ...counts, model: 'example-model', bases: ['price_table'] }
  const cost = { ...common, ...mixed, models: [{ ...model, ...totals, ...mixed, billing_classes: ['api_key', 'subscription'] }] }
  const node = { node_instance_id: 'node_01JCE8H63M86YBS2P0NN4R3JDK', node_path: 'triage', cancel_cause: null, unsettled: false }
  const attempts = [
    { ...node, number: 1, status: 'failed', attempt_id: first,
      cost: { ...common, ...priced, models: [{ ...model, ...priced, billing_classes: ['api_key'] }] } },
    { ...node, number: 2, status: 'succeeded', attempt_id: retry,
      cost: { ...common, ...plan, models: [{ ...model, ...plan, billing_classes: ['subscription'] }] } },
  ]
  return { run_id: run, cost, token_totals: totals, nodes: [{ node_path: 'triage', cost, attempts }] } as const
}

export async function runCostChecks(page: Page, directory: string, url: string, run: string) {
  const tree = costReport(run, 'att_01JCE8H63M86YBS2P0NN4R3JDM', 'att_01JCE8H63M86YBS2P0NN4R3JDK')
  const section = page.getByRole('region', { name: 'Run cost' })
  let reads = 0
  await page.route(url, async (route, request) => {
    assert.equal(request.method(), 'GET')
    assert.equal(await request.headerValue('authorization'), null)
    assert((await request.headerValue('cookie'))?.includes('__Host-kora_session=synthetic'))
    reads++
    if (reads === 3) {
      await route.fulfill({ status: 403, json: { error: {
        code: 'API005', message: 'Forbidden', location: null, details: {}, request_id: 'req_denied', retryable: false,
      } } })
      return
    }
    await route.fulfill({ json: reads === 1 ? tree : { ...tree, run_id: 'run_' + '0'.repeat(26) } })
  })

  await section.getByRole('button', { name: 'Show cost by attempt' }).press('Enter')
  await section.getByText('triage #1 · failed').waitFor()

  assert.equal(reads, 1)
  assert.match(await section.innerText(), /triage #2 · succeeded/u)
  assert.match(await section.innerText(), /Subscription · no USD estimate/u)
  assert.match(await section.innerText(), /Total unknown · known subtotal USD 0\.25/u)
  assert.deepEqual(await section.locator('.cost-total dd').allTextContents(), ['240', '0', 'Unknown', '120', '60'])
  for (const width of [1280, 375, 320]) {
    await page.setViewportSize({ width, height: 900 })
    await page.emulateMedia({ colorScheme: width === 375 ? 'dark' : 'light' })
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await section.screenshot({ path: join(directory, `cost-${String(width)}.png`) })
  }

  await section.getByRole('button', { name: 'Refresh cost' }).click()
  await section.getByText(/CLT003/u).waitFor()

  assert.equal(await section.getByText(/example-model/u).count(), 0)
  assert.equal(reads, 2)
  await section.getByRole('button', { name: 'Refresh cost' }).click()
  await page.getByText('API005').waitFor()

  assert.equal(await section.count(), 0)
  assert.equal(await page.locator('.history-list, .run-summary').count(), 0)
  await page.unroute(url)
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await section.waitFor()
}

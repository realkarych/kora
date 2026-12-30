import assert from 'node:assert/strict'
import { appearance, journey, origin, root, session } from './run-list.ts'
import { saved } from './run-result.ts'

const digest = 'a'.repeat(64)
const proof = {
  report_id: '1'.repeat(26), receipt_id: '2'.repeat(26), report_digest: digest, receipt_digest: digest,
  report_contract: digest, receipt_contract: digest, execution_contract: digest, prompt_digest: digest,
}

export function quoteFacts(message: string, positions: number[]) {
  return { message, matched: positions.length === 2, positions, source: '$params.message', quote: 'classify.summary.quote', source_digest: digest, proof }
}

export async function checkedInbox(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const message = '📦 Hello courier, hello courier. <b>literal</b>'
    const result = { ...saved, node_path: 'classify', output: { topic: 'delivery', quote: 'courier' } }
    const item = {
      version: 3, question: 'Accept the topic?', step: 'review', graph: 'support_topic', agent: result.node_path, proof,
      deadline: new Date(Date.now() + 600000).toISOString().replace('Z', '000Z'), id: '3'.repeat(26),
      run_id: saved.run_id, graph_version_id: saved.graph_version_id, attempt_id: saved.attempt_id.slice(4),
      result_id: '4'.repeat(26), session_id: '5'.repeat(26), result_digest: digest, session_digest: digest,
      cost_digest: digest, source_digest: digest, schema_digest: digest, graph_digest: digest,
    }
    const cost = { version: 1, usd_estimate: null, pricing_status: 'not_billable', completeness: 'partial' }
    const account = { owner: 'reviewer', approve: false, platform: false, observed_at: '2026-12-16T09:00:00.123456Z',
      next_cursor: null, items: [{ name: 'default', transcripts: true }] }
    let positions = [8, 15]
    await page.route(origin + '/api/v1/auth/current-session**', route => route.fulfill({ headers: { 'X-Kora-Inbox': 'default' }, json: account }))
    await page.route(origin + root + 'inbox', route => route.fulfill({ json: { items: [item], next_cursor: null } }))
    await page.route(origin + root + 'inbox/' + item.id, route => route.fulfill({
      json: { item, cost, result, revision: digest, evidence: quoteFacts(message, positions) },
    }))

    await page.goto(session)
    await page.getByRole('button', { name: 'Inbox' }).press('Enter')
    await page.getByText(item.question).click()
    const source = page.getByRole('region', { name: 'Original message' })
    await source.waitFor()

    assert.equal(await source.textContent(), message)
    assert.equal(await source.locator('b').count(), 0)
    assert.equal(await source.locator('mark').textContent(), 'courier')
    assert.equal(await source.locator('mark').evaluate(element => element.previousSibling?.textContent), '📦 Hello ')
    assert.equal(await page.getByRole('link', { name: 'Inspect attempt' }).getAttribute('href'),
      '/console/runs/default/' + item.run_id + '#' + result.attempt_id)
    await appearance(page, output, 'checked-inbox')

    positions = [9, 16]
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.locator('.inbox-error').waitFor()

    assert.equal(await source.count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Approve and finish' }).count(), 0)

    item.graph = 'vendor_notice'
    positions = [8, 15]
    await page.getByRole('button', { name: 'All questions' }).click()
    await page.getByText(item.question).click()
    await source.waitFor()

    assert(await page.getByText('vendor_notice / review', { exact: true }).isVisible())
    assert.equal(await source.textContent(), message)

    item.graph = 'support_topic'
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.locator('.inbox-error').waitFor()

    assert.equal(await source.count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Approve and finish' }).count(), 0)

    await page.goto(origin + '/console/runs/default/' + item.run_id + '#' + result.attempt_id)
    await page.getByText('Attempt events on this page').waitFor()

    assert(await page.locator('#event-inspector').getByText(result.attempt_id, { exact: true }).first().isVisible())
    diagnostics.check()
  })
}

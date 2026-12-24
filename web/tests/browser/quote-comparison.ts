import assert from 'node:assert/strict'
import { join } from 'node:path'
import type { Page, Request } from 'playwright'
import type { PinnedGraph } from '../../src/api/runInputs.ts'
import { checkKeyboardFocus } from './page.ts'

export async function checkQuoteComparison(page: Page, directory: string, base: string, pin: PinnedGraph,
  detail: { id: string; run_id: string }, second: { id: string; created_at: string; digest: string; contract_digest: string }) {
  const artifacts = base + 'runs/' + detail.run_id + '/artifacts?limit=100'
  const inputs = base + 'runs/' + detail.run_id + '/inputs'
  const press = (name: string) => page.getByRole('button', { name, exact: true }).press('Enter')
  const comparison = page.locator('.input-comparison')
  const result = comparison.locator('.quote-comparison')
  const excerpt = result.getByRole('region', { name: 'First exact match' })
  const close = async (action: '← Back' | 'Close inspection' = '← Back') => {
    await page.keyboard.press('Escape')
    await comparison.waitFor({ state: 'detached' })
    await press(action)
    if (action === 'Close inspection') await page.locator('dialog.inspection').waitFor({ state: 'detached' })
  }
  const open = async (params: unknown, preview: unknown, changes: Record<string, unknown> = {}, item: { id: string } = detail) => {
    await page.route(base + 'artifacts/' + item.id, route => route.fulfill({ json: {
      ...detail, ...item, preview, ...changes,
    } }), { times: 1 })
    await page.route(inputs, route => route.fulfill({ json: {
      ...pin, run_id: detail.run_id, truncated: params === null, params,
    } }), { times: 1 })
    await page.locator('#' + item.id).press('Enter')
    await press('Compare with run inputs')
    await comparison.waitFor()
  }
  const quote = 'charged twice'
  const message = '📦 I was charged twice for one order. I was charged twice.'
  const reads: string[] = []
  const record = (request: Request) => {
    if (request.url().includes('/api/')) reads.push(request.method() + ' ' + request.url())
  }
  const checkReads = (id: string) => {
    page.off('request', record)
    assert.deepEqual(reads, ['GET ' + artifacts, 'GET ' + base + 'artifacts/' + id, 'GET ' + inputs])
    reads.length = 0
  }
  await page.getByRole('button', { name: 'Show run artifacts' }).waitFor()

  const path = 'classify.summary.quote'
  const report = {
    ...second, output_name: 'report', node_instance_id: 'node_' + '4'.repeat(26),
    attempt_id: null, worker_id: null, payload_digest: second.digest,
  }
  const validation = {
    outcome: 'valid', rule: 'quote_in_input.v1', report_id: report.id.slice(4), receipt_id: '5'.repeat(26),
    report_digest: report.digest, receipt_digest: '6'.repeat(64), report_contract: report.contract_digest,
    receipt_contract: '7'.repeat(64), execution_contract: '8'.repeat(64), prompt_digest: '9'.repeat(64),
  }
  const proof = {
    run_id: detail.run_id, source: '$params.message', source_digest: 'b'.repeat(64),
    summary_id: detail.id.slice(4), summary_digest: 'c'.repeat(64), quote: path,
  }
  const literal = { topic: 'other', quote: path }
  for (const [row, source, preview, validation_result] of [
    [{ ...report, node_path: 'quote_source' }, message, { ...proof, matched: true, positions: [8, 21] }, validation],
    [{ ...report, node_path: null }, path, { ...proof, matched: false, positions: [] }, validation],
    [{ ...second, output_name: 'summary', node_path: 'classify' }, path, literal, { outcome: 'valid' }],
    [{ ...second, output_name: 'report', node_path: null }, path, literal, { outcome: 'valid' }],
  ] as const) {
    const item = { ...row, size: Buffer.byteLength(JSON.stringify(preview)) }
    await page.route(artifacts, route => route.fulfill({ json: {
      items: [item], observed_at: item.created_at, next_cursor: null,
    } }), { times: 1 })
    page.on('request', record)

    await press('Show run artifacts')
    await open({ message: source }, preview, { validation_result }, item)

    checkReads(item.id)
    assert.deepEqual(JSON.parse(await comparison.getByRole('region', { name: 'JSON preview' }).innerText()), preview)
    assert.deepEqual(JSON.parse(await comparison.getByRole('region', { name: 'Run inputs JSON' }).innerText()), { message: source })
    if (preview === literal) assert.equal(await excerpt.locator('mark').textContent(), path)
    else assert.equal(await result.count(), 0)
    await close('Close inspection')
  }

  page.on('request', record)

  await press('Show run artifacts')
  await open({ message }, { topic: 'billing', quote })

  assert.deepEqual(await result.locator('code').allTextContents(), ['output.quote', 'params.message'])
  assert.equal(await result.locator('strong').innerText(), 'First exact match')
  assert.equal(await excerpt.locator('bdi').evaluate(element => getComputedStyle(element).direction), 'ltr')
  assert.equal(await excerpt.locator('mark').innerText(), quote)
  assert(await result.getByRole('region', { name: 'First exact match. Characters 9 to 21', exact: true }).isVisible())
  assert.equal(await excerpt.textContent(), message.replace(quote, 'Start of match. charged twice End of match. '))
  await comparison.getByRole('region', { name: 'JSON preview' }).press('Tab')
  await checkKeyboardFocus(excerpt)
  await page.screenshot({ path: join(directory, 'compare-quote.png') })
  await page.setViewportSize({ width: 320, height: 568 })
  await result.scrollIntoViewIfNeeded()
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    assert(await comparison.evaluate(element => element.scrollWidth <= element.clientWidth))
    await page.screenshot({ path: join(directory, 'compare-quote-' + colorScheme + '.png') })
  }
  await page.setViewportSize({ width: 1280, height: 900 })
  checkReads(detail.id)
  await close()

  await open({ log: 'FAIL: café\r\nnext' }, { quote: 'FAIL: cafe\u0301\r\nnext' }, {}, second)

  assert.deepEqual(await result.locator('code').allTextContents(), ['output.quote', 'params.log'])
  assert.equal(await result.locator('strong').innerText(), 'No exact match')
  assert.equal(await excerpt.count(), 0)
  assert.doesNotMatch(await page.locator('body').textContent() ?? '', /charged twice/u)
  await page.screenshot({ path: join(directory, 'compare-quote-absent.png') })
  await close()

  for (const [word, suffix] of [['שלום', '!'], ['مرحبا', '؟'], ['42', '! שלום']] as const) {
    const source = word + suffix

    await open({ message: source }, { quote: word })

    assert.equal(await excerpt.locator('bdi').evaluate(element => getComputedStyle(element).direction), 'rtl')
    assert.equal(await excerpt.locator('mark').textContent(), word)
    await close()
  }

  const evidence = '<img>\n\t\u202e\\u202e\u200b\u2028'
  await open({ log: 'start ' + evidence + ' end' }, { cause: 'unknown', evidence }, { preview_source: 'derived_payload' })

  assert.deepEqual(await result.locator('code').allTextContents(), ['output.evidence', 'params.log'])
  assert.equal(await excerpt.locator('mark').textContent(), '<img>\\n\\t\\u202e\\\\u202e\\u200b\\u2028')
  assert.equal(await comparison.locator('img').count(), 0)
  await close()

  const prefix = 'x'.repeat(95) + '🧪'
  await open({ log: prefix + '…' }, { quote: prefix })

  assert.equal(await excerpt.getAttribute('aria-label'), 'First exact match. Characters 1 to 96')
  assert.equal(await excerpt.locator('mark').textContent(), prefix)
  assert.equal(await excerpt.textContent(), 'Start of match. ' + prefix + ' End of match. …')
  await close()

  const line = prefix + 'y'.repeat(1024)
  await open({ log: '📋'.repeat(1000) + line + 'end' }, { quote: line })

  const caption = 'Characters 1001 to 2120. Only the first 96 characters of the match are shown.'
  assert(await result.getByText(caption, { exact: true }).isVisible())
  assert.equal(await excerpt.getAttribute('aria-label'), 'First exact match. ' + caption)
  assert.equal(await excerpt.locator('mark').textContent(), prefix)
  assert.equal(await excerpt.textContent(), '…' + '📋'.repeat(36) + 'Start of match. ' + prefix + ' Rest of match hidden.')
  await page.setViewportSize({ width: 320, height: 568 })
  assert(await comparison.evaluate(element => [element, ...element.querySelectorAll('.quote-source, pre')]
    .every(node => node.scrollWidth <= node.clientWidth)))
  await page.setViewportSize({ width: 1280, height: 900 })
  await close()

  for (const [params, preview, changes] of [
    [{ message, log: message }, { quote }],
    [{ log: message }, { quote, evidence: quote }],
    [{ message }, { evidence: quote }],
    [{ message }, { quote: '  \n' }],
    [{ log: 'a\u0085b' }, { evidence: '\u0085' }],
    [{ message: '\u001c\u001d\u001e\u001f' }, { quote: '\u001c\u001d\u001e\u001f' }],
    [{ message }, { quote: [quote] }],
    [{ message }, { quote }, { type_name: 'Text' }],
    [{ message }, { quote }, { payload_state: 'expired' }],
    [{ message }, null, { preview_truncated: true }],
    [null, { quote }],
  ] as const) {
    await open(params, preview, changes)

    assert.equal(await result.count(), 0)
    await close()
  }

  await open({ message }, { quote })
  await excerpt.waitFor()

  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await comparison.waitFor({ state: 'detached' })

  assert.doesNotMatch(await page.locator('body').textContent() ?? '', /charged twice/u)
  await press('Show run artifacts')
  await open({ message }, { quote })
  await excerpt.waitFor()
  await press('Back to artifact')
  await comparison.waitFor({ state: 'detached' })
  await page.route(inputs, route => route.fulfill({ json: {
    ...pin, graph_version_number: pin.graph_version_number + 1, run_id: detail.run_id, truncated: false, params: { message },
  } }), { times: 1 })

  await press('Compare with run inputs')
  await page.getByText('CLT003', { exact: true }).waitFor()

  assert.equal(await result.count(), 0)
  assert.doesNotMatch(await page.locator('body').textContent() ?? '', /one order/u)
  await page.route(inputs, route => route.fulfill({ status: 403, contentType: 'application/json', body: 'hidden input' }), { times: 1 })

  await press('Retry inputs')
  await page.getByText(/You need transcript access/u).waitFor()

  assert.equal(await result.count(), 0)
  assert.doesNotMatch(await page.locator('body').textContent() ?? '', /one order|hidden input/u)
}

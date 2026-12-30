import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import { checkKeyboardFocus } from './page.ts'
import { appearance, csrf, journey, origin, root, session } from './run-list.ts'

export async function experimentChecks(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const graph = 'return_routing'
    const version = { graph, number: 1, graph_version_id: 'gv_' + '0'.repeat(26) }
    const url = origin + root + 'graphs/' + graph + '/experiments'
    const plan_id = 'ev_' + '1'.repeat(26)
    const digest = 'a'.repeat(64)
    const item = '2'.repeat(26)
    const other = '2'.repeat(12) + '3' + '2'.repeat(13)
    let duplicate = false
    const deadline = '2026-12-22T10:00:00.000000Z'
    const source = { message: 'My shipping label says  paid\nbut the box is late.' }
    const ticket = 'e'.repeat(32)
    const outcomes = ['hold', 'ship', 'return']
    const critical = [{ expected: 'hold', observed: 'ship' }, { expected: 'return', observed: 'ship' }]
    const series = { plan_id, outcomes, critical, environment: 'recorded_staging', intake_until: deadline, cutoff: deadline, expires_at: deadline,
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
    let hold: AbortController | undefined
    const release = new AbortController()
    const replied = new AbortController()
    await page.route(origin + root + 'launchable-graphs?**', route => route.fulfill({ json: { items: [version], next_cursor: null } }))
    await page.route(origin + root + 'launchable-graphs/' + graph, route => route.fulfill({
      headers: { 'X-Kora-Start': 'request', 'X-Kora-Evaluations': 'recorded', 'X-Kora-Experiments': 'recorded' },
      json: { ...version, params_schema: {} },
    }))
    await page.route(url + '**', async (route, request) => {
      assert.equal(await request.headerValue('authorization'), null)
      if (hold && request.method() === 'GET') await once(hold.signal, 'abort')
      if (request.method() === 'POST') {
        assert.equal(await request.headerValue('x-csrf-token'), csrf)
        const body: unknown = request.postDataJSON()
        const attempt = writes.push(body)
        if (attempt === 1) {
          await route.fulfill({ json: { action: 'deliver', plan_id, digest, item, arm: 'B' } })
        } else if (attempt === 3) {
          await route.fulfill({ json: {} })
        } else {
          if (attempt === 5 && !release.signal.aborted) await once(release.signal, 'abort')
          revision++
          await route.fulfill({ json: { action: 'label', item, revision, at: deadline } })
          if (attempt === 5) replied.abort()
        }
      } else if (request.url() === url + '?queue=labels') {
        const items = [{ item, revision, deadline, source }]
        if (duplicate) items.unshift({ item: other, revision, deadline, source })
        await route.fulfill({ json: { instructions: 'Use only this first message.', outcomes, items,
          ...(invalid ? { recommendation: 'private' } : {}) } })
      } else {
        reads++
        await route.fulfill({ json: { plan_id, digest, series, history: null, state: sealed ? 'closed' : 'open', planned: 2,
          assigned: sealed ? 2 : writes.length, actions: sealed ? [] : ['deliver', 'pause', 'stop'], report: sealed ? report : null } })
      }
    })

    await page.goto(session)
    await page.getByRole('button', { name: 'default' }).press('Enter')
    await page.getByRole('button', { name: graph + ' Version 1' }).press('Enter')
    const intake = page.getByRole('button', { name: 'Experiments', exact: true })
    const dialog = page.getByRole('dialog')
    async function reopen(name: 'Experiments' | 'Blind labels') {
      hold = new AbortController()
      try {
        const observed = await page.evaluate(async name => {
          const previous = document.querySelector<HTMLDialogElement>('dialog.experiment-dialog[open]')
          const close = Array.from(previous?.querySelectorAll('button') ?? []).find(button => button.textContent === 'Close')
          const opener = Array.from(document.querySelectorAll('button')).find(button => button.textContent === name)
          if (!previous || !close || !opener) throw new Error('Missing experiment control')
          const closed = new Promise<void>(resolve => {
            previous.addEventListener('close', () => { resolve() }, { once: true })
          })
          const visible = () => document.querySelector<HTMLDialogElement>('dialog.experiment-dialog[open]')
          let leaked = false
          const watch = new MutationObserver(() => {
            if (visible()?.querySelector('fieldset')?.textContent) leaked = true
          })
          watch.observe(document.body, { subtree: true, childList: true, attributes: true })

          close.click()
          opener.click()
          await closed
          await new Promise<void>(resolve => { requestAnimationFrame(() => { resolve() }) })
          watch.disconnect()
          const current = visible()
          return { title: current?.querySelector('h2')?.textContent, focused: current?.contains(document.activeElement), leaked }
        }, name)
        assert.deepEqual(observed, { title: name === 'Experiments' ? 'Experiment queue' : name, focused: true, leaked: false })
      } finally {
        hold.abort()
        hold = undefined
      }
    }

    await intake.press('Enter')
    const message = dialog.getByLabel('First message')
    await message.waitFor()
    assert.equal(await page.locator('dialog.experiment-dialog[open]').count(), 1)
    assert.equal(await page.getByRole('button', { name: 'Experiments', exact: true, includeHidden: true }).count(), 1)
    assert.equal(await page.getByRole('button', { name: 'Blind labels', exact: true, includeHidden: true }).count(), 1)
    await page.setViewportSize({ width: 320, height: 568 })
    await page.evaluate(async () => { await document.fonts.ready })
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      await dialog.getByRole('button', { name: 'Refresh queue' }).press('Enter')
      await message.waitFor()

      for (let index = 0; index < 6; index++) await page.keyboard.press('Tab')

      await checkKeyboardFocus(message)
      assert(await message.evaluate(element => {
        const bounds = element.closest('dialog')?.getBoundingClientRect()
        const rect = element.getBoundingClientRect()
        const style = getComputedStyle(element)
        const margin = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset) + 1
        return bounds && rect.top >= bounds.top + margin && rect.bottom <= bounds.bottom - margin
          && rect.left >= bounds.left + margin && rect.right <= bounds.right - margin
      }))
      await page.screenshot({ path: join(output, 'experiment-message-' + colorScheme + '.png') })
    }
    await dialog.getByLabel(/Persistent ticket/u).fill(ticket)
    await dialog.getByLabel('Idempotency key').fill('delivery-1')
    await dialog.getByLabel('First message').fill(source.message)
    assert(await dialog.getByText('Expected hold, observed ship').isVisible())
    await appearance(page, output, 'experiment-intake')
    await dialog.getByRole('button', { name: 'Deliver ticket' }).press('Enter')
    await dialog.getByText('1 of 2 assigned').waitFor()
    assert.deepEqual(writes[0], { plan_id, digest, key: 'delivery-1', action: 'deliver', source, ticket })
    sealed = true
    await dialog.getByRole('button', { name: 'Refresh queue' }).press('Enter')
    await dialog.getByText(/Bounds for B minus A/u).waitFor()
    assert.equal(await dialog.getByText(/Agresti/u).count(), 0)
    await appearance(page, output, 'experiment-report')
    await reopen('Blind labels')
    await dialog.getByText(source.message).waitFor()
    await page.keyboard.press('Tab')
    assert(await dialog.getByLabel('Topic').evaluate(element => document.activeElement === element && element.matches(':focus-visible')))
    await reopen('Experiments')
    await dialog.getByText(/Bounds for B minus A/u).waitFor()
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'hidden' })
    assert(await intake.evaluate(element => document.activeElement === element))
    const before = reads
    await page.getByRole('button', { name: 'Blind labels' }).press('Enter')
    await dialog.getByText(source.message).waitFor()

    const displayed = dialog.getByRole('form', { name: 'Item ' + item }).getByText(source.message)
    assert.equal(await displayed.innerText(), source.message)
    assert.equal(await displayed.evaluate(element => getComputedStyle(element).fontSize), '17px')
    assert.doesNotMatch(await dialog.innerText(), /candidate|assigned|recommend|price|baseline/iu)
    assert(await dialog.getByText(/Earlier evaluations may bias/u).isVisible())
    assert.deepEqual(await dialog.getByRole('option').allTextContents(), ['Choose a topic', ...outcomes])
    assert.doesNotMatch(await dialog.innerText(), /observed|critical errors|billing|delivery/iu)
    await appearance(page, output, 'experiment-labels')
    await dialog.getByLabel('Topic').selectOption('ship')
    await dialog.getByRole('button', { name: 'Save label' }).press('Enter')
    await dialog.getByRole('button', { name: 'Correct label' }).waitFor()
    assert.equal(await dialog.getByLabel('Topic').inputValue(), '')
    duplicate = true
    await reopen('Blind labels')
    const correction = dialog.getByRole('form', { name: 'Item ' + item })
    await correction.getByRole('button', { name: 'Correct label' }).waitFor()

    assert.deepEqual(await dialog.locator('form code').allTextContents(), [other, item])
    assert.equal(await dialog.getByText(source.message).count(), 2)
    assert.equal(await correction.getByLabel('Topic').inputValue(), '')
    assert.equal(await dialog.getByRole('form', { name: 'Item ' + other }).getByLabel('Topic').inputValue(), '')
    assert.doesNotMatch(await dialog.innerText(), /candidate|assigned|recommend|price|baseline/iu)
    await page.setViewportSize({ width: 320, height: 568 })
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))
      await page.screenshot({ path: join(output, 'experiment-duplicates-' + colorScheme + '.png') })
    }
    duplicate = false
    invalid = true
    await dialog.getByRole('button', { name: 'Refresh queue' }).press('Enter')
    await dialog.getByText(/Could not verify/u).waitFor()

    assert.equal(reads, before)
    assert.equal(await dialog.getByText(source.message).count(), 0)
    assert.equal(await dialog.locator('form code').count(), 0)
    assert.equal(writes.length, 2)
    assert.deepEqual(writes[1], { item, action: 'label', revision: 0, label: { topic: 'ship' }, key: (writes[1] as Record<string, unknown>).key })
    diagnostics.check()

    invalid = false
    await dialog.getByRole('button', { name: 'Refresh queue' }).press('Enter')
    await dialog.getByLabel('Topic').selectOption('hold')
    await dialog.getByRole('button', { name: 'Correct label' }).press('Enter')
    const retry = dialog.getByRole('button', { name: 'Retry same request' })
    await retry.waitFor()
    assert.equal(writes.length, 3)
    await retry.press('Enter')
    await dialog.getByText('Saved.', { exact: true }).waitFor()
    assert.deepEqual(writes[3], writes[2])
    const pending = page.waitForRequest(request => request.url() === url && request.method() === 'POST')
    await dialog.getByLabel('Topic').selectOption('ship')
    await dialog.getByRole('button', { name: 'Correct label' }).press('Enter')
    const held = await pending
    const stopped = page.waitForEvent('requestfailed', { predicate: request => request === held })
    const settled = once(replied.signal, 'abort')

    try {
      await reopen('Experiments')
      await dialog.getByText(/Bounds for B minus A/u).waitFor()
    } finally {
      release.abort()
    }
    await settled
    assert.equal((await stopped).failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(writes.length, 5)
    assert.equal(await dialog.getByText(source.message).count(), 0)
    assert(await dialog.getByRole('status').evaluate(element => document.activeElement === element))
    await dialog.getByRole('button', { name: 'Close' }).press('Enter')
    await page.getByText(/Evaluation action unconfirmed/u).waitFor()
    assert(await intake.evaluate(element => document.activeElement === element))
    await intake.press('Enter')
    await dialog.getByText(/Bounds for B minus A/u).waitFor()

    await page.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' })
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await dialog.waitFor({ state: 'hidden' })
    assert.equal(await page.getByText(/Bounds for B minus A/u).count(), 0)
    assert(await intake.evaluate(element => document.activeElement === element))
    assert.deepEqual(diagnostics.events, [{ kind: 'requestfailed', detail: 'net::ERR_ABORTED' }])
  })
}

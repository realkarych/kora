import assert from 'node:assert/strict'
import { once } from 'node:events'
import { csrf, journey, origin, root, session } from './run-list.ts'

export async function candidateChecks() {
  await journey('disabled', async (page, diagnostics) => {
    const graph = 'support_topic'
    const version = { graph, number: 1, graph_version_id: 'gv_' + '0'.repeat(26) }
    const trial = { graph, number: 1, registered_revision: 4, candidate_id: 'rc_' + '1'.repeat(26), author_id: '2'.repeat(26),
      ir_digest: 'a'.repeat(64), source_digest: null, execution_contract_digest: 'f'.repeat(64),
      created_at: '2026-12-22T10:00:00.000000Z', deployment_digest: 'e'.repeat(64) }
    const status = { graph, graph_id: '3'.repeat(26), namespace_id: '4'.repeat(26), default_version: version.graph_version_id, revision: 3, mode: 'protected', can_stage: true, decision_maker: false,
      suite_digest: 'c'.repeat(64), rules_digest: 'd'.repeat(64) }
    const ir = '{"graph":{"id":"support_topic","params":{"minimum":9007199254740993}}}'
    const uploads: string[] = []
    let history: unknown[] | undefined
    const release = new AbortController()
    const held = once(release.signal, 'abort')
    const url = origin + root + 'graphs/' + graph + '/candidates'
    await page.route(origin + root + 'launchable-graphs?**', route => route.fulfill({ json: { items: [version], next_cursor: null } }))
    await page.route(origin + root + 'launchable-graphs/' + graph, route => route.fulfill({
      headers: { 'X-Kora-Start': 'request' }, json: { ...version, params_schema: {} },
    }))
    await page.route(url, async (route, request) => {
      assert.equal(await request.headerValue('authorization'), null)
      if (request.method() === 'POST') {
        assert.equal(await request.headerValue('x-csrf-token'), csrf)
        uploads.push(request.postData() ?? '')
        if (uploads.length === 2) await held
        await route.fulfill({ json: trial })
      } else {
        await route.fulfill({ json: { ...status, candidates: history ?? (uploads.length ? [trial] : []) } })
      }
    })
    await page.goto(session)
    await page.getByRole('button', { name: 'default' }).press('Enter')
    await page.getByRole('button', { name: 'support_topic Version 1' }).press('Enter')
    await page.getByText('Release candidates').press('Enter')
    await page.getByText('Protected · Revision 3').waitFor()
    assert.equal(await page.getByText('Evaluations and decisions', { exact: true }).count(), 0)

    const draft = page.getByLabel('Compiled graph JSON')
    const stage = page.getByRole('button', { name: 'Stage for trial' })
    await draft.fill(ir)
    const removed = await draft.evaluate(field => {
      window.dispatchEvent(new Event('focus'))
      return !field.isConnected
    })
    assert(removed)
    await page.getByText('Protected · Revision 3').waitFor()
    assert.equal(await draft.inputValue(), '')
    await draft.fill(ir)
    status.can_stage = false
    await stage.press('Enter')
    await page.getByText(/Access or protection changed/u).waitFor()
    assert.equal(await draft.count(), 0)
    assert.equal(uploads.length, 0)

    status.can_stage = true
    await page.getByRole('button', { name: 'Refresh candidates' }).press('Enter')
    await draft.fill(ir)
    status.revision++
    await stage.press('Enter')
    await page.getByText('Protected · Revision 4').waitFor()
    assert.equal(await draft.inputValue(), '')
    assert.equal(uploads.length, 0)

    await draft.fill(ir)
    status.graph_id = '5'.repeat(26)
    await stage.press('Enter')
    await page.getByText('Protection details').press('Enter')
    await page.getByText(status.graph_id).waitFor()
    assert.equal(await draft.inputValue(), '')
    assert.equal(uploads.length, 0)

    await draft.fill('{"prompt":"' + 'я'.repeat(66000) + '"}')
    await stage.press('Enter')
    await page.getByText('The complete request must fit in 128 KiB.').waitFor()
    assert.equal(uploads.length, 0)

    await draft.fill(ir)
    await stage.press('Enter')
    await page.getByText('Trial details').press('Enter')
    await page.getByText(trial.candidate_id, { exact: true }).waitFor()
    await page.setViewportSize({ width: 320, height: 900 })

    await page.locator('[data-disclosure="version"] summary').press('Enter')

    assert.equal(uploads.length, 1)
    assert(uploads[0]?.includes(ir))
    assert.deepEqual(JSON.parse(uploads[0] ?? ''), { graph, expected_revision: 4, ir: JSON.parse(ir) as unknown, resources: [] })
    assert(await page.getByText(version.graph_version_id).isVisible())
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    const other = { ...trial, candidate_id: 'rc_' + '5'.repeat(26) }
    const refresh = page.getByRole('button', { name: 'Refresh candidates' })
    for (const invalid of [
      [{ ...trial, number: 2 }, trial],
      [trial, { ...other, number: 2 }],
      [trial, other],
      [{ ...trial, registered_revision: 5 }],
      [{ ...trial, graph: 'other' }],
      [{ ...trial, ir_digest: 'unknown' }],
      [{ ...trial, number: 2147483648 }],
    ]) {
      history = invalid
      await refresh.press('Enter')
      await page.getByText(/Check the compiled JSON and access/u).waitFor()
      assert.equal(await draft.count(), 0)
      assert.equal(await page.getByText(trial.candidate_id, { exact: true }).count(), 0)
      history = undefined
      await refresh.press('Enter')
      await draft.waitFor()
    }

    diagnostics.check()
    await draft.fill(ir)
    const posting = page.waitForRequest(request => request.url() === url && request.method() === 'POST')
    await stage.press('Enter')
    const pending = await posting
    const cancelled = page.waitForEvent('requestfailed', { predicate: request => request === pending })
    const rechecking = page.waitForRequest(origin + root + 'launchable-graphs/' + graph)
    try {
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      await rechecking
      await page.getByText('Protected · Revision 4').waitFor()
      await page.getByText('Registration unconfirmed. Check the candidate history before retrying.').waitFor()
      assert.equal(await draft.inputValue(), '')
      assert.equal(uploads.length, 2)
    } finally {
      release.abort()
    }
    assert.equal((await cancelled).failure()?.errorText, 'net::ERR_ABORTED')
    await page.getByRole('button', { name: 'Dismiss registration notice' }).press('Enter')
    assert.equal(await page.getByText(/Registration unconfirmed/u).count(), 0)
    await draft.fill(ir)
    await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: '9'.repeat(64), secure: true, sameSite: 'Strict' }])
    await stage.press('Enter')
    await draft.waitFor({ state: 'detached' })
    assert.equal(uploads.length, 2)
    assert(!diagnostics.overflow)
    assert.deepEqual(diagnostics.events, [{ kind: 'requestfailed', detail: 'net::ERR_ABORTED' }])
  })
}

import assert from 'node:assert/strict'
import { join } from 'node:path'
import { checkedInbox, quoteFacts } from './checked-review.ts'
import { appearance, csrf, journey, origin, root, session } from './run-list.ts'
import { checkKeyboardFocus } from './page.ts'

const graph = 'return_routing'
const version = { graph, number: 1, graph_version_id: 'gv_' + '0'.repeat(26) }
const plan = 'ev_' + '1'.repeat(26)
const candidate = 'rc_' + '2'.repeat(26)
const digest = 'a'.repeat(64)
const environment = 'recorded_staging'
const at = '2026-12-22T10:00:00.000000Z'
const cost = { completeness: 'partial', pricing_status: 'unpriced', usd_estimate: null }
const target = { deployment_digest: digest, prompt_digest: digest, contract_digest: digest }
const baseline = { ...target, version: version.graph_version_id, number: 1 }
const trial = { ...target, version: 'gv_' + plan.slice(3), number: 2 }
const evidence = {
  events: 10, run_id: 'run_' + '2'.repeat(26), attempts: ['att_' + '3'.repeat(26)], cost,
  model: 'recorded-support-topic-v1', summary_id: '4'.repeat(26), session_id: '5'.repeat(26), evidence_digest: digest,
  output: { topic: 'delivery' }, outcome: 'pass',
}

export async function evaluationChecks(output: string) {
  await checkedInbox(output)
  await graphEvaluationChecks(output)
  await journey('disabled', async (page, diagnostics) => {
    const url = origin + root + 'graphs/' + graph + '/evals'
    const base = { environment, revision: 1, selected: baseline.version, selected_number: 1, can_propose: false, available: true, rollback: null }
    const item = { plan_id: plan, candidate_id: candidate, plan_digest: digest, number: 1, revision: 1, state: 'finished', operator_action: null }
    const message = 'My order is paid for. The courier is three days late.'
    const example = { id: 'late-courier', expected: { topic: 'delivery' }, params: { message }, rule: 'Late shipments are delivery issues.' }
    const report = {
      plan: {
        id: plan, namespace: 'default', namespace_id: '4'.repeat(26), graph_id: '3'.repeat(26),
        revision: 1, baseline, trial, environment, max_runs: 2,
        suite: { cases: [example], name: 'support' }, candidate: { graph, number: 1, candidate_id: candidate },
        rules: { check: 'support_topic.exact.v1', repeats: 1, seconds: 300, require_price: false }, expires_at: at,
      },
      scores: { planned: 1, complete: 1, fixed: 0, regressions: 1, baseline: 1, candidate: 0, baseline_paired: 1,
        candidate_paired: 0, baseline_cost: cost, candidate_cost: cost },
      pairs: [{ repeat: 1, case_id: example.id, baseline: evidence, change: 'regressed',
        candidate: { ...evidence, run_id: 'run_' + '6'.repeat(26), outcome: 'fail', output: { topic: 'billing' } } }],
      blockers: ['wrong_topic'], eligible: false, actions: ['reject'], state: 'finished', report_digest: digest,
    }
    const reason = 'The courier case regressed.'
    const decision = { action: 'reject', plan_id: plan, plan_digest: digest, environment, actor_id: '4'.repeat(26), at, reason }
    const posts: unknown[] = []
    let quoted = false
    let absent = false
    let passing = false
    let revoked = false
    let malformed = false
    let expired = false
    let rollingBack = false
    let rolledBack = false
    let expiredRequests = 0
    await page.route(origin + root + 'launchable-graphs?**', route => route.fulfill({ json: { items: [version], next_cursor: null } }))
    await page.route(origin + root + 'launchable-graphs/' + graph, route => route.fulfill({
      headers: { 'X-Kora-Start': 'request', 'X-Kora-Evaluations': 'recorded' }, json: { ...version, params_schema: {} },
    }))
    await page.route(origin + root + 'graphs/' + graph + '/candidates', route => route.fulfill({ json: {
      graph, graph_id: '3'.repeat(26), namespace_id: '4'.repeat(26), default_version: version.graph_version_id,
      revision: 1, mode: 'protected', can_stage: true, decision_maker: true, suite_digest: digest, rules_digest: digest,
      candidates: [{ graph, number: 1, registered_revision: 1, candidate_id: candidate, author_id: '2'.repeat(26),
        ir_digest: digest, source_digest: null, execution_contract_digest: digest, created_at: at, deployment_digest: digest }],
    } }))
    await page.route(url + '**', async (route, request) => {
      assert.equal(await request.headerValue('authorization'), null)
      if (request.method() === 'POST') {
        assert.equal(await request.headerValue('x-csrf-token'), csrf)
        posts.push(request.postDataJSON())
        report.actions = []
        if (rollingBack) {
          rolledBack = true
          await route.fulfill({ json: { ...decision, action: 'rollback' } })
        } else {
          const stopping = report.state === 'running'
          item.state = report.state = stopping ? 'stopping' : 'rejected'
          await route.fulfill({ json: { ...decision, action: stopping ? 'stop' : 'reject' } })
        }
      } else if (revoked && request.url() !== url) {
        await route.fulfill({ status: 403, json: {} })
      } else if (malformed && request.url() !== url) {
        await route.fulfill({ json: { report: null } })
      } else if (expired && request.url() !== url) {
        expiredRequests++
        await route.fulfill({ status: 409, json: {} })
      } else {
        const detail = request.url() === url + '?plan=' + plan
        if (detail && report.state === 'running') report.report_digest = report.report_digest === digest ? 'f'.repeat(64) : digest
        const rollback = expired && !rolledBack ? { plan_id: plan, plan_digest: digest, can_rollback: true, previous_version: trial.version, previous_number: 2 } : null
        const snapshot = quoted ? {
          ...report, plan: { ...report.plan, rules: { ...report.plan.rules, check: 'support_topic.quote.v1' } },
          eligible: passing, actions: passing ? ['release'] : report.actions,
          blockers: passing ? [] : absent ? ['unmatched_quote'] : report.blockers,
          scores: passing ? { ...report.scores, candidate: 1, candidate_paired: 1, regressions: 0 } : report.scores,
          pairs: report.pairs.map(pair => ({
            ...pair, change: passing ? 'still_passing' : pair.change,
            baseline: { ...pair.baseline, output: { topic: 'delivery', quote: 'courier' }, evidence: quoteFacts(message, [26, 33]) },
            candidate: passing
              ? { ...pair.candidate, outcome: 'pass', output: { topic: 'delivery', quote: 'three days late' }, evidence: quoteFacts(message, [37, 52]) }
              : absent
                ? { ...pair.candidate, output: { topic: 'delivery', quote: 'refunded' }, evidence: quoteFacts(message, []) }
                : { ...pair.candidate, output: { topic: 'billing', quote: 'paid' }, evidence: quoteFacts(message, [12, 16]) },
          })),
        } : report
        await route.fulfill({ json: { ...base, can_propose: expired, rollback, can_read: !revoked, items: [item],
          report: detail ? { ...snapshot, history: !passing && posts.length ? [decision] : [] } : null } })
      }
    })

    await page.goto(session)
    await page.getByRole('button', { name: 'default' }).press('Enter')
    await page.getByRole('button', { name: graph + ' Version 1' }).press('Enter')
    await page.getByText('Evaluations and decisions').press('Enter')
    await page.getByText('Release blocked').waitFor()
    await page.getByText(example.id, { exact: true }).locator('..').press('Enter')
    await page.getByText(message, { exact: true }).waitFor()
    await page.getByText('billing · fail').waitFor()
    assert.equal(await page.getByRole('link', { name: 'Open A run' }).getAttribute('href'), '/console/runs/default/' + evidence.run_id)
    assert.equal(await page.getByRole('button', { name: 'Release candidate', exact: true }).count(), 0)
    await appearance(page, output, 'evaluation-pairs')
    const reject = page.getByRole('button', { name: 'Reject candidate', exact: true })
    const field = page.getByLabel('Decision reason')
    const submit = page.getByRole('button', { name: 'Confirm · Reject candidate' })
    async function cancelDraft(action: string) {
      const opener = page.getByRole('button', { name: action, exact: true })
      const sent = posts.length
      await opener.press('Enter')
      await field.fill('Unsent decision')

      await field.press('Escape')

      await checkKeyboardFocus(opener)
      assert.equal(await field.count(), 0)
      await opener.press('Enter')
      assert.equal(await field.inputValue(), '')
      await page.getByRole('button', { name: 'Cancel', exact: true }).press('Enter')
      await checkKeyboardFocus(opener)
      assert.equal(posts.length, sent)
    }
    await cancelDraft('Reject candidate')
    await reject.press('Enter')
    assert(await field.evaluate(input => document.activeElement === input))
    await field.fill('Checked the courier case')
    await field.press('Enter')
    await submit.press('Enter')
    const invalid = page.getByText(/Use a single line/u)
    await invalid.waitFor()
    assert.equal(await field.getAttribute('aria-invalid'), 'true')
    assert(await field.evaluate(input => document.activeElement === input))
    assert.equal(await field.inputValue(), 'Checked the courier case\n')
    await field.fill('Draft')
    await invalid.waitFor({ state: 'hidden' })
    const pasted = await field.evaluate(input => {
      const clipboardData = new DataTransfer()
      clipboardData.setData('text/plain', 'Review\tfailed')
      return input.dispatchEvent(new ClipboardEvent('paste', { clipboardData, bubbles: true, cancelable: true }))
    })
    assert.equal(pasted, false)
    await invalid.waitFor()
    assert.equal(await field.inputValue(), 'Draft')
    await submit.press('Enter')
    assert(await field.evaluate(input => document.activeElement === input))
    assert(await page.getByText(message, { exact: true }).isVisible())
    assert.equal(posts.length, 0)
    await field.fill(reason)
    await invalid.waitFor({ state: 'hidden' })
    report.report_digest = 'd'.repeat(64)
    await submit.press('Enter')
    await page.getByText(/Evidence, selection or access changed/u).waitFor()
    assert.equal(posts.length, 0)
    await reject.press('Enter')
    await field.fill(reason)
    await submit.press('Enter')
    await page.getByText('Saved · Reject candidate').waitFor()
    assert.equal(posts.length, 1)
    assert.deepEqual(posts[0], { action: 'reject', plan_id: plan, plan_digest: digest, expected_revision: 1, reason,
      report_digest: report.report_digest, key: (posts[0] as Record<string, unknown>).key })
    await page.getByText('Decision history (1)').press('Enter')
    await page.getByText(reason).waitFor()
    quoted = true
    await page.getByRole('button', { name: 'Refresh evaluations' }).press('Enter')
    await page.getByText(/Trials stop before Inbox/u).waitFor()
    const sources = page.getByRole('region', { name: 'Original message' })
    const selection = page.getByText(example.id, { exact: true }).locator('..')
    if (!await sources.first().isVisible()) await selection.press('Enter')

    assert.deepEqual(await sources.locator('mark').allTextContents(), ['courier', 'paid'])
    assert.equal(await page.getByRole('button', { name: 'Approve and finish' }).count(), 0)
    assert(await page.getByText('Topic · billing').isVisible())

    absent = true
    await page.getByRole('button', { name: 'Refresh evaluations' }).press('Enter')
    await page.getByText(/A candidate quote is absent/u).waitFor()
    if (!await sources.first().isVisible()) await selection.press('Enter')
    await page.getByText(/Verify the source manually/u).waitFor()

    assert.deepEqual(await sources.locator('mark').allTextContents(), ['courier'])
    assert.equal(await page.getByRole('button', { name: 'Release candidate', exact: true }).count(), 0)

    for (const field of ['prompt_digest', 'contract_digest'] as const) {
      trial[field] = 'c'.repeat(64)
      await page.getByRole('button', { name: 'Refresh evaluations' }).press('Enter')
      await page.getByText(/Could not verify this evaluation/u).waitFor()

      assert.equal(await sources.count(), 0)
      assert.equal(await page.getByRole('link', { name: 'Open A run' }).count(), 0)

      trial[field] = digest
      await page.getByRole('button', { name: 'Refresh evaluations' }).press('Enter')
      await page.getByText(/A candidate quote is absent/u).waitFor()
    }

    absent = false
    passing = true
    await page.getByRole('button', { name: 'Refresh evaluations' }).press('Enter')
    await page.getByRole('button', { name: 'Release candidate', exact: true }).waitFor()
    await cancelDraft('Release candidate')
    if (!await sources.first().isVisible()) await selection.press('Enter')

    assert.deepEqual(await sources.locator('mark').allTextContents(), ['courier', 'three days late'])
    for (const name of ['Experiments', 'Blind labels', 'Plan experiment']) {
      assert.equal(await page.getByRole('button', { name, exact: true }).count(), 0)
    }

    const refresh = page.getByRole('button', { name: 'Refresh evaluations' })
    const pairs = report.pairs
    report.pairs = pairs.map(pair => ({ ...pair, repeat: 2 }))

    await refresh.press('Enter')

    await page.getByText(/Could not verify this evaluation/u).waitFor()
    assert.equal(await page.getByRole('button', { name: 'Release candidate', exact: true }).count(), 0)
    assert.equal(await sources.count(), 0)

    report.pairs = pairs

    await refresh.press('Enter')

    await page.getByRole('button', { name: 'Release candidate', exact: true }).waitFor()

    passing = false
    quoted = false
    report.actions = ['stop']
    item.state = report.state = 'running'
    await refresh.press('Enter')
    await page.getByRole('button', { name: 'Stop evaluation', exact: true }).press('Enter')
    const openingDigest = report.report_digest
    await field.fill('Finish early')
    await page.getByRole('button', { name: 'Confirm · Stop evaluation' }).press('Enter')
    await page.getByText('Saved · Stop evaluation').waitFor()
    assert.notEqual(report.report_digest, openingDigest)
    assert.deepEqual(posts[1], { action: 'stop', plan_id: plan, plan_digest: digest, expected_revision: 1, reason: 'Finish early',
      key: (posts[1] as Record<string, unknown>).key })
    diagnostics.check()
    expired = true
    const disclosure = page.getByText('Evaluations and decisions', { exact: true })
    await disclosure.press('Enter')
    await refresh.waitFor({ state: 'hidden' })
    await disclosure.press('Enter')
    await page.getByText(/Report expired or unavailable/u).waitFor()
    assert.equal(await page.getByText(message, { exact: true }).count(), 0)
    assert(await page.getByLabel('Saved evaluations').isEnabled())
    await page.getByText('Plan a new evaluation').press('Enter')
    assert(await page.getByLabel('Staged candidate').isEnabled())
    assert(await page.getByLabel('Suite JSON').isVisible())
    rollingBack = true
    await page.getByRole('button', { name: 'Roll back to v2' }).press('Enter')
    await field.fill('Restore the previous release')
    await page.getByRole('button', { name: 'Confirm · Roll back' }).press('Enter')
    await page.getByText('Saved · Roll back').waitFor()
    assert.equal(expiredRequests, 1)
    assert.deepEqual(posts[2], { action: 'rollback', plan_id: plan, plan_digest: digest, expected_revision: 1,
      reason: 'Restore the previous release', previous_version: trial.version, key: (posts[2] as Record<string, unknown>).key })
    expired = false
    await refresh.press('Enter')
    await page.getByText(example.id, { exact: true }).waitFor()
    report.plan.candidate.graph = 'support_topic'
    await refresh.press('Enter')
    await page.getByText(/Could not verify this evaluation/u).waitFor()
    assert.equal(await page.getByText(example.id, { exact: true }).count(), 0)
    report.plan.candidate.graph = graph
    await refresh.press('Enter')
    await page.getByText(example.id, { exact: true }).waitFor()
    malformed = true
    await refresh.press('Enter')
    await page.getByText(/Could not verify this evaluation/u).waitFor()
    assert.equal(await page.getByText(message, { exact: true }).count(), 0)
    assert.equal(await page.getByText(reason).count(), 0)
    assert.equal(await page.getByRole('link', { name: 'Open A run' }).count(), 0)
    malformed = false
    await refresh.press('Enter')
    await page.getByText(example.id, { exact: true }).locator('..').press('Enter')
    await page.getByText(message, { exact: true }).waitFor()
    revoked = true
    await page.getByRole('button', { name: 'Refresh evaluations' }).press('Enter')
    await page.getByText(/Access changed/u).waitFor()
    assert.equal(await page.getByText(message, { exact: true }).count(), 0)
    assert.equal(await page.getByText(reason).count(), 0)
    const selected = page.getByLabel('Saved evaluations')
    const start = page.getByRole('button', { name: 'Start paired runs', exact: true })
    const stop = page.getByRole('button', { name: 'Stop evaluation', exact: true })
    const operations: unknown[] = []
    let forbiddenReads = 0
    let operator = true
    let proof = digest
    let state = 'confirmed'
    const other = { ...item, number: 2, plan_id: 'ev_' + '7'.repeat(26), state: 'proposed' }
    await page.route(url + '**', async (route, request) => {
      if (request.url() !== url) {
        forbiddenReads++
        await route.fulfill({ status: 403, json: {} })
      } else if (request.method() === 'POST') {
        assert.equal(await request.headerValue('x-csrf-token'), csrf)
        operations.push(request.postDataJSON())
        const action = state === 'confirmed' ? 'start' : 'stop'
        state = action === 'start' ? 'running' : 'stopping'
        await route.fulfill({ json: { ...decision, action, reason: action === 'start' ? null : 'Stop safely' } })
      } else {
        const hint = state === 'confirmed' ? 'start' : state === 'running' ? 'stop' : null
        const target = { ...item, state, plan_digest: proof, operator_action: operator ? hint : null }
        await route.fulfill({ json: { ...base, can_read: false, items: [other, target], report: null } })
      }
    })
    await page.route(origin + '/api/v1/auth/current-session**', route => route.fulfill({ json: {
      owner: 'operator', approve: false, platform: false, observed_at: at, next_cursor: null,
      items: [{ name: 'default', transcripts: false }],
    } }))
    await page.goto(session)
    await page.getByRole('button', { name: 'default' }).press('Enter')
    await page.getByRole('button', { name: graph + ' Version 1' }).press('Enter')
    await disclosure.press('Enter')
    await page.getByText(/Transcript access is required/u).waitFor()
    assert(await selected.isEnabled())
    assert.equal(await start.count(), 0)
    await selected.selectOption(plan)
    await start.waitFor()
    assert.equal(await start.count(), 1)
    proof = 'c'.repeat(64)
    await start.press('Enter')
    await page.getByText(/Evidence, selection or access changed/u).waitFor()
    assert.equal(operations.length, 0)
    operator = false
    await start.press('Enter')
    await start.waitFor({ state: 'detached' })
    assert.equal(operations.length, 0)
    operator = true
    await refresh.press('Enter')
    await start.press('Enter')
    await page.getByText('Saved · Start paired runs').waitFor()
    assert.equal(await selected.inputValue(), plan)
    assert.equal(await stop.count(), 1)
    assert.deepEqual(operations[0], { action: 'start', plan_id: plan, plan_digest: proof, expected_revision: 1,
      key: (operations[0] as Record<string, unknown>).key })
    await stop.press('Enter')
    await field.fill('Stop safely')
    operator = false
    const confirmStop = page.getByRole('button', { name: 'Confirm · Stop evaluation' })
    await confirmStop.press('Enter')
    await stop.waitFor({ state: 'detached' })
    assert.equal(operations.length, 1)
    operator = true
    await refresh.press('Enter')
    await stop.press('Enter')
    await field.fill('Stop safely')
    await confirmStop.press('Enter')
    await page.getByText('Saved · Stop evaluation').waitFor()
    assert.equal(await selected.inputValue(), plan)
    assert.equal(await stop.count(), 0)
    assert.deepEqual(operations[1], { action: 'stop', plan_id: plan, plan_digest: proof, expected_revision: 1,
      reason: 'Stop safely', key: (operations[1] as Record<string, unknown>).key })
    assert.equal(operations.length, 2)
    assert.equal(forbiddenReads, 0)
    assert.equal(await page.getByText(message, { exact: true }).count(), 0)
    assert.equal(await page.getByText(reason).count(), 0)
    assert(!diagnostics.overflow)
    assert.deepEqual(diagnostics.events, [
      { kind: 'http', detail: '409' },
      { kind: 'console', detail: 'Failed to load resource: the server responded with a status of 409 (Conflict)' },
      { kind: 'http', detail: '403' },
      { kind: 'console', detail: 'Failed to load resource: the server responded with a status of 403 (Forbidden)' },
    ])
  })
}

export async function graphEvaluationChecks(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const check = 'review.exact.v1'
    const example = { id: 'returns', expected: { topic: 'hold' }, params: { message: 'Wrong size' }, rule: 'Wait for pickup.' }
    const response = { ...evidence, output: example.expected }
    const item = { plan_id: plan, candidate_id: candidate, plan_digest: digest, number: 1, revision: 1, state: 'finished', operator_action: null }
    const base = { environment, revision: 1, selected: baseline.version, selected_number: 1, can_propose: false, can_read: true,
      available: true, rollback: null, items: [item] }
    const outcomes = ['hold', 'ship', 'refund']
    let critical: unknown = undefined
    const url = origin + root + 'graphs/' + graph + '/evals'
    await page.route(origin + root + 'launchable-graphs?**', route => route.fulfill({ json: { items: [version], next_cursor: null } }))
    await page.route(origin + root + 'launchable-graphs/' + graph, route => route.fulfill({
      headers: { 'X-Kora-Start': 'request', 'X-Kora-Evaluations': 'recorded', 'X-Kora-Experiments': 'recorded' },
      json: { ...version, params_schema: {} },
    }))
    await page.route(url + '**', route => route.fulfill({ json: { ...base, report: route.request().url() === url ? null : {
      plan: { id: plan, namespace: 'default', namespace_id: '4'.repeat(26), graph_id: '3'.repeat(26), outcomes, critical,
        revision: 1, baseline, trial, environment, max_runs: 2, expires_at: at, suite: { name: 'returns', cases: [example] },
        candidate: { graph, number: 1, candidate_id: candidate }, rules: { check, repeats: 1, seconds: 300, require_price: false } },
      scores: { planned: 1, complete: 1, fixed: 0, regressions: 0, baseline: 1, candidate: 1, baseline_paired: 1,
        candidate_paired: 1, baseline_cost: cost, candidate_cost: cost },
      pairs: [{ repeat: 1, case_id: example.id, baseline: response, candidate: response, change: 'still_passing' }],
      history: [], blockers: [], eligible: true, actions: ['release'], state: 'finished', report_digest: digest,
    } } }))
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const dialog = page.getByRole('dialog')
    await page.goto(session)
    await button('default').press('Enter')
    await button(graph + ' Version 1').press('Enter')

    await page.getByText('Evaluations and decisions').press('Enter')
    await page.getByText(/Paired evaluations only/u).waitFor()

    assert.equal(await button('Plan experiment').count(), 0)
    assert(await button('Release candidate').isVisible())

    critical = [{ expected: 'hold', observed: 'ship' }, { expected: 'refund', observed: 'hold' }]
    await button('Refresh evaluations').press('Enter')
    await button('Plan experiment').press('Enter')
    await dialog.getByText('Expected hold, observed ship').waitFor()

    assert(await dialog.getByText('Expected refund, observed hold').isVisible())
    assert.doesNotMatch(await dialog.innerText(), /billing|delivery/u)
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      await page.setViewportSize({ width: colorScheme === 'light' ? 1280 : 320, height: 844 })
      await button('Authorize series').scrollIntoViewIfNeeded()

      assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))
      await page.screenshot({ path: join(output, 'evaluation-graph-' + colorScheme + '.png') })
    }
    await page.keyboard.press('Escape')

    await button('Release candidate').press('Enter')
    await page.getByLabel('Decision reason').fill('Reviewed critical outcomes')
    critical = [{ expected: 'ship', observed: 'hold' }]
    await button('Confirm · Release candidate').press('Enter')

    await page.getByText(/Evidence, selection or access changed/u).waitFor()
    assert.equal(await button('Confirm · Release candidate').count(), 0)

    critical = [{ expected: 'hold', observed: 'billing' }]
    await button('Refresh evaluations').press('Enter')
    await page.getByText(/Could not verify this evaluation/u).waitFor()

    assert.equal(await button('Plan experiment').count(), 0)
    assert.equal(await button('Release candidate').count(), 0)
    diagnostics.check()
  })
}

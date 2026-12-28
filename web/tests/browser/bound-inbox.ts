import assert from 'node:assert/strict'
import { once } from 'node:events'
import type { Route } from 'playwright'
import { costReport } from './run-cost.ts'
import { checkKeyboardFocus } from './page.ts'
import { appearance, checkRecheck, csrf, journey, origin, root, session } from './run-list.ts'
import { events, saved } from './run-result.ts'
import { checkSessionReturn } from './session-run.ts'

const sha = '1234567890abcdef'.repeat(4)
const base = 'abcdef0123'.repeat(4)
const revision = '2'.repeat(64)
const target = {
  repo: 'analytics/orders', branch: 'fix/order-matching', base_commit: base, commit: sha,
  changed_paths: ['queries/orders.sql', 'tests/expected-orders.csv'], diff_stat: '2 files changed, 12 insertions(+), 3 deletions(-)',
  pushed_by: { provider_instance: 'github.com', kind: 'app', stable_id: '29483', display_name: 'Kora CI' },
  compare_url: 'https://github.com/analytics/orders/compare/' + base + '...' + sha,
  commit_url: 'https://github.com/analytics/orders/commit/' + sha,
}
const entry = {
  version: 2, id: saved.attempt_id.slice(4), run_id: saved.run_id, graph_version_id: saved.graph_version_id,
  step: 'review_orders', channel: 'engineering', status: 'pending', deadline: null,
  context_artifact_version_id: null, bound_commit_sha: sha, bound_digests: { row_counts: 'a'.repeat(64) },
  observed_head_sha: null, target_ref: target, form: { question: 'Approve the change to order matching?' },
  cost_digest: null, error: null,
}
const moved = { ...entry, target_ref: null, status: 'invalidated', observed_head_sha: base,
  error: { error_class: 'candidate_moved', reason: 'candidate_moved' } }
const missing = { ...entry, target_ref: { ...target, branch: 'fix/' + 'a'.repeat(512) }, status: 'invalidated',
  error: { error_class: 'artifact_invalid', reason: 'vcs_ref_missing' } }
const queue = origin + root + 'inbox/bound'
const detail = queue + '/' + entry.id
const respond = detail + '/respond'
const historyName = 'Open run history (new tab)'
const stale = { status: 409, headers: { 'X-Request-ID': 'req_stale' }, json: { error: {
  code: 'API006', message: 'private detail', location: null, details: {}, retryable: false, request_id: 'req_' + csrf,
} } }

function queueItems(status: string | null) {
  switch (status) {
    case 'approved': return [{ ...entry, status, observed_head_sha: sha }]
    case 'rejected': return [{ ...entry, status, observed_head_sha: base,
      target_ref: { ...target, branch: 'fix/\u202eorders' } }]
    case 'all': return [missing]
    case 'pending': return [entry]
    case 'invalidated': return [moved]
    default: return []
  }
}

async function localRepairChecks(output: string) {
  await journey('enabled', async (page, diagnostics) => {
    const path = 'tests/test_checkout.py'
    const local = { ...target, changed_paths: [path], branch: 'kora/review/' + entry.run_id.slice(4),
      diff_stat: '1 file changed, 1 insertion(+), 1 deletion(-)',
      pushed_by: { provider_instance: 'kora-local', kind: 'local_service', stable_id: 'kora-local-candidate', display_name: 'Kora' } }
    const form = {
      kind: 'local_repair', question: 'Review the change to test_order_ready_banner?',
      diff: ['diff --git a/' + path + ' b/' + path, '--- a/' + path, '+++ b/' + path, '@@ -1,3 +1,3 @@',
        ' def test_order_ready_banner(order):', '-    time.sleep(2)', '+    order.wait_for_update(timeout=4)',
        '     assert order.banner == "ready"', ''].join('\n'),
      baseline: 'e2e-checkout\nAssertionError: expected ready, got pending',
      verification: 'Ready at 3 s\nMissing update timed out at 4 s',
    }
    const repair = { ...entry, target_ref: local, form }
    let item: object = repair
    let version = revision
    let reads = 0
    await page.route(queue + '**', (route, request) => {
      assert.equal(request.method(), 'GET')
      if (request.url() !== detail) return route.fulfill({ json: { items: [repair], next_cursor: null } })
      reads++
      return route.fulfill({ json: { item, revision: version, cost: null } })
    })
    const toggle = page.getByText('Local repair diff and reports (untrusted)', { exact: true })
    const original = page.getByRole('region', { name: 'Request form' })
    const diff = page.getByRole('region', { name: 'Proposed diff' })
    const baseline = page.getByRole('region', { name: 'Baseline report' })
    const verification = page.getByRole('region', { name: 'Verification report' })
    const refresh = page.getByRole('button', { name: 'Refresh', exact: true })

    await page.goto(session)
    await page.getByRole('button', { name: 'Commit reviews' }).click()
    await page.getByRole('button', { name: /review_orders/u }).click()
    await toggle.waitFor()

    assert.equal(await diff.isVisible(), false)
    assert.equal(await original.isVisible(), false)
    assert(await page.getByText('Prepared by', { exact: true }).isVisible())
    assert.equal(await page.getByText('Pushed by', { exact: true }).count(), 0)
    assert.equal(await page.getByRole('link', { name: /GitHub/u }).count(), 0)

    await toggle.press('Enter')
    await appearance(page, output, 'bound-repair')

    assert.equal(await diff.textContent(), form.diff)
    assert.equal(await diff.locator('[data-change="Removed"]').textContent(), '-    time.sleep(2)\n')
    assert.equal(await diff.locator('[data-change="Added"]').textContent(), '+    order.wait_for_update(timeout=4)\n')
    assert.equal(await baseline.textContent(), form.baseline)
    assert.equal(await verification.textContent(), form.verification)
    assert.equal(await page.getByRole('region', { name: 'Review question' }).textContent(), form.question)
    assert(await page.getByText(entry.bound_digests.row_counts).isVisible())
    assert(await diff.evaluate(el => el.scrollWidth > el.clientWidth && getComputedStyle(el).overflowX === 'auto'))

    await page.getByText('Request form (untrusted JSON)').press('Enter')

    assert.equal(await original.textContent(), JSON.stringify(form, null, 2))
    assert.equal(reads, 1)

    await diff.focus()
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await diff.waitFor()

    assert(await diff.evaluate(el => el === document.activeElement))
    assert(await original.isVisible())

    const text = '</pre><button>Publish</button> [link](https://example.org)\u202e\r\t' + 'x'.repeat(1024)
    const escaped = text.replace('\u202e\r', '\\u202e\\u000d')
    item = { ...repair, form: { ...form, diff: form.diff + '+' + text, baseline: text, verification: text, question: text } }
    version = '3'.repeat(64)

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.getByRole('heading', { name: /Review commit/u }).waitFor()

    assert.equal(await diff.isVisible(), false)
    assert.equal(await original.isVisible(), false)

    await toggle.press('Enter')

    assert.equal(await diff.textContent(), form.diff + '+' + escaped)
    assert.equal(await baseline.textContent(), escaped)
    assert.equal(await verification.textContent(), escaped)
    assert.equal(await page.getByRole('region', { name: 'Review question' }).textContent(), escaped)
    assert.equal(await page.locator('.bound-repair :is(button, a)').count(), 0)
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    assert(await baseline.evaluate(el => el.scrollWidth <= el.clientWidth))

    const destination = { mode: 'github', owner: 'shop', repository: 'checkout', base_branch: 'release/main',
      repository_id: '9223372036854775807', app_id: '456', installation_id: '789', bot_account_id: '1099' }
    const request = { binding_id: entry.id, owner_id: entry.id, repository_id: destination.repository_id,
      issue_id: '51', issue_number: '17', sender_id: '41', run_id: '61', attempt: '2' }
    const panel = page.getByRole('region', { name: 'Publication destination' })
    for (const [mode, label, message] of [
      ['simulation', 'Approve simulation', 'No code goes to GitHub.'],
      ['github', 'Approve draft PR', 'Kora will not merge it.'],
    ] as const) {
      item = { ...repair, form: { ...form, request, destination: { ...destination, mode } } }
      version = (mode === 'github' ? '5' : '4').repeat(64)

      await refresh.press('Enter')
      await page.getByRole('button', { name: label, exact: true }).waitFor()
      await panel.getByText(message, { exact: false }).waitFor()

      assert(await page.getByText('#17 · kora-fix', { exact: true }).isVisible())
      assert(await page.getByText('GitHub user ID 41', { exact: true }).isVisible())
      assert(await page.getByText('Run 61 · attempt 2', { exact: true }).isVisible())
      assert(await panel.getByText('shop/checkout').isVisible())
      assert(await panel.getByText('release/main').isVisible())
      assert(await panel.getByText(destination.repository_id, { exact: true }).isVisible())
      assert.equal(await panel.getByRole('link').count(), 0)
      assert.equal(await page.getByRole('button', { name: 'Approve commit' }).count(), 0)
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    }

    for (const other of [
      { ...repair, form: { ...form, destination, request: { ...request, repository_id: '2' } } },
      { ...repair, form: { ...form, request: { ...request, issue_number: '17\u202e' } } },
      { ...repair, form: { ...form, request: { ...request, run_id: '9223372036854775808' } } },
      { ...repair, form: { ...form, destination: { ...destination, app_id: '9223372036854775808' } } },
      { ...repair, form: { ...form, destination: { ...destination, app_id: 456 } } },
      { ...repair, form: { ...form, destination: { ...destination, mode: 'other' } } },
      { ...repair, form: { ...form, destination: { ...destination, url: 'https://example.org' } } },
      { ...repair, target_ref: target }, { ...repair, target_ref: null },
      { ...repair, form: { ...form, kind: 'other' } },
      { ...repair, form: { ...form, approved: true } },
      { ...repair, form: { kind: form.kind, diff: form.diff, baseline: form.baseline, verification: form.verification } },
      ...['question', 'diff', 'baseline', 'verification'].map(key => ({ ...repair, form: { ...form, [key]: null } })),
    ]) {
      item = other

      await refresh.press('Enter')
      await original.waitFor()

      assert.equal(await toggle.count(), 0)
      assert.equal(await panel.count(), 0)
      if (other.form.kind === 'local_repair') assert.equal(await page.locator('.bound-approve').count(), 0)
      assert.equal(await original.textContent(), JSON.stringify(other.form, null, 2).replace('\u202e', '\\u202e'))
    }
    diagnostics.check()
  })
}

export async function boundInboxChecks(output: string) {
  await localRepairChecks(output)
  await journey('enabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const review = button('Commit reviews')
    const submit = button('Approve commit')
    const feedback = page.getByRole('textbox', { name: /Feedback/u })
    const row = page.getByRole('button', { name: /review_orders/u })
    const history = page.getByRole('link', { name: historyName })
    const posts: unknown[] = []
    const hold = new AbortController()
    let current: object = entry
    let mode = 'normal'
    const read = (route: Route) => route.fulfill({ json: { item: current, revision, cost: null } })
    let send = (route: Route) => { current = moved; return route.fulfill(stale) }
    await page.route(queue + '**', async (route, request) => {
      assert.equal(await request.headerValue('authorization'), null)
      if (request.url() === respond) {
        assert.equal(request.method(), 'POST')
        assert.equal(await request.headerValue('origin'), origin)
        assert.equal(await request.headerValue('content-type'), 'application/json')
        assert.equal(await request.headerValue('x-csrf-token'), csrf)
        posts.push(request.postDataJSON())
        await send(route)
        return
      }
      assert.equal(request.method(), 'GET')
      if (request.url() === detail) {
        if (mode === 'held') await once(hold.signal, 'abort')
        if (mode === 'denied' || mode === 'expired') {
          await route.fulfill({ status: mode === 'denied' ? 403 : 401, body: 'private detail' })
        } else await read(route)
      } else {
        const status = new URL(request.url()).searchParams.get('status')
        const items = queueItems(status)
        await route.fulfill({ json: { items, next_cursor: null } })
      }
    })

    await page.goto(session)
    await review.waitFor()

    assert.equal(await button('Inbox').count(), 0)

    await review.press('Enter')
    await row.waitFor()

    assert(await row.getByText(target.repo, { exact: true }).isVisible())
    assert(await row.getByText(target.branch, { exact: true }).isVisible())
    assert(await row.getByText(sha, { exact: true }).isVisible())
    assert(await row.getByText('No head observation recorded').isVisible())
    await appearance(page, output, 'bound-queue')

    await row.press('Enter')
    await submit.waitFor()

    assert(await page.getByRole('heading', { name: /Review commit/u }).evaluate(el => el === document.activeElement))
    assert.equal(await page.getByRole('link', { name: /Compare/u }).getAttribute('href'), target.compare_url)
    assert.equal(await page.getByRole('link', { name: /Compare/u }).getAttribute('rel'), 'noreferrer noopener')
    assert.equal(await page.getByRole('region', { name: 'Changed paths' }).innerText(), target.changed_paths.join('\n'))
    assert(await page.getByText(entry.bound_digests.row_counts).isVisible())
    assert(await history.isVisible())

    await appearance(page, output, 'bound-review')
    await checkRecheck(page, submit, button('Refresh'), page.getByRole('region', { name: 'Changed paths' }))

    const paths = Array.from({ length: 40 }, (_, index) => 'queries/report-' + String(index) + '.sql')
    current = { ...entry, target_ref: { ...target, changed_paths: paths } }
    await button('Refresh').press('Enter')
    await page.getByText('Changed paths (40)').press('Enter')
    const expand = button('Expand full JSON')
    const collapse = button('Collapse JSON')

    await expand.press('Enter')
    await checkKeyboardFocus(collapse)
    await checkRecheck(page, submit, button('Refresh'), collapse)

    assert.equal(await collapse.getAttribute('aria-expanded'), 'true')
    assert.equal(await page.getByRole('region', { name: 'Changed paths' }).innerText(), paths.join('\n'))

    await collapse.press('Enter')
    await checkKeyboardFocus(expand)
    await checkRecheck(page, submit, button('Refresh'), expand)

    assert.equal(await expand.getAttribute('aria-expanded'), 'false')

    await expand.focus()
    current = entry

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.getByText('Changed paths (2)').waitFor()
    await expand.waitFor({ state: 'detached' })

    assert(await page.getByRole('region', { name: 'Changed paths' }).evaluate(el => el === document.activeElement))

    await feedback.fill('Checked the report')
    const offset = await page.evaluate(() => scrollY)
    const focus = async () => {
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    }

    await focus()
    await feedback.waitFor()

    assert.equal(await feedback.inputValue(), 'Checked the report')
    assert(await feedback.evaluate(el => el === document.activeElement))
    assert.equal(await page.evaluate(() => scrollY), offset)

    current = { ...entry, target_ref: { ...target, branch: 'another', compare_url: 'https://example.org/' } }

    await focus()
    await page.getByText('another', { exact: true }).waitFor()

    assert.equal(await feedback.inputValue(), '')
    assert.equal(await page.getByRole('link', { name: /Compare/u }).count(), 0)

    await feedback.fill('Reviewed replacement')

    await submit.evaluate(el => { (el as HTMLButtonElement).click(); (el as HTMLButtonElement).click() })
    await page.getByText(/candidate head moved/u).waitFor()

    assert.deepEqual(posts, [{ revision, decision: 'approve', comments: 'Reviewed replacement' }])
    assert(await page.getByText(sha, { exact: true }).isVisible())
    assert(await page.getByText(base, { exact: true }).isVisible())
    assert(await page.getByText('Request req_stale').isVisible())
    assert(await page.getByText('API006').isVisible())
    assert.equal(await history.getAttribute('href'), '/console/runs/default/' + entry.run_id)
    assert.doesNotMatch(await page.locator('main').innerText(), /private detail|req_bbbbb/u)
    assert.equal(await submit.count(), 0)
    assert.equal(await feedback.count(), 0)

    await page.keyboard.press('Escape')
    await row.waitFor()

    assert(await row.evaluate(el => el === document.activeElement))

    for (const status of ['Approved', 'Rejected', 'Expired', 'Invalidated', 'All', 'Pending']) {
      await button(status).press('Enter')
      await page.getByRole('button', { name: status, pressed: true, exact: true }).waitFor()

      if (status === 'Approved') assert(await row.getByText('Last observed head matched').isVisible())
      if (status === 'Rejected') {
        assert(await row.getByText('Last observed head differs').isVisible())
        assert(await row.getByText('fix/\\u202eorders', { exact: true }).isVisible())
      }
      if (status === 'Invalidated') {
        assert(await row.getByText('Candidate moved').isVisible())
        assert(await row.getByText('Repository and branch unavailable').isVisible())
      }
      if (status === 'All') {
        assert(await row.getByText('Candidate reference missing').isVisible())
        assert(await row.getByText('Open review for the full repository and branch').isVisible())
        assert.equal(await row.getByText(missing.target_ref.branch).count(), 0)
      }
    }

    for (const replacement of [
      { ...entry, id: '0'.repeat(26) },
      { ...entry, run_id: 'run_' + '0'.repeat(26) },
      { ...entry, graph_version_id: 'gv_' + '0'.repeat(26) },
      { ...entry, bound_digests: Object.fromEntries(Array.from({ length: 33 }, (_, i) => ['gate_' + String(i), sha])) },
      { ...entry, target_ref: { ...target, changed_paths: ['orders.sql', 'orders.sql'] } },
      { ...entry, form: { question: 'x'.repeat(16384) } },
      { ...entry, bound_commit_sha: base, target_ref: { ...target, commit: base } },
    ]) {
      current = replacement

      await row.press('Enter')
      await page.getByText(/response was invalid/u).waitFor()

      assert.equal(await history.count(), 0)
      assert.equal(await submit.count(), 0)
      assert.equal(await button('Reject').count(), 0)

      await button('Back to queue').press('Enter')
    }

    current = { ...entry, target_ref: null, bound_digests: {} }

    await row.press('Enter')
    await page.getByText('No evidence digests supplied.').waitFor()

    assert.equal(await submit.count(), 0)

    current = entry

    await button('Refresh').click()
    await page.setViewportSize({ width: 1280, height: 900 })
    await feedback.fill('Private draft')
    const opened = page.context().waitForEvent('page')

    await history.click()
    const run = await opened
    await run.getByRole('button', { name: 'Show external actions' }).waitFor()

    assert.equal(run.url(), origin + '/console/runs/default/' + entry.run_id)
    await run.close()

    mode = 'held'
    const request = page.waitForRequest(detail)

    await focus()
    const held = await request

    assert.equal(await feedback.count(), 0)
    assert.equal(await history.count(), 0)

    mode = 'denied'
    const cancelled = page.waitForEvent('requestfailed', { predicate: req => req === held })

    await focus()
    await page.getByText(/require Viewer/u).waitFor()
    hold.abort()

    assert.equal((await cancelled).failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await page.getByText(sha).count(), 0)
    assert.equal(await history.count(), 0)
    assert(await button('Sign out').isVisible())

    mode = 'normal'

    await button('Refresh').press('Enter')
    await feedback.waitFor()

    assert.equal(await feedback.inputValue(), '')

    send = route => {
      current = { ...entry, status: 'rejected', observed_head_sha: sha, target_ref: null }
      return route.fulfill({ json: { id: entry.id, status: 'rejected', decision: 'reject',
        node_status: 'failed', bound_commit_sha: sha, observed_head_sha: sha } })
    }

    await button('Reject').press('Enter')
    await page.getByText('Commit rejected. The step failed.').waitFor()

    assert.deepEqual(posts.at(-1), { revision, decision: 'reject', comments: '' })
    assert.equal(posts.length, 2)
    assert.equal(await submit.count(), 0)

    current = { ...entry, deadline: '2001-01-01T00:00:00.000000Z' }

    await button('Refresh').press('Enter')
    await page.getByText(/deadline has passed/u).waitFor()

    assert.equal(await submit.count(), 0)

    current = entry

    await button('Refresh').press('Enter')
    await feedback.fill('Do not reuse')
    current = { ...entry, target_ref: { ...target, branch: 'changed-again' } }

    await submit.press('Enter')
    await page.getByText(/No decision was sent/u).waitFor()

    assert.equal(posts.length, 2)
    assert.equal(await submit.count(), 0)

    await button('Refresh').click()
    await feedback.waitFor()

    assert.equal(await feedback.inputValue(), '')

    send = route => route.fulfill({ json: { id: entry.id, status: 'approved', decision: 'approve',
      node_status: 'succeeded', bound_commit_sha: sha, observed_head_sha: base } })

    await submit.press('Enter')
    await page.getByText(/Delivery is uncertain/u).waitFor()

    assert.equal(await submit.count(), 0)
    assert.equal(posts.length, 3)

    await button('Refresh').click()
    send = route => {
      current = { ...entry, status: 'approved', observed_head_sha: sha, target_ref: null }
      return route.fulfill({ json: { id: entry.id, status: 'approved', decision: 'approve',
        node_status: 'succeeded', bound_commit_sha: sha, observed_head_sha: sha } })
    }

    await submit.press('Enter')
    await page.getByText(/Commit approved/u).waitFor()

    assert.equal(posts.length, 4)
    assert.equal(await submit.count(), 0)
    assert.equal(await history.getAttribute('href'), '/console/runs/default/' + entry.run_id)

    mode = 'expired'

    await focus()
    await page.getByText('Sign in to view your account.').waitFor()

    assert.equal(await page.locator('[data-personal]').count(), 0)
    assert.deepEqual(diagnostics.events.filter(e => e.kind === 'http').map(e => e.detail), ['409', '403', '401'])
    assert(diagnostics.events.every(e => e.kind === 'http' || e.kind === 'console'
      || (e.kind === 'requestfailed' && e.detail === 'net::ERR_ABORTED')))
  })

  await journey('enabled', async (page, diagnostics) => {
    const item = { ...entry, cost_digest: 'a'.repeat(64) }
    const priced = costReport(saved.run_id, saved.attempt_id, 'att_' + '3'.repeat(26)).nodes[0].attempts[0]?.cost
    assert(priced)
    const feedback = page.getByRole('textbox', { name: /Feedback/u })
    const approve = page.getByRole('button', { name: 'Approve commit' })
    let amount = '0.25'
    let count = '12'
    let decisions = 0
    await page.route(queue + '**', async (route, request) => {
      if (request.url() === respond) {
        decisions++
        return route.fulfill({ json: { id: item.id, status: 'approved', decision: 'approve',
          node_status: 'succeeded', bound_commit_sha: sha, observed_head_sha: sha } })
      }
      if (request.url() !== detail) return route.fulfill({ json: { items: [item], next_cursor: null } })
      const prices = { known_usd_estimate: amount, usd_estimate: amount }
      const cost = { ...priced, ...prices, models: [{ ...priced.models[0], ...prices }] }
      const body = JSON.stringify({ item: { ...item, form: { count: 'COUNT' } }, cost, revision }).replace('"COUNT"', count)
      return route.fulfill({ contentType: 'application/json', body })
    })
    await page.goto(session)
    await page.getByRole('button', { name: 'Commit reviews' }).click()
    await page.getByRole('button', { name: /review_orders/u }).click()
    await feedback.fill('Only for the original price')
    amount = '0.75'

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.getByText(/Estimated cost \$0\.75/u).waitFor()

    const retained = await feedback.inputValue()

    count = '9007199254740992'
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.getByRole('heading', { name: 'Original review JSON' }).waitFor()
    await feedback.fill('Only for the original count')
    count = '9007199254740993'

    await approve.click()
    await page.getByText(/No decision was sent/u).waitFor()

    assert.deepEqual({ retained, decisions }, { retained: '', decisions: 0 })
    assert.equal(await approve.count(), 0)
    diagnostics.check()
  })

  await journey('enabled', async (page, diagnostics) => {
    const history = events(saved.run_id, false)
    const wait = { node_instance_id: 'node_' + '1'.repeat(26), attempt_id: null }
    const items = [{ ...history.items[0], ...wait, kind: 'approval.requested' }, { ...history.items[1], ...wait }]
    const context = page.context()
    const team = origin + '/console/api/v1/namespaces/orders/'
    const reviews = team + 'inbox/bound'
    const commit = '7'.repeat(40)
    const item = { ...entry, bound_commit_sha: commit, target_ref: { ...target, commit } }
    const link = page.getByRole('link', { name: historyName })
    const feedback = page.getByRole('textbox', { name: /Feedback/u })
    await context.route(origin + '/api/v1/auth/current-session**', route => route.fulfill({
      headers: { 'X-Kora-Inbox': 'orders' }, json: { owner: 'operator', approve: false, platform: false,
        items: [{ name: 'orders', transcripts: true }], next_cursor: null, observed_at: history.observed_at },
    }))
    await context.route(team + 'runs/' + saved.run_id + '/events**', route => route.fulfill({ json: { ...history, items } }))
    await page.route(reviews + '?**', route => route.fulfill({ json: { items: [item], next_cursor: null } }))
    await page.route(reviews + '/' + item.id, route => route.fulfill({ json: { item, revision, cost: null } }))
    await page.setViewportSize({ width: 375, height: 760 })
    await page.goto(session)
    await page.getByRole('button', { name: 'Commit reviews' }).click()
    await page.getByRole('button', { name: /review_orders/u }).click()
    await feedback.fill('Review pending')

    for (let i = 0; i < 3; i++) await page.keyboard.press('Shift+Tab')

    await checkKeyboardFocus(link)
    assert.equal(await link.getAttribute('target'), '_blank')
    assert.equal(await link.getAttribute('rel'), 'noreferrer noopener')

    const opened = context.waitForEvent('page')
    await page.keyboard.press('Enter')
    const run = await opened
    await run.getByText(/Inbox or Commit reviews/u).waitFor()

    assert.equal(run.url(), origin + '/console/runs/orders/' + entry.run_id)
    assert(await run.evaluate(() => !window.opener && !document.referrer))
    assert(await run.getByRole('button', { name: 'Show external actions' }).isVisible())
    assert.equal(await run.getByRole('button', { name: 'Review in Inbox' }).count(), 0)

    const other = { node_instance_id: 'node_' + '2'.repeat(26), attempt_id: null }
    items.push({ ...history.items[0], ...other, kind: 'approval.requested', id: 'event_' + '0'.repeat(25) + '2' },
      { ...history.items[1], ...other, kind: 'node.waiting', id: 'event_' + '0'.repeat(25) + '1' })

    await run.reload()
    await run.getByText(/Inbox or Commit reviews/u).waitFor()

    assert.equal(await run.getByText('Waiting for review', { exact: true }).count(), 2)
    assert.equal(await run.getByRole('button', { name: 'Review in Inbox' }).count(), 0)

    await run.close()
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await link.waitFor()

    assert.equal(page.url(), session)
    assert.equal(await feedback.inputValue(), 'Review pending')
    await checkKeyboardFocus(link)

    await page.getByRole('button', { name: 'Back to queue' }).press('Enter')
    await page.getByRole('button', { name: /review_orders/u }).waitFor()
    await page.getByRole('button', { name: 'Inbox', exact: true }).waitFor()
    await page.route(origin + '/api/v1/auth/current-session**', route => route.fulfill({
      json: { owner: 'operator', approve: false, platform: false,
        items: [], next_cursor: null, observed_at: history.observed_at },
    }))

    await checkSessionReturn(page, async () => {
      await page.getByRole('button', { name: 'Switch namespace,' }).press('Enter')
      await page.getByText('No namespaces available.').waitFor()
    })

    assert.equal(await page.getByRole('button', { name: 'Commit reviews' }).count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Inbox', exact: true }).count(), 0)
    diagnostics.check()
  })
}

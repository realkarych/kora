import assert from 'node:assert/strict'
import { once } from 'node:events'
import { checkKeyboardFocus, checkNativeSelect } from './page.ts'
import { appearance, csrf, journey, origin, root, session } from './run-list.ts'
import { saved } from './run-result.ts'

const created = '2026-12-16T09:00:00.123456Z'
const account = { owner: 'reader', approve: false, platform: false, observed_at: created,
  next_cursor: null, items: [{ name: 'default', transcripts: false }] }
const item = {
  item_id: '1'.repeat(26), run_id: saved.run_id, node_instance_id: 'node_' + '2'.repeat(26), step: 'publish',
  kind: 'github_issue', title: 'Review the weekly report', summary: 'The report covers four changes to the checkout flow.',
  destination: 'github_issue:project', external_url: 'https://github.com/example/project/issues/42', external_id: '42',
  publication_status: 'published', notification_status: 'requested', notification_detail: null,
  status: 'unread', created_at: created, acknowledged_at: null,
}
const read = { ...item, status: 'read', acknowledged_at: created, notification_status: 'delivered', notification_detail: '📬' }
const failed = { ...read, item_id: '3'.repeat(26), title: 'Build summary', summary: '<img src=x> is plain text.',
  external_url: 'javascript:alert(1)', notification_status: 'failed',
  notification_detail: 'GitHub did not confirm the comment. Publication remains confirmed.' }
const reusedDraft = {
  ...read, item_id: '4'.repeat(26), kind: 'github', title: 'GitHub draft #17',
  summary: 'Head commit ' + 'a'.repeat(40), destination: 'github:project',
  external_url: 'https://github.com/example/project/pull/17', external_id: '17',
  publication_status: 'reused', notification_status: 'none', notification_detail: null,
}
const reconciledIssue = {
  ...read, item_id: '5'.repeat(26), title: 'Reconciled issue', summary: 'Recovered after lost response.',
  external_url: 'https://github.com/example/project/issues/43', external_id: '43',
  publication_status: 'reconciled', notification_status: 'pending',
  notification_detail: 'GitHub mention comment queued.',
}
const endpoint = origin + root + 'personal-inbox'
const acknowledgement = endpoint + '/' + item.item_id + '/ack'

export async function personalInboxChecks(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const release = new AbortController()
    const hold = once(release.signal, 'abort')
    let acknowledged = false
    let available = true
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const status = page.getByRole('combobox', { name: 'Status' })
    const heading = page.getByRole('heading', { name: item.title })
    const requests: string[] = []
    await page.route(origin + '/api/v1/auth/current-session**', route => route.fulfill({
      headers: available ? { 'X-Kora-Personal-Inbox': 'default' } : {}, json: account,
    }))
    await page.route(endpoint + '?**', async (route, request) => {
      const params = new URL(request.url()).searchParams
      assert.equal(request.method(), 'GET')
      assert.equal(await request.headerValue('x-csrf-token'), null)
      assert.equal(params.get('limit'), '50')
      requests.push(params.toString())
      if (params.get('status') === 'unread') {
        await route.fulfill({ json: { items: acknowledged ? [] : [item], next_cursor: null } })
      } else if (params.get('status') === 'read') {
        await route.fulfill({ json: { items: [read, failed], next_cursor: null } })
      } else if (params.get('cursor') === 'next') {
        await route.fulfill({ json: { items: [failed, reusedDraft, reconciledIssue], next_cursor: null } })
      } else {
        await route.fulfill({ json: { items: [acknowledged ? read : item], next_cursor: 'next' } })
      }
    })
    await page.route(acknowledgement, async (route, request) => {
      assert.equal(request.method(), 'POST')
      assert.equal(await request.headerValue('content-type'), 'application/json')
      assert.equal(request.postData(), '{}')
      assert.equal(await request.headerValue('x-csrf-token'), csrf)
      assert.equal(await request.headerValue('origin'), origin)
      await hold
      acknowledged = true
      await route.fulfill({ json: read })
    })

    await page.goto(session)
    await button('Inbox').press('Enter')
    await heading.waitFor()
    await button('Load more').press('Enter')
    await page.getByText(failed.notification_detail).waitFor()

    assert.deepEqual(requests, ['status=all&limit=50', 'status=all&limit=50&cursor=next'])
    assert(await page.getByText(item.summary).isVisible())
    assert(await page.getByText('Comment requested', { exact: true }).isVisible())
    assert(await page.getByText('Comment unconfirmed', { exact: true }).isVisible())
    assert(await page.getByText('Comment pending', { exact: true }).isVisible())
    assert.equal(await page.getByText('Published', { exact: true }).count(), 2)
    assert.equal(await page.getByText('Reused existing', { exact: true }).count(), 1)
    assert.equal(await page.getByText('Reconciled', { exact: true }).count(), 1)
    assert.equal(await page.locator('.personal-outcomes .run-state[data-shape="unknown"]').count(), 0)
    assert.equal(await page.locator('.personal-outcomes .run-state[data-shape="success"]').count(), 4)
    const draftRow = page.locator('.personal-inbox li', { has: page.getByRole('heading', { name: reusedDraft.title, exact: true }) })
    assert.equal(await draftRow.count(), 1)
    assert.equal(await draftRow.locator('.personal-outcomes .run-state').count(), 1)
    assert.equal(await draftRow.locator('.personal-detail').count(), 0)
    assert.equal(await page.getByText(/GitHub notification/iu).count(), 0)
    assert.equal(await page.getByText(/No GitHub notification/iu).count(), 0)
    assert.equal(await page.locator('.personal-inbox img').count(), 0)
    assert.equal(await page.locator('.personal-inbox a').count(), 3)
    assert.equal(await page.locator('.personal-full-summary').count(), 0)
    const link = page.getByRole('link', { name: /github.com/u }).first()
    assert.equal(await link.getAttribute('href'), item.external_url)
    assert.equal(await link.getAttribute('target'), '_blank')
    assert.equal(await link.getAttribute('rel'), 'noopener noreferrer')
    assert.equal(await link.getAttribute('referrerpolicy'), 'no-referrer')
    assert.deepEqual(
      await page.locator('.personal-inbox a bdi').allTextContents(),
      ['Issue #42 · github.com', 'PR #17 · github.com', 'Issue #43 · github.com'],
    )
    await checkKeyboardFocus(page.getByRole('heading', { name: failed.title }))
    await appearance(page, output, 'personal-inbox')
    await checkNativeSelect(status, 44)
    const previousViewport = page.viewportSize()
    await page.setViewportSize({ width: 375, height: 812 })
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)
    assert.equal(overflow, false)
    assert(await page.getByText('Comment unconfirmed', { exact: true }).isVisible())
    if (previousViewport) await page.setViewportSize(previousViewport)

    const posted = page.waitForRequest(acknowledgement)

    await button('Mark read').press('Enter')
    await posted
    await button('Marking read…').waitFor()
    await page.evaluate(() => window.dispatchEvent(new Event('focus')))

    assert(await button('Marking read…').isVisible())
    assert(await button('Marking read…').isDisabled())
    assert(await button('Runs').isDisabled())
    assert(await status.isDisabled())

    release.abort()
    await page.getByText('Comment confirmed', { exact: true }).waitFor()

    assert.equal(requests.length, 2)
    assert(await page.getByText('GitHub confirmed the mention comment. Recipient delivery is unknown.').isVisible())
    assert(await page.getByText('📬', { exact: true }).isVisible())
    assert.equal(await page.getByText(/notification delivered/iu).count(), 0)
    assert(await status.isEnabled())
    assert(await button('Runs').isEnabled())
    assert.equal(await button('Mark read').count(), 0)
    assert.equal(await page.getByText('Read', { exact: true }).filter({ visible: true }).count(), 4)

    await status.selectOption('unread')
    await page.getByText('No unread items.').waitFor()
    await status.selectOption('read')
    await heading.waitFor()

    assert.deepEqual(requests.slice(-2), ['status=unread&limit=50', 'status=read&limit=50'])
    assert(await page.getByText(failed.title).isVisible())

    await button('Open run').first().press('Enter')
    await page.waitForURL(origin + '/console/runs/default/' + saved.run_id)
    await page.getByRole('navigation').getByRole('button', { name: 'Inbox' }).press('Enter')
    await heading.waitFor()
    available = false
    const hidden = await heading.evaluate(element => {
      window.dispatchEvent(new Event('focus'))
      return !element.isConnected
    })
    await page.getByText('Inbox is unavailable in this namespace.').waitFor()

    assert(hidden)
    assert.equal(await heading.count(), 0)
    diagnostics.check()
  }, true)

  await journey('disabled', async (page, diagnostics) => {
    const control = (name: string) => page.getByRole('button', { name, exact: true })
    const status = page.getByRole('combobox', { name: 'Status' })
    const title = page.getByRole('heading', { name: item.title })
    let denied = false
    let attempts = 0
    await page.route(origin + '/api/v1/auth/current-session**', route => route.fulfill({
      headers: { 'X-Kora-Personal-Inbox': 'default' }, json: account,
    }))
    await page.route(origin + root + 'runs?limit=50', route => route.fulfill({
      json: { items: [], observed_at: created, next_cursor: null },
    }))
    await page.route(endpoint + '?**', route => route.fulfill(denied ? { status: 401, body: 'private' }
      : { json: { items: [item], next_cursor: null } }))
    await page.route(acknowledgement, route => {
      attempts++
      return route.fulfill(attempts === 1 ? { json: { ...read, item_id: failed.item_id } }
        : attempts === 2 ? { json: read } : { status: 403, body: 'private' })
    })

    await page.goto(session)
    await control('Runs').press('Enter')
    await control('Inbox').press('Enter')
    await title.waitFor()
    await status.selectOption('unread')
    await control('Mark read').press('Enter')
    await page.getByRole('alert').waitFor()

    assert(await title.isVisible())
    assert(await page.getByText('CLT003').isVisible())

    await control('Refresh Inbox').press('Enter')
    await control('Mark read').press('Enter')
    await page.getByText('No unread items.').waitFor()

    assert.equal(await title.count(), 0)
    assert.equal(await status.inputValue(), 'unread')

    await status.selectOption('all')
    await control('Mark read').press('Enter')
    await page.getByText('You no longer have access to this inbox.').waitFor()

    assert.equal(await title.count(), 0)
    assert.equal(await page.getByText('private').count(), 0)

    denied = true
    await control('Refresh Inbox').press('Enter')
    await page.getByText('Sign in to view your account.').waitFor()

    assert.equal(await page.locator('.personal-inbox').count(), 0)
    assert.deepEqual(diagnostics.events.filter(event => event.kind !== 'requestfailed').map(event => event.kind),
      ['http', 'console', 'http', 'console'])
    assert(diagnostics.events.filter(event => event.kind === 'requestfailed').every(event => event.detail === 'net::ERR_ABORTED'))
    assert.deepEqual(diagnostics.events.filter(event => event.kind === 'http').map(event => event.detail), ['403', '401'])
  }, true)

  await journey('disabled', async (page, diagnostics) => {
    const heading = page.getByRole('heading', { name: item.title })
    let personal = false
    let checks = 0
    let lists = 0
    await page.route(origin + '/api/v1/auth/current-session**', route => {
      checks++
      return route.fulfill(personal
        ? { headers: { 'X-Kora-Personal-Inbox': 'default' }, json: account }
        : { headers: { 'X-Kora-Inbox': 'default' }, json: { ...account, items: [{ name: 'default', transcripts: true }] } })
    })
    await page.route(endpoint + '?**', route => {
      lists++
      return route.fulfill({ json: { items: [lists === 1 ? item : read], next_cursor: null } })
    })
    await page.goto(session)
    const inbox = page.getByRole('button', { name: 'Inbox' })
    await inbox.waitFor()
    personal = true

    await inbox.press('Enter')
    const hidden = await heading.evaluate(element => {
      window.dispatchEvent(new Event('focus'))
      return !element.isConnected
    })
    await page.getByText('Comment confirmed', { exact: true }).waitFor()

    assert(hidden)
    assert.equal(checks, 3)
    assert.equal(lists, 2)
    assert(await page.getByRole('button', { name: 'Refresh Inbox' }).isEnabled())
    diagnostics.check()

    const status = page.getByRole('combobox', { name: 'Status' })
    const unread = endpoint + '?status=unread&limit=50'
    const release = new AbortController()
    const hold = once(release.signal, 'abort')
    await page.route(unread, async route => {
      await hold
      await route.fulfill({ json: { items: [item], next_cursor: null } })
    })
    const loading = page.waitForRequest(unread)

    await status.selectOption('unread')
    const held = await loading
    const cancelled = page.waitForEvent('requestfailed', request => request === held)
    await status.selectOption('read')
    await heading.waitFor()
    release.abort()

    assert.equal((await cancelled).failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await status.inputValue(), 'read')
    assert(await page.getByText('Comment confirmed', { exact: true }).isVisible())
    assert(await page.getByRole('button', { name: 'Refresh Inbox' }).isEnabled())
    assert.deepEqual(diagnostics.events, [{ kind: 'requestfailed', detail: 'net::ERR_ABORTED' }])
  }, true)

  await journey('disabled', async (page, diagnostics) => {
    await page.route(origin + '/api/v1/auth/current-session**', (route, request) =>
      route.fulfill(new URL(request.url()).searchParams.get('cursor') === 'later' ? {
        headers: { 'X-Kora-Personal-Inbox': 'default', 'X-Kora-Inbox': 'default' },
        json: { ...account, items: [{ name: 'default', transcripts: true }] },
      } : { json: { ...account, items: [{ name: 'another', transcripts: true }], next_cursor: 'later' } }))
    await page.route(origin + root + 'inbox', route => route.fulfill({ json: { items: [], next_cursor: null } }))

    await page.goto(session)
    await page.getByRole('button', { name: 'Next page' }).press('Enter')
    await page.getByRole('button', { name: 'Inbox' }).press('Enter')
    await page.getByText('No pending questions on this page.').waitFor()

    assert.equal(await page.locator('.personal-inbox').count(), 0)
    diagnostics.check()
  })

  await journey('disabled', async (page, diagnostics) => {
    const firstLine = 'The loading indicator stays visible after the detail view opens for a request made on a slow connection.'
    const longSummary = [
      firstLine,
      '',
      '**Example**',
      '',
      'Show <img src=x> and [link](https://evil.test) as "plain" \\ text without rendering markup.',
      'Open the inbox, switch to unread messages, then open the first result and return to the list.',
      'After returning, the selected run stays visible and the loading indicator remains on the screen.',
      '',
      '**How to verify**',
      '',
      'Use a slow connection and navigate back to the results while the previous request is still in flight.',
      'Repeat with a short summary, a long summary and two messages that refer to the same run.',
      'Check the loading indicator disappears as soon as the selected entry and the list are both available.',
    ].join('\n')
    const boundary = '📬'.repeat(140)
    const singleLine = boundary + 'x'.repeat(81)
    assert(longSummary.length > 580)
    const longItem = {
      ...item, item_id: '6'.repeat(26), title: 'Loading indicator after opening details', summary: longSummary,
      external_url: 'https://github.com/example/project/issues/45', external_id: '45',
      notification_status: 'none', notification_detail: null,
    }
    const ambiguousItem = {
      ...read, item_id: '7'.repeat(26), title: 'Ambiguous GitHub URL', summary: 'Short plain note.',
      external_url: 'https://github.com/example/project/issues/44?tab=1#issuecomment-2', external_id: '44',
      notification_status: 'none', notification_detail: null,
    }
    const customHostItem = {
      ...read, item_id: '8'.repeat(26), title: 'Custom tracker link', summary: singleLine,
      external_url: 'https://tracker.example/org/repo/issues/99', external_id: '99',
      notification_status: 'none', notification_detail: null,
    }
    let listReads = 0
    await page.route(origin + '/api/v1/auth/current-session**', route => route.fulfill({
      headers: { 'X-Kora-Personal-Inbox': 'default' }, json: account,
    }))
    await page.route(endpoint + '?**', route => {
      listReads++
      const items = [longItem, ambiguousItem, customHostItem]
      if (listReads === 3) items.reverse()
      return route.fulfill({ json: { items, next_cursor: null } })
    })
    await page.setViewportSize({ width: 320, height: 568 })
    await page.goto(session)
    await page.getByRole('button', { name: 'Inbox', exact: true }).press('Enter')
    const longRow = page.locator('.personal-inbox li', { has: page.getByRole('heading', { name: longItem.title, exact: true }) })
    await longRow.waitFor()

    const disclosure = longRow.locator('details.personal-full-summary')
    const toggle = disclosure.locator('summary')
    assert.equal(await disclosure.getAttribute('open'), null)
    assert.equal(await page.locator('.personal-full-summary').count(), 2)
    assert.equal(await longRow.locator('.personal-summary > p bdi').textContent(), firstLine)
    const compact = page.locator('.personal-inbox li', { has: page.getByRole('heading', { name: customHostItem.title }) })
    assert.equal(await compact.locator('.personal-summary > p bdi').textContent(), boundary + '…')
    assert.equal(await compact.locator('details p bdi').textContent(), singleLine)
    assert.equal(await page.locator('.personal-inbox img').count(), 0)
    for (const [width, height] of [[320, 568], [375, 812]] as const) {
      await page.setViewportSize({ width, height })
      const outcomeBox = await longRow.locator('.personal-outcomes').boundingBox()
      const openRunBox = await longRow.getByRole('button', { name: 'Open run', exact: true }).boundingBox()
      assert(outcomeBox && openRunBox && outcomeBox.y + outcomeBox.height <= height && openRunBox.y + openRunBox.height <= height)
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), true)
    }

    await toggle.focus()
    await page.keyboard.press('Enter')
    assert.equal(await disclosure.getAttribute('open'), '')
    assert.equal(await disclosure.locator('p bdi').textContent(), longSummary)
    assert.equal(await page.locator('.personal-inbox img').count(), 0)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), true)
    assert.equal(listReads, 1)

    await page.keyboard.press('Enter')
    assert.equal(await disclosure.getAttribute('open'), null)
    assert.equal(listReads, 1)

    assert.deepEqual(
      await page.locator('.personal-inbox a bdi').allTextContents(),
      ['Issue #45 · github.com', 'github.com', 'tracker.example'],
    )
    assert.equal(await page.getByRole('link', { name: /tracker\.example/u }).getAttribute('href'), customHostItem.external_url)
    assert.equal(await page.getByRole('link', { name: /Issue #45 · github\.com/u }).getAttribute('href'), longItem.external_url)
    assert.equal(await page.getByRole('link', { name: /^github\.com \(new tab\)$/u }).getAttribute('href'), ambiguousItem.external_url)

    await toggle.press('Enter')
    const refreshed = page.waitForResponse(endpoint + '?**')
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await refreshed
    await toggle.waitFor()

    assert.equal(listReads, 2)
    assert.equal(await disclosure.getAttribute('open'), '')
    assert.equal(await compact.locator('details').getAttribute('open'), null)
    await checkKeyboardFocus(toggle)

    const refresh = page.getByRole('button', { name: 'Refresh Inbox', exact: true })
    await refresh.press('Enter')
    await page.locator('.personal-inbox li').first().getByRole('heading', { name: customHostItem.title }).waitFor()

    assert.equal(listReads, 3)
    assert.equal(await disclosure.getAttribute('open'), '')
    assert.equal(await compact.locator('details').getAttribute('open'), null)
    await checkKeyboardFocus(refresh)
    diagnostics.check()
  }, true)
}

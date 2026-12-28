import assert from 'node:assert/strict'
import { once } from 'node:events'
import type { Page, Request, Route } from 'playwright'
import { checkKeyboardFocus, type Diagnostics } from './page.ts'
import type { events } from './run-result.ts'

type Review = { item: { id: string; run_id: string; question: string; deadline: string }; result: object; revision: string; cost: object }

async function hold(page: Page, url: string, json: object, headers?: Record<string, string>) {
  const controller = new AbortController()
  await page.route(url, async route => {
    await page.unroute(url)
    if (!controller.signal.aborted) await once(controller.signal, 'abort')
    await route.fulfill({ headers, json })
  })
  return () => { controller.abort() }
}

export async function inboxFocusChecks(page: Page, diagnostics: Diagnostics, origin: string, account: object,
  waiting: ReturnType<typeof events>, review: Review) {
  const before = diagnostics.events.length
  const { item } = review
  const root = origin + '/console/api/v1/namespaces/default/'
  const history = root + 'runs/' + item.run_id + '/events?limit=20'
  const session = origin + '/api/v1/auth/current-session?limit=100'
  const question = root + 'inbox/' + item.id
  const focus = async () => {
    const article = await page.evaluate(() => {
      window.dispatchEvent(new Event('focus'))
      return !!document.querySelector('.inbox article')
    })

    assert.equal(article, false, 'Review must be hidden when revalidation starts')
  }
  const feedback = page.getByRole('textbox', { name: /Feedback/u })
  const source = page.getByRole('link', { name: 'Open run (new tab)' })
  const open = page.getByRole('button', { name: 'Review in Inbox' })
  const draft = 'Private draft'
  const respond = question + '/respond'
  const forbidden = { status: 403, json: { error: {
    code: 'API005', message: 'Forbidden', location: null, details: {}, request_id: 'req_synthetic', retryable: false,
  } } }
  const hidden = async () => {
    assert.equal(await source.count(), 0)
    assert.equal(await page.locator('.inbox article, .inbox pre, .inbox textarea, .review-decision button').count(), 0)
    assert.equal(await page.getByText(item.question).count(), 0)
  }
  const refresh = async (reply: (route: Route) => Promise<void>) => {
    await page.route(question, reply)
    const checked = page.waitForResponse(question)
    await focus()
    await checked
    await page.unroute(question)
  }

  await page.goto(origin + '/console/runs/default/' + item.run_id)
  await open.press('Enter')
  await feedback.fill(draft)
  const reread = page.waitForResponse(question)

  await page.getByRole('button', { name: 'Refresh question' }).press('Enter')
  await reread

  assert.equal(await feedback.inputValue(), draft)
  assert.equal(await page.getByRole('button', { name: 'All questions' }).count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Refresh Inbox' }).count(), 0)
  assert.equal(await page.locator('.run-identity .run-id').getAttribute('title'), item.run_id)
  assert(await page.locator('.inbox article').getByText(item.run_id).isVisible())
  const close = page.getByRole('button', { name: 'Close review' })
  const confirm = await hold(page, respond, { id: item.id, decision: 'approve', run_status: 'succeeded' })
  const posted = page.waitForRequest(respond)

  await page.getByRole('button', { name: 'Approve and finish' }).press('Enter')
  const submission = await posted
  await page.getByText('Sending decision…').waitFor()
  await page.keyboard.press('Escape')

  assert(await close.isDisabled())
  assert(await page.getByRole('button', { name: 'Refresh question' }).isDisabled())
  assert.equal(submission.method(), 'POST')
  assert.deepEqual(submission.postDataJSON(), { revision: review.revision, decision: 'approve', comments: draft })
  await hidden()

  confirm()
  await page.getByText('Result approved. Run succeeded.').waitFor()

  assert(await close.isEnabled())

  await close.press('Enter')
  await open.press('Enter')
  await feedback.fill(draft)
  const eventsReady = await hold(page, history, waiting)
  const accessReady = await hold(page, session, account, { 'X-Kora-Inbox': 'default' })
  const stale = await hold(page, question, { ...review, revision: 'a'.repeat(64) })
  const eventsRead = page.waitForRequest(history)

  await focus()
  await eventsRead

  assert(await page.getByText(/Stale history/u).isVisible())
  await feedback.waitFor({ state: 'detached' })

  await hidden()
  const accessRead = page.waitForRequest(session)
  eventsReady()
  await accessRead

  assert(await page.getByText(/Stale history/u).isVisible())
  await hidden()
  const detailRead = page.waitForRequest(question)
  accessReady()
  const pending = await detailRead
  await page.getByText('Checking Inbox…').waitFor()

  await hidden()
  assert.equal(await open.count(), 0)
  assert.equal(await page.getByText(/Stale history/u).count(), 0)
  assert(await page.getByText('Checking Inbox…').evaluate(el => el === document.activeElement))
  const aborted = page.waitForEvent('requestfailed', { predicate: request => request === pending })
  const fresh = page.waitForResponse(question)

  await focus()
  const cancelled = await aborted
  stale()
  await fresh

  assert.equal(cancelled.failure()?.errorText, 'net::ERR_ABORTED')
  assert.equal(await feedback.inputValue(), draft)
  assert.equal(await page.evaluate(() => localStorage.length + sessionStorage.length), 0)
  await feedback.fill('Updated draft')

  await refresh(route => route.fulfill({ json: review }))

  assert.equal(await feedback.inputValue(), 'Updated draft')
  await refresh(route => route.fulfill({ json: { ...review, revision: '1'.repeat(64) } }))

  assert.equal(await feedback.inputValue(), '')
  await feedback.fill(draft)
  await page.route(session, route => route.fulfill({ json: account }))
  const revoked = page.waitForResponse(session)

  await focus()
  await revoked
  await page.getByRole('button', { name: 'Check for result' }).waitFor()
  await page.getByRole('button', { name: 'Account and access, operator' }).waitFor()

  assert.equal(await open.count(), 0)
  await hidden()
  await page.unroute(session)
  await focus()
  await open.click()

  assert.equal(await feedback.inputValue(), '')
  await feedback.fill(draft)
  const another = 'run_01JCE8H63M86YBS2P0NN4R3JDJ'

  for (const mismatch of [{ run_id: another }, { graph_version_id: 'gv_' + '2'.repeat(26) }]) {
    await refresh(route => route.fulfill({ json: {
      ...review, item: { ...item, ...mismatch }, result: { ...review.result, ...mismatch },
    } }))
    await page.getByText('The question no longer matches this run.').waitFor()

    await hidden()
    await refresh(route => route.fulfill({ json: review }))
    assert.equal(await feedback.inputValue(), '')
    await feedback.fill(draft)
  }
  const changed = waiting.items.map(event => event.node_instance_id
    ? { ...event, node_instance_id: 'node_01JCE8H63M86YBS2P0NN4R3JDX' } : event)
  await page.route(history, route => route.fulfill({ json: { ...waiting, items: changed } }))

  await focus()
  await open.waitFor()

  await hidden()
  await page.unroute(history)
  const restored = page.waitForResponse(session)
  await focus()
  await restored
  await open.click()

  assert.equal(await feedback.inputValue(), '')
  await feedback.fill(draft)

  await refresh(route => route.fulfill({ json: {
    ...review, item: { ...item, deadline: '2020-12-16T09:00:00.123456Z' },
  } }))
  await page.getByText('The deadline has passed.').waitFor()

  await hidden()
  await refresh(route => route.fulfill({ json: review }))
  assert.equal(await feedback.inputValue(), '')
  await feedback.fill(draft)

  await refresh(route => route.fulfill(forbidden))
  await page.getByText(/Inbox requires Viewer/u).waitFor()

  await hidden()
  await refresh(route => route.fulfill({ json: review }))
  assert.equal(await feedback.inputValue(), '')
  await feedback.fill(draft)
  await page.getByRole('button', { name: 'Sign out' }).click()
  await page.getByText(/Sign in to view/u).waitFor()

  await hidden()
  await page.goto(origin + '/console/session')
  await page.setViewportSize({ width: 375, height: 520 })
  const queue = root + 'inbox'
  const rows = Array.from({ length: 10 }, (_, index) => ({
    ...item, question: 'Other question ' + String(index), id: item.id.slice(0, -1) + String(index),
  }))
  await page.route(queue, route => route.fulfill({ json: { items: [...rows, item], next_cursor: null } }))
  await page.getByRole('button', { name: 'Inbox' }).press('Enter')
  const row = page.getByRole('button', { name: item.question })
  await row.focus()
  const position = await page.evaluate(() => window.scrollY)
  const inert = { value: '<img src=x>\u202e\u2028\u2029', rows: Array.from({ length: 140 }, (_, i) => i) }
  await page.route(question, route => route.fulfill({ json: { ...review, result: { ...review.result, output: inert } } }))

  await page.keyboard.press('Enter')
  const heading = page.getByRole('heading', { name: item.question })
  await heading.waitFor()

  assert(position > 0)
  assert(await heading.evaluate(el => el === document.activeElement))
  assert.equal(await page.locator('.inbox [aria-live] time, .inbox [role="status"] time, .inbox img').count(), 0)
  assert.equal(await feedback.getAttribute('aria-describedby'), 'decision-effects')
  await page.keyboard.press('Tab')
  const json = page.getByRole('region', { name: 'Saved result JSON' })

  assert(await json.evaluate(el => el === document.activeElement))
  assert.match(await json.innerText(), /\\u202e\\u2028\\u2029/u)
  assert.deepEqual(JSON.parse(await json.innerText()), inert)
  const expand = page.getByRole('button', { name: 'Expand full JSON' })
  const collapse = page.getByRole('button', { name: 'Collapse JSON' })
  await expand.waitFor()

  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await collapse.waitFor()

  await checkKeyboardFocus(collapse)

  await page.keyboard.press('Enter')
  await expand.waitFor()

  await checkKeyboardFocus(expand)
  await page.keyboard.press('Tab')
  await page.keyboard.press('Tab')

  await checkKeyboardFocus(source)
  assert.equal(await source.getAttribute('href'), '/console/runs/default/' + item.run_id)
  assert.equal(await source.getAttribute('target'), '_blank')
  assert.equal(await source.getAttribute('rel'), 'noreferrer')
  assert(await page.locator('.review-decision').getByText(/check the original messages/u).isVisible())
  await page.keyboard.press('Escape')
  await row.waitFor()

  assert(await row.evaluate(el => el === document.activeElement))
  assert.equal(await page.evaluate(() => window.scrollY), position)
  await page.unroute(question)
  await page.unroute(queue)
  await page.route(question, route => route.fulfill({ status: 404,
    headers: { 'X-Request-ID': 'req_safe' }, json: { error: { ...forbidden.json.error,
      code: 'API001', request_id: 'req_' + 'a'.repeat(64), message: 'sensitive response' } } }))

  await page.keyboard.press('Enter')
  const error = page.locator('.inbox-error')
  await error.getByText(/evidence is missing/u).waitFor()

  assert(await error.evaluate(el => el === document.activeElement))
  assert.deepEqual(await error.locator('code').allTextContents(), ['API001', 'req_safe'])
  assert.doesNotMatch(await error.innerText(), /sensitive response/u)
  await page.unroute(question)
  await page.route(queue, route => route.fulfill({ json: { items: [], next_cursor: null } }))
  await page.keyboard.press('Escape')
  await page.getByText(/No pending questions/u).waitFor()

  assert(await page.getByRole('heading', { name: 'Waiting for review' }).evaluate(el => el === document.activeElement))
  await page.unroute(queue)
  await page.getByRole('button', { name: 'Refresh Inbox' }).press('Enter')
  await row.press('Enter')
  await feedback.fill(draft)
  const releaseFailure = new AbortController()
  const blocked = page.waitForRequest(respond)
  await page.route(respond, async route => {
    if (!releaseFailure.signal.aborted) await once(releaseFailure.signal, 'abort')
    await route.fulfill({ status: 503, contentType: 'application/json', body: '{' })
  })

  await page.getByRole('button', { name: 'Reject' }).press('Enter')
  await blocked
  await page.keyboard.press('Escape')

  assert(await page.getByRole('button', { name: 'Switch namespace,' }).isDisabled())
  assert(await page.getByText('Sending decision…').isVisible())
  await hidden()

  releaseFailure.abort()
  await error.getByText(/Could not confirm the decision/u).waitFor()

  assert(await error.evaluate(el => el === document.activeElement))
  assert.deepEqual(await error.locator('code').allTextContents(), [item.run_id, 'CLT003'])
  assert.equal(await error.getByRole('link').getAttribute('href'), '/console/runs/default/' + item.run_id)
  await hidden()
  await page.unroute(respond)
  await page.keyboard.press('Escape')
  await row.waitFor()

  await page.route(respond, route => route.fulfill({ status: 403, contentType: 'application/json', body: '{' }))
  await row.press('Enter')
  await page.getByRole('button', { name: 'Reject' }).press('Enter')
  await error.getByText(/Inbox requires Viewer/u).waitFor()

  assert.equal(await error.getByRole('link').count(), 0)
  assert(!(await error.innerText()).includes(item.run_id))
  await hidden()

  await page.unroute(respond)
  await page.keyboard.press('Escape')
  await row.waitFor()

  const prepared = await hold(page, question, review)
  const opening = page.waitForRequest(question)
  await page.getByText(item.question).click()
  const first = await opening
  await page.getByText('Checking Inbox…').waitFor()
  const discarded = page.waitForEvent('requestfailed', { predicate: request => request === first })

  await refresh(route => route.fulfill(forbidden))
  prepared()
  await page.getByText(/Inbox requires Viewer/u).waitFor()

  assert.equal((await discarded).failure()?.errorText, 'net::ERR_ABORTED')
  await hidden()
  await refresh(route => route.fulfill({ json: review }))
  assert.equal(await feedback.inputValue(), '')
  await feedback.fill(draft)
  const release = await hold(page, question, review)
  const read = page.waitForRequest(question)

  await focus()
  const held = await read
  await page.getByText('Checking Inbox…').waitFor()

  await hidden()
  const stopped = page.waitForEvent('requestfailed', { predicate: request => request === held })
  await focus()
  const failed = await stopped
  release()

  assert.equal(failed.failure()?.errorText, 'net::ERR_ABORTED')
  assert.equal(await feedback.inputValue(), draft)
  await refresh(route => route.fulfill({ status: 403, contentType: 'application/json', body: '{' }))
  await page.getByText(/Inbox requires Viewer/u).waitFor()

  await hidden()
  assert(await page.getByText('CLT003').isVisible())
  await refresh(route => route.fulfill({ json: review }))

  assert.equal(await feedback.inputValue(), '')
  await refresh(route => route.fulfill({ status: 401, json: {} }))
  await page.getByText(/Sign in to view/u).waitFor()

  await hidden()
  await page.goto(origin + '/console/runs/default/' + item.run_id)
  await open.click()
  const result = root + 'runs/' + item.run_id + '/result'
  const malformed = { status: 403, contentType: 'application/json', body: 'Forbidden' }
  for (const [reply, code] of [
    [forbidden, 'API005'], [{ status: 403, json: {} }, 'CLT003'], [malformed, 'CLT003'],
  ] as const) {
    await feedback.fill(draft)
    await page.route(result, route => route.fulfill(reply))

    await page.getByRole('button', { name: 'Check for result' }).click()
    await page.getByText(code).waitFor()

    await hidden()
    assert.equal(await open.count(), 0)
    assert.equal(await page.locator('.history-list').count(), 1)
    assert(await page.getByRole('button', { name: 'Retry result' }).isVisible())
    await page.unroute(result)
    const reloaded = page.waitForResponse(history)

    await page.getByRole('button', { name: 'Reload latest' }).click()
    await reloaded
    await page.getByRole('button', { name: 'Check for result' }).waitFor()

    assert.equal(await open.count(), 0)
    await focus()
    await open.click()

    assert.equal(await feedback.inputValue(), '')
  }
  await feedback.fill(draft)
  await page.route(result, route => route.fulfill({ status: 503, json: {} }))

  await page.getByRole('button', { name: 'Check for result' }).click()
  await page.getByText('CLT003').waitFor()

  assert.equal(await feedback.inputValue(), draft)
  assert(await page.getByRole('button', { name: 'Reject' }).isEnabled())
  await page.unroute(result)
  const timeline = page.getByRole('button', { name: /Inspect step for/u }).first()
  const accountHeight = await page.getByRole('button', { name: 'Account and access, operator' })
    .evaluate(element => element.getBoundingClientRect().height)
  await timeline.focus()
  const offset = await page.evaluate(() => {
    window.scrollTo(0, 72)
    return window.scrollY
  })

  const retained = async () => {
    assert(await timeline.evaluate(el => document.activeElement === el))
    assert.equal(await page.evaluate(() => window.scrollY), offset)
  }

  const releaseReview = await hold(page, question, review)
  try {
    const releaseSession = await hold(page, session, account, { 'X-Kora-Inbox': 'default' })
    let rechecking: Promise<Request>
    try {
      const [request] = await Promise.all([page.waitForRequest(session), focus()])
      const checking = page.getByRole('button', { name: 'Account and access', exact: true })
      await checking.waitFor()
      await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => { resolve() }))))

      await retained()
      assert.equal(await request.headerValue('authorization'), null)
      assert.equal(await checking.evaluate(element => element.getBoundingClientRect().height), accountHeight)
      rechecking = page.waitForRequest(question)
    } finally {
      releaseSession()
    }
    await rechecking
    await page.getByText('Checking Inbox…').waitFor()

    assert(offset > 0)
    await retained()
  } finally {
    releaseReview()
  }
  await feedback.waitFor()

  await retained()
  assert.equal(await feedback.inputValue(), draft)
  await page.clock.setFixedTime(new Date(item.deadline))
  await page.getByRole('alert').getByText('The deadline has passed.').waitFor()

  await hidden()
  await retained()
  const observed = diagnostics.events.slice(before)
  const errors = ['403', '404', '503', '403', '403', '403', '401', '403', '403', '403', '503']
  assert.deepEqual(observed.map(event => event.kind).sort(),
    [...errors.flatMap(() => ['http', 'console']), 'requestfailed', 'requestfailed', 'requestfailed'].sort())
  assert.deepEqual(observed.filter(event => event.kind === 'http').map(event => event.detail), errors)
}

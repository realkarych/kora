import assert from 'node:assert/strict'
import { once } from 'node:events'
import type { Page, Route } from 'playwright'
import type { Diagnostics } from './page.ts'
import type { events } from './run-result.ts'

type Review = { item: { id: string; run_id: string; question: string }; result: object; revision: string; cost: object }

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
  const open = page.getByRole('button', { name: 'Review in Inbox' })
  const draft = 'Private draft'
  const forbidden = { status: 403, json: { error: {
    code: 'API005', message: 'Forbidden', location: null, details: {}, request_id: 'req_synthetic', retryable: false,
  } } }
  const hidden = async () => {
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
  const eventsReady = await hold(page, history, waiting)
  const accessReady = await hold(page, session, account, { 'X-Kora-Inbox': 'default' })
  const stale = await hold(page, question, { ...review, revision: 'a'.repeat(64) })
  const eventsRead = page.waitForRequest(history)

  await focus()
  await eventsRead
  await feedback.waitFor({ state: 'detached' })

  await hidden()
  const accessRead = page.waitForRequest(session)
  eventsReady()
  await accessRead

  await hidden()
  const detailRead = page.waitForRequest(question)
  accessReady()
  const pending = await detailRead
  await page.getByText('Checking Inbox…').waitFor()

  await hidden()
  assert.equal(await open.count(), 0)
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

  await refresh(route => route.fulfill({ json: {
    ...review, item: { ...item, run_id: another }, result: { ...review.result, run_id: another },
  } }))
  await page.getByText('The question no longer matches this run.').waitFor()

  await hidden()
  await refresh(route => route.fulfill({ json: review }))
  assert.equal(await feedback.inputValue(), '')
  await feedback.fill(draft)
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
  await page.getByRole('button', { name: 'Inbox' }).click()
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
  const observed = diagnostics.events.slice(before)
  const errors = ['403', '403', '401', '403', '403', '403', '503']
  assert.deepEqual(observed.map(event => event.kind).sort(),
    [...errors.flatMap(() => ['http', 'console']), 'requestfailed', 'requestfailed', 'requestfailed'].sort())
  assert.deepEqual(observed.filter(event => event.kind === 'http').map(event => event.detail), errors)
}

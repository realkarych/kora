import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import type { Locator, Page, Route } from 'playwright'
import { webRoot } from './build.ts'
import { checkCleanup, Ownership } from './ownership.ts'
import { contextFor, Diagnostics } from './page.ts'
import { costFailureChecks, costReport } from './run-cost.ts'
import { eventGraph, saved } from './run-result.ts'

const origin = 'https://127.0.0.1:44443'
const run = 'run_01JCE8H63M86YBS2P0NN4R3JDH'
const other = 'run_01JCE8H63M86YBS2P0NN4R3JDJ'
const address = '/console/runs/default/' + run
const events = '/console/api/v1/namespaces/default/runs/'
const observed = '2026-12-16T09:00:00.123456Z'
const node = 'node_01JCE8H63M86YBS2P0NN4R3JDK'
const peer = 'node_01JCE8H63M86YBS2P0NN4R3JDM'
const retry = 'att_01JCE8H63M86YBS2P0NN4R3JDN'
const first = 'att_01JCE8H63M86YBS2P0NN4R3JDP'
const unrelated = 'att_01JCE8H63M86YBS2P0NN4R3JDQ'

function row(index: number, kind: string, instance: string | null, attempt: string | null) {
  return {
    id: 'event_01JCE8H63M86YBS2P0NN4R3JD' + String(index), run_id: run, at: observed, kind,
    node_instance_id: instance, attempt_id: attempt, actor: { kind: 'system', component: 'scheduler' },
  }
}

const queued = row(7, 'node.queued', node, retry)
const started = row(6, 'attempt.started', node, retry)
const ready = row(5, 'node.ready', peer, null)
const failed = { ...row(4, 'node.failed', node, first), at: '2026-12-16T08:59:00.123456Z' }
const latest = [
  row(8, 'node.queued', peer, unrelated), queued, started,
  ready, failed,
]
const earlier = row(3, 'node.queued', node, first)
const review = {
  item: {
    version: 1, question: 'Accept report?', id: node.slice(5), graph: 'report', step: 'review', agent: saved.node_path,
    deadline: '2099-12-16T09:00:00.123456Z', run_id: run, graph_version_id: saved.graph_version_id,
    attempt_id: saved.attempt_id.slice(4), result_id: '01JCE8H63M86YBS2P0NN4R3JDR', session_id: '01JCE8H63M86YBS2P0NN4R3JDS',
    result_digest: 'a'.repeat(64), session_digest: 'b'.repeat(64), schema_digest: 'c'.repeat(64),
    graph_digest: 'd'.repeat(64), source_digest: 'e'.repeat(64), cost_digest: 'f'.repeat(64),
  },
  revision: '0'.repeat(64), result: saved,
  cost: { version: 1, usd_estimate: null, pricing_status: 'not_billable', completeness: 'partial' },
}

async function inspectStates(page: Page, directory: string) {
  const summary = page.getByRole('region', { name: 'Run summary' })
  const states = page.locator('.run-version [data-state="unknown"], .run-summary .run-state')
  const request = page.getByRole('button', { name: 'Review in Inbox' })
  await request.waitFor()
  await page.evaluate(async () => { await document.fonts.ready })

  assert.deepEqual(await states.allTextContents(), [
    'Unknown state · run.future', 'Waiting · reason unknown', 'Waiting for review',
    'Running', 'Skipped', 'Cancellation requested', 'Unknown state · node.future',
  ])
  assert.equal(await states.locator('svg[aria-hidden="true"]').count(), 7)
  assert.equal(await summary.locator('[data-shape="person"]').count(), 1)
  assert.match(await page.locator('.run-version').innerText(), /Unknown state · run.future/u)
  assert.match(await summary.innerText(), /Unknown state · node.future/u)
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    for (const width of [1280, 768, 375, 320]) {
      await page.setViewportSize({ width, height: 900 })

      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      assert(await request.evaluate(el => el.getBoundingClientRect().bottom + window.scrollY <= 680))
      assert.equal(await summary.locator('[data-shape="person"]').evaluate(el => getComputedStyle(el).color),
        colorScheme === 'light' ? 'rgb(150, 85, 9)' : 'rgb(255, 202, 114)')
      assert.equal(await summary.locator('[data-state="waiting"][data-shape="active"]').evaluate(el => getComputedStyle(el).color),
        colorScheme === 'light' ? 'rgb(37, 87, 214)' : 'rgb(144, 175, 255)')
      await summary.screenshot({ path: join(directory, `states-${colorScheme}-${String(width)}.png`) })
    }
  }
  await page.emulateMedia({ forcedColors: 'active' })
  await page.setViewportSize({ width: 768, height: 900 })
  await summary.evaluate(el => { el.style.zoom = '2' })
  await request.focus()

  assert(await page.evaluate(() => matchMedia('(forced-colors: active)').matches && document.documentElement.scrollWidth <= innerWidth))
  assert(await summary.locator('[data-shape="person"]').locator('circle').evaluate(el => getComputedStyle(el).stroke !== 'none'))
  assert(await request.evaluate(el => getComputedStyle(el).outlineStyle !== 'none'))
  await summary.evaluate(el => { el.style.zoom = '' })
  await page.emulateMedia({ forcedColors: 'none' })
  await page.getByRole('button', { name: 'Skip to run tools' }).press('Enter')

  assert(await page.getByRole('button', { name: 'Show cost by attempt' }).evaluate(el => el === document.activeElement))

  await page.getByRole('button', { name: 'More', exact: true }).press('Enter')
  await page.getByRole('button', { name: 'Events', exact: true }).press('Enter')

  assert(await page.getByRole('heading', { name: 'Events', exact: true }).evaluate(el => el === document.activeElement))
}

async function inspectSteps(page: Page, width: number, directory: string) {
  const steps = page.locator('.run-steps')
  const opener = steps.getByRole('button', { name: 'Inspect step ' + node })
  const dialog = page.getByRole('dialog')
  const related = dialog.getByRole('list', { name: 'Related events' })
  await page.setViewportSize({ width, height: 480 })
  await page.emulateMedia({ colorScheme: width === 320 ? 'dark' : 'light' })
  await page.evaluate(() => { window.scrollTo(0, 120) })

  await steps.getByRole('button', { name: 'Inspect step ' + peer }).focus()
  await page.keyboard.press('Tab')
  const offset = await page.evaluate(() => window.scrollY)

  assert(await opener.evaluate(button => button === document.activeElement && button.matches(':focus-visible')))
  assert(await opener.evaluate(button => {
    const control = button.getBoundingClientRect()
    const state = button.previousElementSibling?.getBoundingClientRect()
    const id = button.nextElementSibling?.getBoundingClientRect()
    return state && id && (state.right + 4 <= control.left || state.bottom + 4 <= control.top) && control.bottom + 4 <= id.top
  }))
  assert.deepEqual(await steps.locator('li code').allTextContents(), [peer, node])
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  await page.screenshot({ path: join(directory, `steps-${String(width)}.png`) })

  await page.keyboard.press('Enter')
  await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

  assert(await dialog.locator('h2').evaluate(element => element === document.activeElement
    && element.getBoundingClientRect().bottom <= innerHeight))
  assert.equal(await dialog.locator('.inspected-id').textContent(), node)
  assert.deepEqual(await related.locator('li > code').allTextContents(), [queued.id, started.id, failed.id])
  assert.deepEqual(await related.locator('.event-attempt code').allTextContents(), [retry, retry, first])
  assert.equal(await related.locator('li:has(.source-marker) > code').textContent(), queued.id)
  assert.match(await related.locator('li:has(.source-marker)').textContent() ?? '', /node\.queued Inspecting/u)
  const choices = dialog.getByRole('button', { name: /Inspect attempt/u })
  assert.deepEqual(await choices.locator('strong').allTextContents(), [queued.kind, failed.kind])
  assert.equal(await choices.first().locator('time').getAttribute('datetime'), queued.at)
  assert.equal(await choices.last().locator('time').getAttribute('datetime'), failed.at)
  await dialog.screenshot({ path: join(directory, `attempt-choices-${String(width)}.png`) })
  assert(await dialog.evaluate(element => {
    const attempt = element.querySelector('.relation')
    const events = element.querySelector('ol')
    element.scrollTop = element.scrollHeight
    const close = element.querySelector('.inspector-heading button')?.getBoundingClientRect()
    return attempt && events && attempt.getBoundingClientRect().bottom <= events.getBoundingClientRect().top
      && close && close.top >= 0 && close.bottom <= innerHeight
  }))
  assert.deepEqual(await dialog.locator('.relation code').allTextContents(), [retry, first])
  assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))

  await page.keyboard.press('Tab')
  await page.keyboard.press('Tab')
  await page.keyboard.press('Tab')

  assert(await dialog.getByRole('button', { name: /node\.failed.*Inspect attempt/u })
    .evaluate(button => button === document.activeElement && button.matches(':focus-visible')))

  await page.keyboard.press('Space')
  await dialog.getByRole('heading', { name: 'Attempt', exact: true }).waitFor()

  assert.equal(await dialog.locator('.inspected-id').textContent(), first)
  assert.deepEqual(await related.locator('code').allTextContents(), [failed.id])
  assert.equal(await related.locator('strong').textContent(), failed.kind)
  assert.equal(await dialog.locator('.event-attempt code').textContent(), retry)
  assert(await dialog.getByRole('heading', { name: 'Original event from another attempt' }).isVisible())
  assert.deepEqual(await dialog.locator('h3').allTextContents(), [
    'Attempt events on this page', 'Original event from another attempt',
  ])

  await dialog.getByRole('button', { name: /Node instance/u }).press('Enter')
  await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')

  assert.deepEqual(await related.locator('code').allTextContents(), [queued.id, started.id])
  assert.equal(await dialog.locator('.original-event').count(), 0)

  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'detached' })

  assert(await opener.evaluate(button => button === document.activeElement))
  assert(offset > 0)
  assert.equal(await page.evaluate(() => window.scrollY), offset)
  assert.equal(page.url(), origin + address)

  await page.getByRole('button', { name: 'Inspect step for ' + ready.id }).press('Enter')
  await dialog.getByRole('button', { name: /Inspect attempt/u }).press('Enter')

  assert.equal(await dialog.locator('.inspected-id').textContent(), unrelated)
  assert(await dialog.getByRole('heading', { name: 'Original event without an attempt ID' }).isVisible())
  assert.equal(await dialog.locator('.event-attempt').count(), 0)
  await page.keyboard.press('Escape')
}

async function inspectAttemptOutcomes(page: Page, show: (events: typeof latest) => void, reads: string[]) {
  const opener = page.locator('.run-steps').getByRole('button', { name: 'Inspect step ' + node })
  const dialog = page.getByRole('dialog')
  const retryFailed = { ...row(8, 'node.failed', node, retry), at: '2026-12-16T09:00:00.123456Z' }
  const retryAttempt = { ...row(7, 'attempt.failed', node, retry), at: '2026-12-16T08:59:59.123456Z', reason: 'harness_error' }
  const firstAttempt = { ...row(6, 'attempt.failed', node, first), at: '2026-12-16T08:59:00.123456Z', reason: 'artifact_invalid' }
  show([retryFailed, retryAttempt, firstAttempt, ready])

  await page.getByRole('button', { name: 'Reload latest' }).click()
  await page.locator('.run-steps').getByText('Failed', { exact: true }).waitFor()
  const before = reads.length
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 640 })
    await opener.press('Enter')
    await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

    const choices = dialog.getByRole('button', { name: /Inspect attempt/u })
    assert.deepEqual(await choices.locator('strong').allTextContents(), ['node.failed', 'attempt.failed'])
    assert.deepEqual(await dialog.locator('.relation code').allTextContents(), [retry, first])
    assert.match(await choices.first().innerText(), /Failed[\s\S]*Reason harness_error/u)
    assert.match(await choices.last().innerText(), /Failed[\s\S]*Reason artifact_invalid/u)
    assert.equal(await dialog.locator('.step-actions p').innerText(),
      'The attempt failed with a harness error. Check the attempt outcome and any available records for this step.')
    assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))

    await choices.first().press('Enter')
    await dialog.getByRole('heading', { name: 'Attempt', exact: true }).waitFor()

    const summary = dialog.locator('.attempt-outcome-summary')
    assert.match(await summary.innerText(), /Failed[\s\S]*Reason harness_error/u)
    assert.equal(await dialog.locator('.step-actions p').innerText(),
      'The attempt failed with a harness error. Check the attempt outcome and any available records for this step.')
    assert(await dialog.evaluate(element => {
      const top = element.querySelector('.attempt-outcome-summary')?.getBoundingClientRect()
      const eventsHeading = element.querySelector('h3')?.getBoundingClientRect()
      return top && eventsHeading && top.bottom <= eventsHeading.top && element.scrollWidth <= element.clientWidth
    }))
    assert.equal(await dialog.locator('.inspected-id').textContent(), retry)
    assert(!(await summary.innerText()).includes(retry))

    await dialog.getByRole('button', { name: /Node instance/u }).press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: first }).press('Enter')

    assert.match(await summary.innerText(), /Failed[\s\S]*Reason artifact_invalid/u)
    assert.equal(await dialog.locator('.step-actions').count(), 0)
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'detached' })
  }
  assert.equal(reads.length, before)

  const stepHarness = { ...row(9, 'node.failed', node, retry), at: '2026-12-16T09:00:01.123456Z', reason: 'harness_error' }
  const attemptExit = { ...row(8, 'attempt.failed', node, retry), at: '2026-12-16T09:00:00.123456Z', reason: 'nonzero_exit' }
  show([stepHarness, attemptExit, ready])
  const reloadedMismatch = page.waitForResponse(response => response.url().includes('/events'))
  await page.getByRole('button', { name: 'Reload latest' }).click()
  await reloadedMismatch
  await page.locator('.history-list').getByText('nonzero_exit').waitFor()
  await opener.press('Enter')
  await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

  assert.equal(await dialog.locator('.step-actions p').innerText(), 'Check the events for this step.')
  assert.match(await dialog.getByRole('button', { name: /Inspect attempt/u }).innerText(), /Failed[\s\S]*Reason nonzero_exit/u)
  assert.doesNotMatch(await dialog.getByRole('button', { name: /Inspect attempt/u }).innerText(), /harness_error/u)
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'detached' })

  show([stepHarness, ready])
  const reloadedStepOnly = page.waitForResponse(response => response.url().includes('/events'))
  await page.getByRole('button', { name: 'Reload latest' }).click()
  await reloadedStepOnly
  await page.locator('.history-list').getByText('nonzero_exit').waitFor({ state: 'detached' })
  await opener.press('Enter')
  await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

  assert.equal(await dialog.locator('.attempt-outcome').count(), 0)
  assert.equal(await dialog.locator('.step-actions p').innerText(), 'Check the events for this step.')
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'detached' })
}

async function claimedSteps(page: Page, show: (events: typeof latest) => void) {
  const steps = page.locator('.run-steps li')
  const claim = page.locator('.run-steps').getByText('Attempt claimed', { exact: true })
  const sibling = node.slice(0, -1) + 'A'
  show([row(9, 'attempt.claimed', sibling, first), row(8, 'node.queued', sibling, null),
    row(7, 'attempt.claimed', node, null), row(6, 'node.queued', node, retry), row(5, 'attempt.claimed', peer, null),
    row(4, 'node.queued', peer, null)])

  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await steps.getByText(sibling, { exact: true }).waitFor()

  assert.deepEqual(await steps.locator('code').allTextContents(), [sibling, node, peer])
  assert.equal(await claim.count(), 0)

  show([row(9, 'attempt.claimed', node, retry), queued, row(6, 'node.queued', peer, unrelated),
    row(5, 'attempt.claimed', peer, unrelated), row(4, 'attempt.claimed', sibling, first),
    row(3, 'node.queued', sibling, retry)])

  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await claim.waitFor()

  assert.equal(await claim.count(), 1)
  assert.deepEqual(await steps.locator('code').allTextContents(), [node, peer, sibling])
  assert.equal(await steps.first().locator('.step-claim').count(), 1)
  assert.equal(await steps.getByText('Queued · waiting on system').count(), 2)
  assert.equal(await steps.locator('[data-state="running"]').count(), 1)
  assert.equal(await steps.locator('[data-state="queued"]').count(), 2)

  const recovery = row(9, 'attempt.recovery_required', node, retry)
  const uncertain = row(8, 'attempt.execution_unknown', node, retry)
  const admitted = { ...queued, at: failed.at }
  show([recovery, uncertain, admitted])

  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await page.locator('.history-list').getByText(recovery.kind).waitFor()

  assert(await steps.getByText('Recovery required').isVisible())
  assert.equal(await steps.locator('[data-state="queued"]').count(), 0)
  assert.equal(await steps.locator('time').getAttribute('datetime'), recovery.at)

  for (const [kind, label] of [
    ['attempt.execution_unknown', 'Execution state unknown'],
    ['attempt.execution_observed', 'Execution observed'],
    ['attempt.failed', 'Attempt failed'],
    ['attempt.cancelled', 'Attempt cancelled'],
    ['attempt.succeeded', 'Attempt succeeded'],
    ['attempt.lost', 'Attempt lost'],
    ['attempt.future', 'Unknown state · attempt.future'],
  ] as const) {
    show([row(9, kind, node, retry), row(8, 'attempt.claimed', node, retry), admitted])

    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.locator('.history-list li').first().getByText(kind).waitFor()

    assert.equal(await steps.locator('.run-state').innerText(), label)
    assert.equal(await steps.locator('[data-state="queued"], [data-state="running"]').count(), 0)
  }

  show([row(9, recovery.kind, node, first), row(8, recovery.kind, sibling, retry), admitted,
    row(6, recovery.kind, node, retry)])

  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await steps.getByText('Queued · waiting on system').waitFor()

  assert.equal(await steps.getByText('Recovery required').count(), 0)
  assert.equal(await steps.locator('time').getAttribute('datetime'), admitted.at)

  const branch = { ...row(7, 'branch.selected', node, null), selected_targets: ['manual_review'] }
  show([row(9, 'node.skipped', peer, null), row(8, 'node.succeeded', node, null), branch])

  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await steps.getByText('manual_review').waitFor()

  assert.equal(await steps.first().locator('.event-targets').count(), 0)
  assert.equal(await steps.last().locator('.event-targets').textContent(), 'Branch target manual_review')
  await steps.getByRole('button', { name: 'Inspect step ' + peer }).press('Enter')
  const dialog = page.getByRole('dialog')

  assert.match(await dialog.locator('li:has(.source-marker)').textContent() ?? '', /node\.skipped Inspecting/u)
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'detached' })

  const attemptFailure = { ...row(9, 'attempt.failed', node, retry), reason: 'provider_limited' }
  const named = { ...admitted, node_path: 'classify' }
  const claimTime = '2026-12-16T08:59:58.123456Z'
  show([attemptFailure, { ...row(8, 'attempt.claimed', node, retry), at: claimTime }, named])

  await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
  await steps.getByText('Attempt failed').waitFor()

  assert(await steps.getByText('Elapsed 2s from claim').isVisible())
  assert.equal(await steps.locator('.step-path').innerText(), named.node_path)
  assert.equal(await steps.locator('.event-reason code').innerText(), attemptFailure.reason)
  const opener = steps.getByRole('button', { name: 'Inspect step ' + node })
  assert(await opener.evaluate(button => button.getAttribute('aria-describedby')?.split(' ')
    .map(id => document.getElementById(id)?.textContent).join(' ').includes('provider_limited')))

  for (const kind of ['attempt.retired', 'attempt.dispatcher_closed']) {
    show([row(9, kind, node, retry), row(8, 'attempt.claimed', node, retry), queued])

    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.locator('.history-list').getByText(kind).waitFor()

    assert(await steps.getByText('Finishing').isVisible())
    assert(await steps.getByText('Attempt closing').isVisible())
    assert.equal(await steps.locator('[data-state="queued"]').count(), 0)
  }
  for (const width of [1280, 320]) {
    await page.setViewportSize({ width, height: 900 })

    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  }
}

async function focusClearance(page: Page, account: Locator) {
  const steps = page.locator('.run-steps')
  const pairs = [
    [account, page.getByRole('button', { name: 'Sign out' }), 'top'],
    [page.locator('.run-ids summary'), page.getByRole('button', { name: 'Reload latest' }), 'top'],
    [steps.getByRole('button', { name: 'Inspect step ' + peer }), steps.getByRole('button', { name: 'Inspect step ' + node }), 'bottom'],
  ] as const
  await page.setViewportSize({ width: 320, height: 400 })
  for (const [previous, control, edge] of pairs) {
    const bounds = await control.evaluate(el => {
      const rect = el.getBoundingClientRect()
      return { top: rect.top + window.scrollY, bottom: rect.bottom + window.scrollY }
    })
    const offset = edge === 'top' ? bounds.top - 1 : bounds.bottom - 399
    await previous.focus()
    await page.evaluate(position => { window.scrollTo(0, position) }, offset)
    assert(await control.evaluate((el, side) => {
      const rect = el.getBoundingClientRect()
      return side === 'top' ? rect.top >= 0 && rect.top < 4 : rect.bottom > innerHeight - 4 && rect.bottom <= innerHeight
    }, edge))

    await page.keyboard.press('Tab')

    assert(await control.evaluate(el => {
      const rect = el.getBoundingClientRect()
      return el === document.activeElement && el.matches(':focus-visible') && rect.top >= 4 && rect.bottom <= innerHeight - 4
    }))
  }
}

async function inspectCost(page: Page, directory: string, account: Locator) {
  const url = origin + events + run + '/cost'
  const tree = costReport(run, first, retry)
  const step = tree.nodes[0]
  const [failure, success] = step.attempts
  assert(failure && success)
  const estimate = { completeness: 'partial', usd_estimate: '1.75', known_usd_estimate: '1.75' }
  const partial = { ...failure.cost, ...estimate, observation_gap_attempts: 1,
    models: failure.cost.models.map(model => ({ ...model, ...estimate, model: 'retry-model' })) }
  const total = { ...partial, usd_estimate: '2', known_usd_estimate: '2', models: [...failure.cost.models, ...partial.models] }
  const priced = { ...tree, cost: total, nodes: [{ ...step, cost: total, attempts: [failure, { ...success, cost: partial }] }] }
  const opener = page.getByRole('button', { name: 'Inspect step ' + node })
  const dialog = page.getByRole('dialog')
  const choose = (id: string) => dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: id }).press('Enter')
  const back = dialog.getByRole('button', { name: /Node instance/u })
  const cost = dialog.getByRole('region', { name: 'Attempt cost' })
  const show = cost.getByRole('button', { name: 'Show attempt cost' })
  const refresh = cost.getByRole('button', { name: 'Refresh cost' })
  let respond = (route: Route) => route.fulfill({ json: priced })
  await page.route(url, async (route, request) => {
    assert.equal(request.method(), 'GET')
    assert.equal(await request.headerValue('authorization'), null)
    await respond(route)
  })
  await page.setViewportSize({ width: 320, height: 900 })
  await page.emulateMedia({ colorScheme: 'dark' })
  await page.goto(origin + address)
  await page.getByText(/need transcript access/u).waitFor()
  const empty = { ...failure.cost, models: [], usd_estimate: '0', known_usd_estimate: '0', observed_at: null }
  const created = { ...failure, node_path: 'triage[0]', status: 'created', unsettled: true, cost: empty }
  const running = { ...created, node_path: 'triage[1]', node_instance_id: peer, attempt_id: retry, status: 'running' }
  const totals = { input_tokens: 0, cached_input_tokens: 0, cache_creation_tokens: 0, output_tokens: 0, reasoning_tokens: 0,
    unknown_token_fields: [] }
  const ledger = page.getByRole('region', { name: 'Run cost' })
  respond = route => route.fulfill({ json: { ...tree, cost: empty, token_totals: totals,
    nodes: [{ ...step, cost: empty, attempts: [created, running] }] } })

  if ((page.viewportSize()?.width ?? 1280) <= 640) await page.locator('#more-actions').press('Enter')
  await ledger.getByRole('button', { name: 'Show cost by attempt' }).press('Enter')
  await ledger.getByText('triage[1] #1 · running').waitFor()

  assert.match(await ledger.locator('.cost-total').innerText(), /No usage recorded yet/u)
  assert.equal(await ledger.locator('h3').innerText(), 'Step triage · No usage recorded yet')
  assert.match(await ledger.locator('.cost-attempt').first().innerText(), /Waiting for attempt to start/u)
  assert.match(await ledger.locator('.cost-attempt').last().innerText(), /No usage recorded yet/u)
  assert.doesNotMatch(await ledger.innerText(), /Estimated USD 0|complete usage coverage/u)
  const claimed = { ...created, status: 'claimed' }
  respond = route => route.fulfill({ json: { ...tree, cost: empty, token_totals: totals,
    nodes: [{ ...step, cost: empty, attempts: [claimed] }] } })

  await ledger.getByRole('button', { name: 'Refresh cost' }).press('Enter')
  await ledger.getByText('triage[0] #1 · claimed').waitFor()

  assert.match(await ledger.locator('.cost-total').innerText(), /No usage recorded yet/u)
  assert.match(await ledger.locator('.cost-attempt').innerText(), /resource release is unconfirmed/u)
  assert.doesNotMatch(await ledger.innerText(), /Waiting for attempt to start|Estimated USD 0/u)
  await ledger.getByRole('button', { name: 'Hide cost' }).press('Enter')
  respond = route => route.fulfill({ json: priced })
  await opener.press('Enter')

  await choose(first)
  await show.press('Enter')
  await cost.getByText('triage #1 · failed').waitFor()

  assert.match(await cost.innerText(), /Estimated USD 0\.25 · complete usage coverage/u)
  assert.doesNotMatch(await cost.innerText(), /1\.75|retry-model|Run total/u)
  assert.deepEqual(await cost.locator('dd').allTextContents(), ['120', '0', 'Unknown', '60', '30'])
  assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))
  await dialog.screenshot({ path: join(directory, 'attempt-cost-failed.png') })

  const hold = new AbortController()
  respond = async route => {
    if (!hold.signal.aborted) await once(hold.signal, 'abort')
    await route.fulfill({ json: tree })
  }
  const pending = page.waitForRequest(url)
  await refresh.press('Enter')
  const request = await pending
  const cancelled = page.waitForEvent('requestfailed', { predicate: read => read === request })

  try {
    await back.press('Enter')
    await cancelled
    await choose(retry)

    assert.equal(request.failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await dialog.locator('.cost-attempt').count(), 0)
    respond = route => route.fulfill({ json: priced })
    await show.press('Enter')
    await cost.getByText('triage #2 · succeeded').waitFor()
  } finally {
    hold.abort()
  }

  assert.match(await cost.innerText(), /Estimated USD 1\.75 · partial usage coverage/u)
  assert.doesNotMatch(await cost.innerText(), /failed|0\.25|example-model|Subscription/u)
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.emulateMedia({ colorScheme: 'light' })
  assert(await dialog.evaluate(element => element.scrollWidth <= element.clientWidth))
  await dialog.screenshot({ path: join(directory, 'attempt-cost-retry.png') })

  respond = route => route.fulfill({ json: tree })
  await refresh.press('Enter')
  await cost.getByText(/Subscription · no USD estimate/u).first().waitFor()

  assert.doesNotMatch(await cost.innerText(), /1\.75|0\.25/u)

  const subscription = { ...success.cost, completeness: 'partial' }
  respond = route => route.fulfill({ json: { ...tree, nodes: [{ ...step, attempts: [{ ...success, cost: subscription }] }] } })

  await refresh.press('Enter')
  await cost.getByText(/Subscription usage — tokens recorded/u).waitFor()

  assert(await cost.getByText(/Oldest observation/u).isVisible())
  respond = route => route.fulfill({ json: { ...tree,
    nodes: [{ ...step, attempts: [{ ...success, status: 'created', unsettled: true, cost: empty }] }],
  } })

  await refresh.press('Enter')
  await cost.getByText(/Waiting for attempt to start/u).waitFor()

  assert.doesNotMatch(await cost.innerText(), /Estimated USD 0|complete usage coverage/u)
  respond = route => route.fulfill({ json: { ...tree, cost: empty, token_totals: totals,
    nodes: [{ ...step, cost: empty, attempts: [{ ...success, status: 'cancelled', unsettled: true, cost: empty }] }] } })

  await refresh.press('Enter')
  await cost.getByText('triage #2 · cancelled').waitFor()

  assert.match(await cost.innerText(), /No usage recorded yet/u)
  assert.match(await cost.innerText(), /resource release is unconfirmed/u)
  assert.doesNotMatch(await cost.innerText(), /Waiting for attempt to start|Estimated USD 0|complete usage coverage/u)
  const missing = { ...success.cost, models: [], pricing_status: 'unpriced', completeness: 'unavailable',
    observed_at: null, missing_report_attempts: 1 }
  respond = route => route.fulfill({ json: { ...tree, nodes: [{ ...step, attempts: [{ ...success, cost: missing }] }] } })
  await refresh.press('Enter')
  await cost.getByText('USD unknown · unavailable usage coverage').waitFor()

  assert.match(await cost.innerText(), /Attempts missing reports · 1/u)

  for (const alternative of [{ ...success, attempt_id: unrelated }, { ...success, node_instance_id: peer }]) {
    respond = route => route.fulfill({ json: { ...tree, nodes: [{ ...step, attempts: [failure, alternative] }] } })

    await cost.getByRole('button', { name: 'Hide cost' }).press('Enter')
    await show.press('Enter')
    await cost.getByText(/missing from the run cost report/u).waitFor()

    assert.equal(await cost.locator('.cost-attempt').count(), 0)
  }

  respond = route => route.fulfill({ json: { ...tree, nodes: [{ ...step,
    attempts: [{ ...success, status: 'cancelled', cancel_cause: 'timeout', unsettled: true }],
  }] } })
  await refresh.press('Enter')
  await cost.getByText('Cancellation requested · timeout').waitFor()

  assert.match(await cost.innerText(), /Unsettled · resource release is unconfirmed/u)
  assert.equal(await cost.locator('[data-state="cancelled"]').count(), 1)
  respond = route => route.fulfill({ json: priced })
  await refresh.press('Enter')
  await cost.getByText('retry-model').waitFor()

  assert.doesNotMatch(await cost.innerText(), /Unsettled|Cancellation requested/u)

  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await show.waitFor()
  await page.getByText(/need transcript access/u).waitFor()

  assert.equal(await cost.locator('.cost-attempt').count(), 0)
  await show.press('Enter')
  await cost.getByText('retry-model').waitFor()

  await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
  await dialog.getByRole('button', { name: /Return to inspected event/u }).press('Enter')
  await show.waitFor()

  assert.equal(await cost.locator('.cost-attempt').count(), 0)
  await show.press('Enter')
  await cost.getByText('retry-model').waitFor()

  respond = route => route.fulfill({ json: { ...priced, run_id: other } })
  await refresh.press('Enter')
  await cost.getByText(/CLT003/u).waitFor()

  assert.equal(await cost.locator('.cost-attempt').count(), 0)
  respond = route => route.fulfill({ json: priced })
  await refresh.press('Enter')
  await cost.getByText('retry-model').waitFor()

  await dialog.getByRole('button', { name: 'Open run by ID' }).press('Enter')
  await page.getByLabel('Run ID in default').fill(other)
  await page.keyboard.press('Enter')
  await page.getByText('No events yet.').waitFor()
  await account.waitFor()

  assert.equal(await page.locator('.cost-attempt, dialog').count(), 0)

  await page.evaluate(() => { history.back() })
  await show.waitFor()

  assert.equal(await dialog.locator('.inspected-id').textContent(), retry)
  assert.equal(await cost.locator('.cost-attempt').count(), 0)

  await show.press('Enter')
  await cost.getByText('retry-model').waitFor()
  await cost.getByRole('button', { name: 'Hide cost' }).press('Enter')

  assert(await show.evaluate(button => button === document.activeElement))
  await page.keyboard.press('Escape')
  await page.locator('[data-inspect="Cost"]').waitFor({ state: 'attached' })
  await account.waitFor()

  assert(await opener.evaluate(button => button === document.activeElement))
  await opener.press('Enter')
  await choose(first)
  await show.press('Enter')
  await cost.getByText('triage #1 · failed').waitFor()
  respond = route => route.fulfill({ status: 403, json: { error: {
    code: 'API005', message: 'Forbidden', location: null, details: {}, request_id: 'req_denied', retryable: false,
  } } })

  await refresh.press('Enter')
  await page.getByText('API005').waitFor()
  await account.waitFor()

  assert.equal(await page.locator('dialog, .run-cost, .run-summary, .history-list').count(), 0)
  assert(await page.getByRole('heading', { name: 'Events', exact: true }).evaluate(element => element === document.activeElement))
}

async function checkReturnDenial(page: Page, opener: Locator, dialog: Locator) {
  const notice = page.locator('.history-notice')
  await opener.press('Enter')
  await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')
  await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
  await dialog.getByRole('button', { name: 'Earlier events' }).press('Enter')
  await dialog.getByText('Earlier page').waitFor()
  await page.evaluate(() => {
    const fetch = window.fetch.bind(window)
    window.fetch = async (input, init) => {
      const request = new Request(input, init)
      if (!request.url.includes('/events?')) return fetch(input, init)
      window.fetch = fetch
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          window.addEventListener('finish-denial', () => {
            controller.enqueue(new TextEncoder().encode(JSON.stringify({ error: {
              code: 'API005', message: 'private', location: null, details: {}, request_id: 'req_body', retryable: false,
            } })))
            controller.close()
          }, { once: true })
          request.signal.addEventListener('abort', () => { controller.error(new TypeError('Aborted')) }, { once: true })
        },
      })
      return new Response(body, { status: 403, headers: { 'Content-Type': 'application/json', 'X-Request-ID': 'req_held' } })
    }
  })

  await dialog.getByRole('button', { name: /Return to inspected event/u }).press('Enter')
  await notice.getByText('req_held').waitFor()
  await page.keyboard.press('Escape')

  assert.match(await notice.innerText(), /HTTP 403/u)
  assert.equal(await page.locator('dialog, .run-steps, .history-list, .run-summary, .run-destination').count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Reload latest' }).count(), 0)

  await page.evaluate(() => { window.dispatchEvent(new Event('finish-denial')) })
  await notice.getByText('API005').waitFor()
  await page.getByRole('button', { name: 'Account and access, operator' }).waitFor()

  assert.match(await notice.innerText(), /req_body/u)
  assert.doesNotMatch(await notice.innerText(), /private/u)

  await page.evaluate(() => {
    const fetch = window.fetch.bind(window)
    window.fetch = async (input, init) => {
      if (!new Request(input, init).url.includes('/events?')) return fetch(input, init)
      window.fetch = fetch
      await new Promise<void>(resolve => {
        window.addEventListener('late-denial', () => { resolve() }, { once: true })
        document.body.dataset.read = 'held'
      })
      const body = new ReadableStream<Uint8Array>({
        cancel() { document.body.dataset.read = 'cancelled' },
      })
      return new Response(body, { status: 403, headers: { 'Content-Type': 'application/json' } })
    }
    window.dispatchEvent(new Event('focus'))
  })
  await page.locator('body[data-read="held"]').waitFor()

  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await opener.waitFor()
  await page.evaluate(() => { window.dispatchEvent(new Event('late-denial')) })
  await page.locator('body[data-read="cancelled"]').waitFor()

  assert.equal(await notice.textContent(), '')
  assert(await page.locator('.history-list').getByText(queued.id).isVisible())
}

export async function runStepChecks(directory: string) {
  const owner = new Ownership()
  owner.origin = origin
  const diagnostics = new Diagnostics()
  const assets = join(webRoot, '../src/kora/api/static')
  const reads: string[] = []
  const session = new AbortController()
  let reviewer = true
  let reviewReads = 0
  let items = latest
  let previous = [earlier]
  let denied = false
  const returnRead = new AbortController()
  let holdReturn = false
  try {
    const browser = await owner.startBrowser()
    const context = await contextFor(browser, origin, diagnostics)
    const page = await context.newPage()
    const account = page.getByRole('button', { name: 'Account and access, operator' })
    const opener = page.getByRole('button', { name: 'Inspect step ' + node })
    const dialog = page.getByRole('dialog')
    await page.route(origin + '/**', async (route, request) => {
      const { pathname, search } = new URL(request.url())
      if (pathname === address) {
        await route.fulfill({ path: join(assets, 'index.html'), headers: {
          'Set-Cookie': '__Host-kora_csrf=' + 'a'.repeat(64) + '; Secure; Path=/; SameSite=Strict',
        } })
      } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(pathname)) {
        await route.fulfill({ path: join(assets, pathname) })
      } else if (pathname === '/api/v1/auth/current-session' && search === '?limit=100') {
        if (!session.signal.aborted) await once(session.signal, 'abort')
        await route.fulfill({ headers: reviewer ? { 'X-Kora-Inbox': 'default' } : {}, json: {
          owner: 'operator', approve: false, platform: false,
          items: [{ name: holdReturn && denied ? 'support' : 'default', transcripts: reviewer }],
          next_cursor: null, observed_at: observed,
        } })
      } else if (pathname === '/console/api/v1/namespaces/default/inbox/' + review.item.id) {
        reviewReads++
        await route.fulfill({ json: review })
      } else if (pathname === events + run + '/events') {
        reads.push(search)
        if (holdReturn && !returnRead.signal.aborted) await once(returnRead.signal, 'abort')
        if (denied) {
          await route.fulfill({ status: 403, json: { error: {
            code: 'API005', message: 'Forbidden', location: null, details: {}, request_id: 'req_denied', retryable: false,
          } } })
          return
        }
        const older = search === '?limit=20&cursor=older'
        await route.fulfill({ json: {
          ...eventGraph, observed_at: observed, next_cursor: older ? null : 'older', items: older ? previous : items,
        } })
      } else if (pathname === events + other + '/events' && search === '?limit=20') {
        await route.fulfill({ json: { ...eventGraph, observed_at: observed, next_cursor: null, items: [] } })
      } else {
        diagnostics.add('unexpected', 'request')
        await route.abort()
      }
    })

    const waiting = [row(7, 'approval.requested', node, null), row(6, 'node.waiting', node, null)]
    items = [row(9, 'run.future', null, null), row(8, 'node.waiting', peer, null), ...waiting,
      row(5, 'node.running', node.slice(0, -1) + 'A', first), row(4, 'node.skipped', node.slice(0, -1) + 'B', null),
      row(3, 'node.cancel_requested', node.slice(0, -1) + 'C', retry), row(2, 'node.future', node.slice(0, -1) + 'D', null)]
    await page.clock.install({ time: 1000 })
    await page.clock.pauseAt(5000)
    await page.goto(origin + address)
    await page.clock.runFor(10)
    await opener.press('Enter')
    await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

    assert.equal(await dialog.locator('.relation').count(), 0)

    await page.keyboard.press('Escape')
    session.abort()
    await page.getByRole('button', { name: 'Review in Inbox' }).waitFor()

    assert(await opener.evaluate(button => button === document.activeElement))

    await inspectStates(page, directory)
    const feedback = page.getByLabel('Feedback (optional)')
    await page.getByRole('button', { name: 'Review in Inbox' }).press('Enter')
    await feedback.fill('Check sources')

    await opener.press('Enter')
    await dialog.getByRole('button', { name: 'Close details' }).press('Enter')

    assert.equal(await feedback.inputValue(), 'Check sources')
    assert.equal(reviewReads, 1)
    assert.deepEqual(reads, ['?limit=20'])

    await feedback.press('Escape')

    assert(await page.getByRole('button', { name: 'Review in Inbox' }).evaluate(el => el === document.activeElement))
    previous = waiting
    await page.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await page.locator('.history-freshness[data-stale="false"]').waitFor()
    await page.getByRole('button', { name: 'Check for result' }).waitFor()

    assert(await page.locator('[data-shape="person"]').isVisible())
    assert.equal(await page.getByRole('button', { name: 'Review in Inbox' }).count(), 0)
    assert.equal(reviewReads, 1)
    previous = [earlier]
    items = [row(9, 'approval.requested', peer, null), row(8, 'node.waiting', peer, null), ...waiting]
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.getByText(/Several steps await review/u).waitFor()

    assert.equal(await page.locator('.run-steps [data-shape="person"]').count(), 2)
    assert.equal(await page.locator('.run-version [data-shape="person"]').innerText(), '2 steps waiting for review on this page')
    assert.equal(await page.getByRole('button', { name: 'Review in Inbox' }).count(), 0)
    assert.equal(reviewReads, 1)
    items = [row(8, 'approval.invalidated', node, null), ...waiting]
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.locator('.history-list').getByText('approval.invalidated').waitFor()

    assert.equal(await page.locator('[data-shape="person"]').count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Review in Inbox' }).count(), 0)
    items = [row(9, 'run.cancelled', null, null), ...waiting]
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.locator('.run-version [data-state="cancelled"]').waitFor()

    assert.equal(await page.getByText(/Cleanup may still be pending/u).count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Preview cancellation' }).count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Check for result' }).count(), 0)

    assert.equal(await page.locator('[data-shape="person"]').count(), 0)
    assert.equal(await page.getByRole('button', { name: 'Review in Inbox' }).count(), 0)
    items = [row(9, 'run.cancelled', null, null), row(8, 'attempt.cancel_requested', node, retry), queued]
    await page.getByRole('button', { name: 'Reload latest' }).click()
    await page.getByText(/Cleanup may still be pending/u).waitFor()
    items = [row(9, 'run.cancelled', null, null), row(8, 'attempt.cancelled', node, retry), queued]

    await page.getByRole('button', { name: 'Reload latest' }).click()
    await page.locator('.history-list').getByText('attempt.cancelled').waitFor()

    assert.equal(await page.getByText(/Cleanup may still be pending/u).count(), 0)
    await claimedSteps(page, events => { items = events })
    reviewer = false
    items = latest
    reads.length = 0
    await page.goto(origin + address)
    await page.clock.runFor(10)
    await page.getByText(/need transcript access/u).waitFor()
    await page.evaluate(async () => { await document.fonts.ready })
    assert.equal(await page.locator('.run-steps').getByText('Queued · waiting on system').count(), 2)
    assert.equal(await page.locator('.run-steps .step-claim').count(), 0)
    await focusClearance(page, account)
    for (const width of [1280, 320]) await inspectSteps(page, width, directory)

    assert.deepEqual(reads, ['?limit=20'])
    diagnostics.check()

    await opener.press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')
    await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
    await dialog.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await dialog.getByText('Earlier page').waitFor()

    assert.equal(await dialog.locator('.inspected-id').textContent(), retry)
    assert(await dialog.getByText('No events for this attempt on this page.').isVisible())
    assert.equal(await dialog.locator('.attempt-outcome-summary').count(), 0)
    assert.deepEqual(await dialog.locator('li code').allTextContents(), [])
    assert.deepEqual(await page.locator('.run-steps li code').allTextContents(), [node])

    await dialog.getByRole('button', { name: /Return to inspected event/u }).press('Enter')
    await dialog.getByRole('heading', { name: 'Attempt', exact: true }).waitFor()

    assert.equal(await dialog.locator('.inspected-id').textContent(), retry)
    assert.deepEqual(reads, ['?limit=20', '?limit=20&cursor=older', '?limit=20'])

    await dialog.getByRole('button', { name: 'Close details' }).press('Enter')
    await opener.waitFor()

    assert(await opener.evaluate(button => button === document.activeElement))

    await inspectAttemptOutcomes(page, events => { items = events }, reads)
    items = latest
    await page.getByRole('button', { name: 'Reload latest' }).click()
    await page.locator('.run-steps').getByText('Queued · waiting on system').first().waitFor()
    await page.clock.resume()

    await checkReturnDenial(page, opener, dialog)
    await page.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await page.locator('.history-list').getByText(earlier.id).waitFor()
    await opener.press('Enter')

    assert.equal(await dialog.locator('.history-freshness time').getAttribute('datetime'), observed)
    assert.match(await dialog.locator('.history-freshness').innerText(), /Earlier page/u)
    assert.deepEqual(await dialog.locator('.relation code').allTextContents(), [first])
    assert.equal(await dialog.locator('li:has(.source-marker) code').textContent(), earlier.id)

    await page.keyboard.press('Escape')
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.locator('.history-list').getByText(queued.id).waitFor()

    assert.equal(await dialog.count(), 0)

    await opener.press('Enter')
    items = [row(9, 'node.succeeded', node, retry), ...latest]
    const gate = new AbortController()
    const check = origin + events + run + '/events?limit=20'
    await page.route(check, async route => {
      if (!gate.signal.aborted) await once(gate.signal, 'abort')
      await route.fulfill({ json: { ...eventGraph, observed_at: observed, next_cursor: 'older', items } })
    })
    const stale = await page.evaluate(() => {
      window.dispatchEvent(new Event('focus'))
      return document.querySelectorAll('.history-freshness[data-stale="true"]').length
    })

    assert.equal(stale, 2)
    assert(await dialog.getByText(/Stale history/u).isVisible())
    assert(await dialog.getByRole('button', { name: /Inspect attempt/u }).first().isDisabled())
    gate.abort()
    await page.locator('.run-steps').getByText('Succeeded').waitFor()
    await page.unroute(check)
    await page.locator('.history-freshness').waitFor({ state: 'detached' })

    assert.equal(await page.locator('.history-freshness').count(), 0)

    assert.equal(await dialog.locator('li:has(.source-marker) strong').innerText(), 'node.succeeded')
    assert.equal(await dialog.locator('.inspected-id').textContent(), node)
    assert.deepEqual(await page.locator('.run-steps li code').allTextContents(), [node, peer])

    await page.keyboard.press('Escape')
    await opener.press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')
    assert.equal(await dialog.getByRole('button', { name: 'Follow this attempt' }).count(), 0)
    await page.keyboard.press('Escape')
    items = latest
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await page.locator('.run-steps').getByText('Succeeded').waitFor({ state: 'detached' })
    await opener.press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')
    await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
    items = [row(2, 'node.ready', peer, null)]
    await dialog.getByRole('button', { name: /Return to inspected event/u }).press('Enter')
    await page.getByText(/The selected step or attempt has changed/u).waitFor()

    assert.equal(await dialog.count(), 0)
    assert.equal(await opener.count(), 0)

    items = latest
    await page.getByRole('button', { name: 'Reload latest' }).press('Enter')
    await opener.press('Enter')
    await dialog.getByRole('button', { name: 'Open run by ID' }).press('Enter')
    await page.getByLabel('Run ID in default').fill(other)
    await page.keyboard.press('Enter')
    await page.getByText('No events yet.').waitFor()
    await account.waitFor()

    assert.equal(await page.locator('dialog, .run-steps').count(), 0)

    await page.evaluate(() => { history.back() })
    await dialog.getByRole('heading', { name: 'Node instance' }).waitFor()

    assert.equal(await dialog.locator('.inspected-id').textContent(), node)
    diagnostics.check()

    await page.keyboard.press('Escape')
    await opener.waitFor()
    await account.waitFor()

    assert(await opener.evaluate(button => button === document.activeElement))

    await opener.press('Enter')
    denied = true
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await page.getByText('API005').waitFor()
    await account.waitFor()

    assert.equal(await page.locator('dialog, .run-steps, .history-list').count(), 0)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])

    denied = false
    await page.getByRole('button', { name: 'Your session' }).click()
    await page.getByRole('button', { name: 'Open run by ID' }).click()
    await page.getByLabel('Run ID in default').fill(run)
    await page.keyboard.press('Enter')
    await account.waitFor()
    await opener.press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: retry }).press('Enter')
    await dialog.getByRole('button', { name: 'Follow this attempt' }).press('Enter')
    await dialog.getByRole('button', { name: 'Earlier events' }).press('Enter')
    await dialog.getByText('Earlier page').waitFor()
    holdReturn = true
    const url = origin + events + run + '/events?limit=20'
    const pending = page.waitForRequest(url)
    await dialog.getByRole('button', { name: /Return to inspected event/u }).press('Enter')
    const original = await pending

    assert(await dialog.getByText(/Stale history. Loading events/u).isVisible())
    assert.equal(await dialog.locator('.history-freshness time').getAttribute('datetime'), observed)
    const stopped = page.waitForEvent('requestfailed', { predicate: request => request === original })
    const replacement = page.waitForRequest(url)

    denied = true
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await stopped
    const recheck = await replacement
    const cancelled = page.waitForEvent('requestfailed', { predicate: request => request === recheck })
    await page.keyboard.press('Escape')
    await cancelled
    returnRead.abort()
    await page.getByText('This namespace is no longer in your session.').waitFor()

    assert.equal(original.failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(recheck.failure()?.errorText, 'net::ERR_ABORTED')
    assert.equal(await page.locator('dialog, .run-steps, .history-list, .run-destination').count(), 0)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'requestfailed', 'requestfailed'])
    await page.getByRole('button', { name: 'Your session' }).click()
    await page.getByRole('rowheader', { name: 'support' }).waitFor()
    assert.equal(await page.getByRole('rowheader', { name: 'default' }).count(), 0)

    denied = false
    holdReturn = false
    items = [row(9, 'node.running', node, retry), failed]
    await inspectCost(page, directory, account)

    assert.deepEqual(diagnostics.events.map(event => event.kind), [
      'http', 'console', 'requestfailed', 'requestfailed', 'requestfailed', 'http', 'console',
    ])
    await costFailureChecks(page, diagnostics, origin + events + run + '/cost')
    await context.close()
  } finally {
    returnRead.abort()
    session.abort()
    checkCleanup(await owner.close())
  }
}

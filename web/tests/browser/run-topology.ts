import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import type { Page } from 'playwright'
import { checkEventIds } from './event-ids.ts'
import { checkMappedAttempt } from './mapped-attempt.ts'
import { checkKeyboardFocus, type Diagnostics } from './page.ts'
import { checkJudgeSettings, checkReviewPhases, checkReviewRecovery } from './process-review.ts'
import {
  checkBenchmarkEvidenceLifecycle, checkBenchmarkHistory, checkBenchmarkScatter, checkInterruptedComparisons,
} from './run-benchmarks.ts'
import { costReport } from './run-cost.ts'
import { appearance, journey, origin, root } from './run-list.ts'
import {
  checkBindings, checkLargeMap, checkLongJoin, checkMapLabelsAndJoins, checkMapNavigation, checkMapViewport,
  checkMobileBack, checkUnchangedPlot,
} from './run-map.ts'
import { checkRunOverview } from './run-overview.ts'
import { saved } from './run-result.ts'
import { checkStepActionLayout, checkStepPaging } from './step-inspection.ts'
import {
  button, chain, extended, history, pagePath, pin, recorded, rootBody, row, run, topology, url, version,
} from './topology-fixture.ts'

export async function runTopologyChecks(output: string) {
  await journey('disabled', checkRecordedWaitReasons, true, true)
  for (const personal of [true, false]) {
    await journey('disabled', (page, diagnostics) => checkUnknownWait(page, diagnostics, personal), personal, true)
  }
  await journey('disabled', checkSignalWait, true, true)
  await journey('disabled', checkWaitTimeoutEvidence, true, true)
  await checkJudgeSettings(output)
  await checkReviewRecovery()
  await checkReviewPhases()
  await checkBenchmarkEvidenceLifecycle()
  await checkBenchmarkHistory()
  await checkStepActionLayout()
  await checkStepPaging()
  await checkRunOverview(output)
  await checkMappedAttempt()
  await checkEventIds(output)
  await checkBenchmarkScatter(output)
  await checkInterruptedComparisons()
  await checkFirstScreen(output)
  await checkEventDenial()
  await checkMissingGraph()
  await checkLongJoin(output)
  await checkBindings(output)
  await checkMobileBack(output)
  await checkMobileBack(output, true)
  await checkLargeMap(output)
  await checkMapViewport(output)
  await checkUnchangedPlot()
  await checkMapNavigation(output)
  await checkMapLabelsAndJoins()
  await journey('enabled', checkReviewNavigationAccess, false, true)
  await journey('enabled', checkInterruptedLaunch, false, true)
  await journey('disabled', (page, diagnostics) => checkBranchGraph(page, diagnostics, output), false, true)
  await journey('disabled', checkNestedGraphRecovery, false, true)
  await journey('disabled', checkGraphEventPages, false, true)
  await journey('disabled', checkGraphRevalidation, false, true)
  await journey('disabled', checkCancelledStepTiming, false, true)
  await journey('enabled', checkCommitReviewShortcut, false, true)
  await journey('disabled', checkSearchResultLimit, false, true)
  for (const pending of [false, true]) {
    await journey('disabled', (page, diagnostics) => checkSessionLossDuringListing(page, diagnostics, pending), false, true)
  }
}

function commandGraph(id: string) {
  return { nodes: [{ id, kind: 'command', body: null }], edges: [] }
}

async function checkUnknownWait(page: Page, diagnostics: Diagnostics, personal: boolean) {
  const items = [{ ...row(3, 'node.waiting', 'assemble', 1), reason: null },
    row(2, 'node.ready', 'assemble', 1), row(1, 'run.started')]
  const details = page.locator('.step-overview')
  await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
  await page.route(version, route => route.fulfill({ json: { ...topology, root: chain(['assemble']) } }))

  await page.goto(url)
  await details.waitFor()

  assert.match(await page.locator('#map-assemble').innerText(), /Waiting · reason unknown/u)
  assert.equal((await details.innerText()).includes('Another step may be using the worker.'), personal)
  assert.equal((await details.innerText()).includes('The local Team worker handles one attempt at a time.'), !personal)
  diagnostics.check()
}

async function checkRecordedWaitReasons(page: Page, diagnostics: Diagnostics) {
  const details = page.locator('.step-overview')
  const entries = page.getByRole('list', { name: 'Run events' })
  const root = commandGraph('assemble')
  await page.route(version, route => route.fulfill({ json: { ...topology, root } }))
  for (const [reason, explanation] of [
    ['concurrency_limit', 'A concurrency limit was reached.'],
    ['execution_recovery', 'An earlier attempt required recovery.'],
  ] as const) {
    const items = [{ ...row(3, 'node.waiting', 'assemble', 1), reason }, row(1, 'run.started')]
    const label = 'Recorded when the wait started · ' + reason
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))

    await page.goto(url)
    await details.waitFor()

    assert.equal(await entries.locator('.event-reason').innerText(), label)
    assert.equal(await details.locator('.event-reason').innerText(), label)
    assert((await details.innerText()).includes(explanation))
    assert.doesNotMatch(await details.innerText(), /Another step may be using the worker/u)
    assert.doesNotMatch(await page.locator('#map-assemble').innerText(), /reason unknown|review/u)
  }
  diagnostics.check()
}

async function checkSignalWait(page: Page, diagnostics: Diagnostics) {
  const items = [row(4, 'wait.opened', 'confirm_size', 2), row(3, 'node.waiting', 'confirm_size', 2),
    row(2, 'node.ready', 'confirm_size', 2), row(1, 'run.started')]
  const root = commandGraph('confirm_size')
  const details = page.locator('.step-overview')
  await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
  await page.route(version, route => route.fulfill({ json: { ...topology, root } }))

  await page.goto(url)
  await details.waitFor()

  assert.match(await details.innerText(), /This step opened an event wait/u)
  assert.doesNotMatch(await details.innerText(), /Another step may be using the worker/u)
  diagnostics.check()
}

async function checkWaitTimeoutEvidence(page: Page, diagnostics: Diagnostics) {
  const root = commandGraph('select_region')
  const end = { ...row(6, 'run.failed'), reason: 'command_failed' }
  const failure = { ...row(5, 'node.failed', 'select_region', 2), attempt_id: saved.attempt_id, reason: 'command_failed' }
  const expired = row(3, 'wait.timed_out', 'select_region', 2)
  const summary = page.locator('.result-status')
  const details = page.locator('.step-overview')
  let items: ReturnType<typeof row>[] = []
  await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
  await page.route(version, route => route.fulfill({ json: { ...topology, root } }))
  for (const [evidence, timedOut] of [
    [[expired], true],
    [[row(3, 'wait.timed_out', 'review_price', 1)], false],
    [[row(4, 'wait.resolved', 'select_region', 2), expired], false],
    [[], false],
  ] as const) {
    items = [end, failure, ...evidence, row(1, 'run.started')]

    await page.goto(url)
    await details.getByText('command_failed', { exact: true }).waitFor()
    await summary.getByText('command_failed', { exact: true }).waitFor()

    assert.equal((await summary.innerText()).includes('wait.timed_out'), timedOut)
    assert.equal((await details.innerText()).includes('A late signal cannot resume this step.'), timedOut)
  }
  diagnostics.check()
}

async function checkReviewNavigationAccess(page: Page, diagnostics: Diagnostics) {
  const session = origin + '/api/v1/auth/current-session?limit=100'
  const nav = page.getByRole('navigation', { name: 'Namespace pages' })
  const inbox = nav.getByRole('button', { name: 'Inbox' })
  const commits = nav.getByRole('button', { name: 'Commit reviews' })
  let review = true
  await page.route(session, route => route.fulfill({
    headers: review ? { 'X-Kora-Inbox': 'default' } : {},
    json: {
      owner: 'reviewer', approve: false, platform: false, observed_at: recorded,
      items: [{ name: 'default', transcripts: review }], next_cursor: null,
    },
  }))
  await page.route(origin + root + 'launchable-graphs?limit=100', route => route.fulfill({
    json: { items: [], next_cursor: null },
  }))
  await page.route(origin + root + 'runs?limit=50', route => route.fulfill({
    json: { items: [], observed_at: recorded, next_cursor: null },
  }))

  await page.goto(origin + '/console/session')
  await page.getByRole('button', { name: 'Graphs', exact: true }).click()
  await inbox.waitFor()
  await page.getByText(/No published graphs yet/u).waitFor()

  assert(await commits.isVisible())

  await nav.getByRole('button', { name: 'Runs' }).click()
  await commits.waitFor()
  const empty = page.getByText(/No runs in this namespace/u)
  await empty.waitFor()

  assert(await inbox.isVisible())

  review = false
  const result = page.waitForEvent('requestfinished', request => request.url() === session)
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await result
  await empty.waitFor()

  assert.equal(await inbox.count(), 0)
  assert.equal(await commits.count(), 0)
  diagnostics.check()
}

async function checkInterruptedLaunch(page: Page, diagnostics: Diagnostics) {
  const list = origin + root + 'launchable-graphs'
  const submission = origin + root + 'graphs/route_ticket/runs'
  const graph = { graph: pin.graph, number: 2, graph_version_id: pin.graph_version_id }
  const nav = page.getByRole('navigation', { name: 'Namespace pages' })
  const release = new AbortController()
  const pause = once(release.signal, 'abort')
  await page.route(list + '?limit=100', route => route.fulfill({ json: { items: [graph], next_cursor: null } }))
  await page.route(list + '/route_ticket', route => route.fulfill({
    headers: { 'X-Kora-Start': 'request' }, json: { ...graph, params_schema: { type: 'object', properties: {} } },
  }))
  await page.route(submission, async route => {
    await pause
    await route.fulfill({ status: 401, json: {} })
  })
  await page.goto(origin + '/console/session')
  await page.getByRole('button', { name: 'Graphs', exact: true }).click()
  await nav.getByRole('button', { name: 'Commit reviews' }).waitFor()
  await page.getByRole('button', { name: 'route_ticket Version 2' }).click()
  const pending = page.waitForRequest(submission)

  await page.getByRole('button', { name: 'Start run' }).click()
  const held = await pending
  const cancelled = page.waitForEvent('requestfailed', { predicate: request => request === held })

  assert(await nav.getByRole('button', { name: 'Runs' }).isDisabled())
  await page.route(origin + '/api/v1/auth/current-session?limit=100', route => route.fulfill({ status: 401, json: {} }))
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await page.getByRole('link', { name: 'Sign in with OIDC' }).waitFor()
  release.abort()

  assert(await page.getByText(/check whether it started before trying again/u).isVisible())
  assert.equal(await page.locator('.graph-parameters, [data-personal]').count(), 0)
  assert.equal((await cancelled).failure()?.errorText, 'net::ERR_ABORTED')
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'requestfailed'])
}

async function checkEventDenial() {
  await journey('disabled', async (page, diagnostics) => {
    const notice = page.locator('.history-notice')
    const reload = page.getByRole('button', { name: 'Reload latest' })
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    for (const trigger of ['focus', 'reload']) {
      await page.goto(url)
      await page.locator('#map-manual').waitFor()
      await page.route(pagePath, route => route.fulfill({ status: 403, contentType: 'application/json',
        headers: { 'X-Request-ID': 'req_denied' }, body: '{"private":' }), { times: 1 })

      if (trigger === 'focus') await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      else await reload.press('Enter')
      await notice.getByText('HTTP 403').waitFor()
      await page.getByRole('button', { name: 'Account and access, reviewer' }).waitFor()
      await page.evaluate(async () => { await document.fonts.ready })

      assert.match(await notice.innerText(), /don’t have access.*events/u)
      assert.match(await notice.innerText(), /req_denied/u)
      assert.doesNotMatch(await notice.innerText(), /private|CLT003/u)
      assert.equal(await page.locator('.graph-stage, .history-list, .run-inspections, .step-overview').count(), 0)
      assert.equal(await reload.count(), 0)
      assert.equal(await page.getByRole('button', { name: 'Retry page' }).count(), 0)
    }
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'http', 'console'])
  }, false, true)
}

async function checkMissingGraph() {
  await journey('disabled', async (page, diagnostics) => {
    const notice = page.locator('.graph-notice')
    const retry = page.getByRole('button', { name: 'Retry graph' })
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    for (const code of ['API001', 'malformed']) {
      await page.route(version, route => route.fulfill({ status: 404, json: code === 'API001' ? { error: {
        code, message: 'private', location: null, details: {}, request_id: 'req_missing', retryable: false,
      } } : {} }), { times: 1 })

      await page.goto(url)
      await notice.getByText(/Recorded events are still available/u).waitFor()
      await page.evaluate(async () => { await document.fonts.ready })

      assert.equal((await notice.innerText()).includes('may be an unpublished candidate'), code === 'API001')
      assert.doesNotMatch(await notice.innerText(), /private/u)
      assert.equal(await retry.count(), code === 'API001' ? 0 : 1)
      assert.equal(await page.locator('.history-list li').count(), history.items.length)
      if (code === 'API001') continue
      assert.match(await notice.innerText(), /CLT003/u)

      await retry.press('Enter')
      await page.locator('#map-manual').waitFor()

      assert.equal(await notice.count(), 0)
      assert.equal(await page.locator('.history-list li').count(), history.items.length)
    }
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'http', 'console'])
  }, false, true)
}

async function checkBranchGraph(page: Page, diagnostics: Diagnostics, output: string) {
  let reads = 0
  await page.route(pagePath, route => route.fulfill({ json: history }))
  await page.route(version, async (route, request) => {
    assert.equal(request.method(), 'GET')
    assert.equal(await request.headerValue('authorization'), null)
    assert.equal(request.postData(), null)
    reads++
    await route.fulfill({ json: topology })
  })
  const canvas = page.getByRole('region', { name: 'Graph canvas' })
  const details = page.locator('.step-overview')
  const rows = page.getByRole('list', { name: 'Run events' }).locator('li')

  await page.goto(url)
  await canvas.waitFor()

  assert.equal(reads, 1)
  assert.equal(await button(page, 'Account and access, reviewer, R').locator('bdi').innerText(), 'R')
  assert.equal(await canvas.locator('.map-node').count(), 4)
  assert.equal(await canvas.locator('path[data-wire]').count(), 4)
  assert.equal(await canvas.locator('.edge-label[data-wire="chosen"]').innerText(), 'Chosen')
  assert.equal(await canvas.locator('.edge-label[data-wire="skipped"]').innerText(), 'Skipped')
  assert.equal(await canvas.locator('[aria-pressed="true"] b').innerText(), 'manual')
  await details.locator('.instance-events summary').press('Enter')
  assert.match(await details.innerText(), /unknown_candidate_id/u)
  await details.locator('.instance-events summary').press('Enter')
  assert.match(await details.innerText(), /742 ms/u)
  assert.equal(await rows.count(), history.items.length)

  await checkBranchDecision(page)
  await page.locator('#map-route').press('Enter')
  await checkBranchDecision(page)
  assert.equal(await details.locator('.map-relation > b').evaluate(badge => getComputedStyle(badge).whiteSpace), 'nowrap')
  await page.locator('#map-manual').press('Enter')

  await checkAttemptAndEventFilter(page)
  await checkZoomAndFindStep(page)
  await checkGraphViewSwitch(page, output)
  assert.equal(reads, 1)
  diagnostics.check()
}

async function checkBranchDecision(page: Page) {
  const decision = button(page, 'View branch decision')
  const dialog = page.getByRole('dialog', { name: 'Node instance' })

  await decision.press('Enter')
  await dialog.waitFor()

  assert(await dialog.locator('.event-targets').getByText('manual').isVisible())
  await page.keyboard.press('Escape')
  await checkKeyboardFocus(decision)
}

async function checkAttemptAndEventFilter(page: Page) {
  const dialog = page.getByRole('dialog', { name: 'Node instance' })
  const canvas = page.getByRole('region', { name: 'Graph canvas' })
  const rows = page.getByRole('list', { name: 'Run events' }).locator('li')

  await button(page, 'Inspect step and attempts').press('Enter')
  await dialog.getByRole('button', { name: /Inspect attempt/u }).press('Enter')

  assert(await page.getByRole('dialog', { name: 'Attempt' }).isVisible())
  await page.keyboard.press('Escape')
  await checkKeyboardFocus(button(page, 'Inspect step and attempts'))

  await page.locator('.instance-events summary').press('Enter')
  await button(page, 'Only this step’s events').click()

  assert.equal(await rows.count(), 2)
  assert.match(await page.locator('.timeline-observed').innerText(), /2 of 8 on this page/u)
  assert.match(await page.locator('.event-filter').innerText(), /Inspect a step to follow an attempt/u)
  assert.equal(await canvas.locator('.map-node').count(), 4)
  await rows.first().getByRole('button', { name: /Event IDs/u }).click()
  assert.match(await rows.first().innerText(), new RegExp(saved.attempt_id, 'u'))

  await page.setViewportSize({ width: 1440, height: 900 })
  const inspect = rows.first().getByRole('button', { name: /Inspect step for/u })
  await inspect.press('Enter')

  assert(await dialog.evaluate(element => element.matches(':modal')))
  await page.keyboard.press('Escape')
  await checkKeyboardFocus(inspect)
  await button(page, 'Clear filter').click()
  assert.equal(await rows.count(), history.items.length)
  assert.doesNotMatch(await page.locator('.timeline-observed').innerText(), /of 8 on this page/u)
}

async function checkZoomAndFindStep(page: Page) {
  const canvas = page.getByRole('region', { name: 'Graph canvas' })
  const details = page.locator('.step-overview')

  await page.getByRole('combobox', { name: 'Graph links' }).selectOption('main')

  assert.equal(await canvas.locator('path[data-wire]').count(), 3)
  await page.getByRole('combobox', { name: 'Graph links' }).selectOption('all')
  const zoom = page.getByRole('button', { name: /^Actual size, current zoom /u })
  const initial = await zoom.innerText()
  await button(page, 'Zoom in').click()
  assert.notEqual(await zoom.innerText(), initial)
  assert(await canvas.evaluate(element => [
    { key: '0', metaKey: true }, { key: '=', ctrlKey: true }, { key: 'ArrowLeft', altKey: true },
  ].every(options => element.dispatchEvent(new KeyboardEvent('keydown', { ...options, bubbles: true, cancelable: true })))))
  await canvas.press('0')
  assert.equal(await zoom.innerText(), initial)

  for (let count = 0; count < 4; count++) await canvas.press('+')
  const inFrame = () => canvas.evaluate(element => {
    const outer = element.getBoundingClientRect()
    const inner = element.querySelector('#map-link')?.getBoundingClientRect()
    return inner && inner.left >= outer.left && inner.right <= outer.right
      && inner.top >= outer.top && inner.bottom <= outer.bottom
  })
  assert.equal(await inFrame(), false)

  await button(page, 'Find step').press('Enter')
  await page.getByRole('searchbox').fill('link')
  await page.getByRole('dialog').getByRole('button', { name: 'link' }).press('Enter')

  assert.equal(await details.locator('h2').innerText(), 'link')
  assert.match(await details.innerText(), /Skipped by/u)
  assert.equal(await inFrame(), true)
  await checkKeyboardFocus(details.locator('h2'))
  await button(page, 'Close step details').press('Enter')
  await checkKeyboardFocus(page.locator('#map-link'))
  await button(page, 'Find step').press('Enter')
  const search = page.getByRole('searchbox')
  await search.fill('unknown')
  await search.press('Enter')

  assert(await page.getByText('No matching steps in this graph.').isVisible())

  await page.keyboard.press('Escape')
  await checkKeyboardFocus(button(page, 'Find step'))
  await button(page, 'Find step').click()
  await button(page, 'Close search').click()
  assert(await button(page, 'Find step').evaluate(element => document.activeElement === element))
  await button(page, 'Find step').press('Enter')
  assert.equal(await search.inputValue(), '')
  await search.fill('  MaN ')
  await search.press('Enter')

  assert.equal(await details.locator('h2').innerText(), 'manual')
  await checkKeyboardFocus(details.locator('h2'))
}

async function checkGraphViewSwitch(page: Page, output: string) {
  const details = page.locator('.step-overview')

  await button(page, 'Steps').click()
  await page.locator('#map-manual').press('Enter')
  assert.equal(await details.locator('h2').innerText(), 'manual')
  await button(page, 'Graph').click()
  await appearance(page, output, 'graph-overlay')
  await page.locator('.map-steps').waitFor()
  assert.equal(await page.locator('.map-step').count(), 4)
  assert.match(await page.locator('#map-manual small').innerText(), /742 ms/u)

  await button(page, 'Graph').press('Enter')
  assert.equal(await page.locator('.zoom-level').innerText(), '100%')
  assert(await page.locator('#map-manual').evaluate(element => {
    const card = element.getBoundingClientRect()
    const plot = element.closest('.map-plot')?.getBoundingClientRect()
    return plot && card.left >= plot.left && card.right <= plot.right
  }))

  const fitsOnRequest = await button(page, 'Fit graph').evaluate(element => {
    if (!(element instanceof HTMLButtonElement)) throw new Error('Missing graph switch')
    element.click()
    return new Promise<boolean>(resolve => {
      requestAnimationFrame(() => {
        const canvas = document.querySelector('.map-canvas')?.getBoundingClientRect()
        const cards = Array.from(document.querySelectorAll('.map-node'), node => node.getBoundingClientRect())
        resolve(!!canvas && cards.length === 4 && cards.every(card => card.left >= canvas.left && card.right <= canvas.right))
      })
    })
  })

  assert(fitsOnRequest)
}

async function checkNestedGraphRecovery(page: Page, diagnostics: Diagnostics) {
  const nested = {
    ...topology, root: { nodes: [{ id: 'loop', kind: 'fan_out', body: 'work' }], edges: [] },
    subgraphs: { work: { nodes: [{ id: 'match', kind: 'agent', body: null }], edges: [] } },
  }
  let response: unknown = { ...topology, number: 3 }
  const mixed = {
    ...history, items: [
      row(9, 'run.failed'), row(8, 'node.failed', 'loop@2.match', 8),
      row(7, 'node.succeeded', 'loop@1.match', 7), row(6, 'node.failed', 'loop', 6),
    ],
  }
  const retry = page.getByRole('button', { name: 'Retry graph' })
  const selector = page.getByRole('combobox', { name: 'Graph body' })
  await page.route(pagePath, route => route.fulfill({ json: mixed }))
  await page.route(version, route => route.fulfill({ json: response }))

  await page.goto(url)
  await retry.waitFor()

  assert.equal(await page.locator('.graph-stage').count(), 0)
  assert.equal(await page.locator('.history-list li').count(), mixed.items.length)
  for (const broken of [
    { ...topology, graph: 'other' }, { ...topology, graph_version_id: 'gv_' + '0'.repeat(26) },
    { ...topology, root: { ...rootBody, nodes: [...rootBody.nodes, rootBody.nodes[0]] } },
    { ...topology, root: { ...rootBody, edges: [{ source: 'link', target: 'link', kinds: ['input'] }] } },
    { ...topology, root: { ...rootBody, edges: [{ source: 'missing', target: 'link', kinds: ['input'] }] } },
    { ...nested, subgraphs: {} }, { ...nested, subgraphs: { work: nested.root } },
  ]) {
    response = broken

    const reading = page.waitForResponse(version)
    await retry.click()
    await reading
    await retry.waitFor()

    assert.equal(await page.locator('.map-node').count(), 0)
  }
  response = nested

  await retry.click()
  await selector.selectOption('work')

  assert.match(await page.locator('#map-match').innerText(), /No event/u)
  await selector.selectOption('loop@1')
  assert.match(await page.locator('#map-match').innerText(), /Succeeded/u)
  await selector.selectOption('loop@2')
  assert.match(await page.locator('#map-match').innerText(), /Failed/u)
  assert.equal(await page.locator('#map-loop').count(), 0)

  const tree = costReport(run, saved.attempt_id, 'att_' + '1'.repeat(26))
  await page.route(origin + root + 'runs/' + run + '/cost', route => route.fulfill({ json: tree }))
  await page.setViewportSize({ width: 1001, height: 800 })
  await page.getByRole('button', { name: 'Show cost by attempt' }).click()
  await page.locator('.cost-total').waitFor()

  assert(await page.locator('.run-cost').evaluate(element => {
    const box = element.getBoundingClientRect()
    const tabs = document.querySelector('.graph-tabs')?.getBoundingClientRect()
    return tabs && box.top >= tabs.bottom && box.left === tabs.left && box.right <= innerWidth
  }))
  await page.getByRole('button', { name: 'Hide cost' }).click()
  assert.equal(await selector.inputValue(), 'loop@2')
  diagnostics.check()
}

async function checkGraphEventPages(page: Page, diagnostics: Diagnostics) {
  const latest = {
    ...history, next_cursor: 'history',
    items: [row(102, 'run.failed'), row(101, 'node.failed', 'manual', 4),
      ...Array.from({ length: 98 }, (_, i) => row(100 - i, 'run.observed'))],
  }
  const earlier = { ...history, items: [row(2, 'node.running', 'manual', 4), row(1, 'node.succeeded', 'match', 1)] }
  const records = page.getByRole('list', { name: 'Run events' }).locator('li')
  const links = page.getByRole('combobox', { name: 'Graph links' })
  let reads = 0
  await page.route(pagePath, async (route, request) => {
    const query = new URL(request.url()).searchParams
    assert.equal(query.get('limit'), '100')
    await route.fulfill({ json: query.has('cursor') ? earlier : latest })
  })
  await page.route(version, route => {
    reads++
    return route.fulfill({ json: extended })
  })

  await page.goto(url)
  await page.getByText('States from this event page').waitFor()

  assert.equal(await records.count(), 100)
  assert.match(await page.locator('#map-match').innerText(), /No event/u)
  assert.equal(await page.locator('path[data-wire]').count(), 6)
  await links.selectOption('main')
  assert.equal(await page.locator('path[data-wire]').count(), 4)
  await button(page, 'Zoom in').click()
  const scale = page.getByRole('button', { name: /^Actual size, current zoom /u })
  const zoom = await scale.innerText()
  await page.locator('.instance-events summary').press('Enter')
  await button(page, 'Only this step’s events').click()
  assert.equal(await records.count(), 1)

  await button(page, 'Earlier events').click()
  await page.locator('#map-match').getByText('Succeeded').waitFor()

  assert.equal(reads, 1)
  assert.equal(await links.inputValue(), 'main')
  assert.equal(await scale.innerText(), zoom)
  assert.equal(await records.count(), 2)
  assert.equal(await button(page, 'Clear filter').count(), 0)
  assert.match(await page.locator('#map-manual').innerText(), /Running/u)
  assert.equal(await page.locator('.edge-label').count(), 0)
  assert.match(await page.locator('.step-overview').innerText(), /Earlier page/u)
  await button(page, 'Reload latest').click()
  await page.locator('#map-manual').getByText('Failed').waitFor()
  assert.equal(await records.count(), 100)
  assert.equal(reads, 1)
  assert.equal(await scale.innerText(), zoom)
  diagnostics.check()
}

async function checkGraphRevalidation(page: Page, diagnostics: Diagnostics) {
  const rechecking = new AbortController()
  const held = once(rechecking.signal, 'abort')
  const proceed = new AbortController()
  const release = once(proceed.signal, 'abort')
  const retry = page.getByRole('button', { name: 'Retry graph' })
  const graph = page.locator('.graph-stage')
  let checks = 0
  await page.route(pagePath, route => route.fulfill({ json: history }))
  await page.route(version, async route => {
    if (++checks === 2) {
      rechecking.abort()
      await release
      await route.fulfill({ status: 404, headers: { 'X-Request-ID': 'req_topology' }, json: {
        error: { code: 'API001', message: 'Private detail', details: {}, request_id: 'req_source', location: null, retryable: false },
      } })
    } else await route.fulfill({ json: topology })
  })
  await page.goto(url)
  await graph.waitFor()

  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await held

  assert.equal(await graph.count(), 0)
  assert.equal(await page.locator('.step-overview').count(), 0)
  proceed.abort()
  await page.locator('.graph-notice').getByText(/Recorded events are still available/u).waitFor()
  assert.equal(await retry.count(), 0)
  assert.equal(await graph.count(), 0)
  assert.deepEqual(await page.locator('.graph-notice code').allTextContents(), ['req_topology', 'req_source'])
  assert.equal(await page.getByText('Private detail').count(), 0)
  assert.equal(await page.locator('.history-list li').count(), history.items.length)
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await graph.waitFor()
  assert.equal(checks, 3)
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
}

async function checkCancelledStepTiming(page: Page, diagnostics: Diagnostics) {
  const items = [
    { ...row(7, 'run.cancelled'), reason: 'cancelled' },
    { ...row(6, 'node.cancelled', 'manual', 3), reason: 'cancelled' },
    { ...row(5, 'node.succeeded', 'route', 2), at: '2026-12-16T09:00:00.123455Z' },
    row(4, 'node.running', 'route', 2),
    row(3, 'node.succeeded', 'match', 1),
    { ...row(2, 'node.running', 'match', 1), at: '2026-12-16T08:59:00.133456Z' },
  ]
  await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
  await page.route(version, route => route.fulfill({ json: topology }))

  await page.goto(url)
  await page.locator('#map-manual').click()

  const cancelled = page.locator('.history-list li').filter({ hasText: /\.cancelled/u })
  assert.equal(await cancelled.count(), 2)
  assert.deepEqual(await cancelled.locator('.event-actor').allTextContents(), ['scheduler (system)', 'scheduler (system)'])
  assert.equal(await cancelled.locator('.event-reason').count(), 0)
  assert.equal(await page.locator('#map-manual[aria-pressed="true"] .run-state').innerText(), 'Cancelled')
  assert.equal(await page.locator('.step-outcome .run-state').count(), 0)
  assert.equal(await page.locator('#map-route .node-duration').count(), 0)
  assert.equal(await page.locator('#map-match .node-duration').innerText(), '1.0 min')
  diagnostics.check()
}

async function checkCommitReviewShortcut(page: Page, diagnostics: Diagnostics) {
  const states = [
    row(5, 'approval.requested', 'approve', 6), row(4, 'node.waiting', 'approve', 6),
    row(3, 'node.waiting', 'system_wait', 5), row(2, 'node.failed', 'match', 2), row(1, 'node.succeeded', 'match', 1),
  ]
  const definition = {
    ...topology, root: { nodes: [
      { id: 'approve', kind: 'human_input', body: null }, { id: 'system_wait', kind: 'timer', body: null },
      { id: 'match', kind: 'agent', body: null },
    ], edges: [] },
  }
  const queue = page.getByRole('button', { name: 'Open commit reviews' })
  const reads: string[] = []
  await page.route(pagePath, route => route.fulfill({ json: { ...history, items: states } }))
  await page.route(version, route => route.fulfill({ json: definition }))
  await page.route(origin + root + 'inbox/bound**', async (route, request) => {
    reads.push(request.method())
    await route.fulfill({ json: { items: [], next_cursor: null } })
  })

  await page.goto(url)
  await queue.waitFor()

  assert.equal(await page.locator('.step-overview h2').innerText(), 'approve')
  assert.match(await page.locator('#map-approve').innerText(), /Waiting for review/u)
  assert.match(await page.locator('#map-system_wait').innerText(), /reason unknown/u)
  assert.match(await page.locator('#map-match').innerText(), /Multiple instances/u)
  assert.equal(await page.getByRole('button', { name: 'Open Inbox', exact: true }).count(), 0)
  assert.deepEqual(reads, [])

  await queue.press('Enter')
  await page.getByText('No commit reviews on this page.').waitFor()

  assert.deepEqual(reads, ['GET'])
  assert.equal(await page.locator('.graph-stage').count(), 0)
  diagnostics.check()
}

async function checkSearchResultLimit(page: Page, diagnostics: Diagnostics) {
  const nodes = Array.from({ length: 200 }, (_, index) => ({
    id: index === 199 ? 'step' : 'step_' + String(index), kind: 'command', body: null,
  }))
  const edges = nodes.slice(1).map(({ id }, index) => ({ source: 'step_' + String(index), target: id, kinds: ['control'] }))
  const last = page.locator('#map-step')
  const fits = async () => {
    await page.waitForFunction(() => {
      const outer = document.querySelector('.map-canvas')?.getBoundingClientRect()
      const first = document.getElementById('map-step_0')?.getBoundingClientRect()
      const end = document.getElementById('map-step')?.getBoundingClientRect()
      return outer && first && end && first.left >= outer.left && end.right <= outer.right
    })
  }
  await page.route(pagePath, route => route.fulfill({ json: { ...history, items: [row(1, 'run.started')] } }))
  await page.route(version, route => route.fulfill({ json: { ...topology, root: { nodes, edges } } }))

  await page.goto(url)
  await button(page, 'Actual size, current zoom 100%').waitFor()

  assert(await page.locator('#map-step_0').evaluate(element => {
    const plot = element.closest('.map-plot')?.getBoundingClientRect()
    const card = element.getBoundingClientRect()
    return plot && card.left >= plot.left && card.right <= plot.right
  }))

  await button(page, 'Fit graph').press('Enter')

  await fits()

  await button(page, 'Find step').press('Enter')

  assert.equal(await page.getByRole('dialog').getByRole('listitem').count(), 50)
  assert.match(await page.getByRole('dialog').innerText(), /Showing 50 of 200/u)

  const search = page.getByRole('searchbox')
  await search.fill('step')
  await search.press('Enter')
  await checkKeyboardFocus(page.locator('#step-title'))

  assert.equal(await page.locator('#step-title').innerText(), 'step')
  assert.equal(await button(page, 'Actual size, current zoom 100%').innerText(), '100%')
  assert(await last.evaluate(element => {
    const outer = element.closest('.map-canvas')?.getBoundingClientRect()
    const rect = element.getBoundingClientRect()
    return outer && rect.width >= 150 && rect.left >= outer.left && rect.right <= outer.right
  }))

  await button(page, 'Fit graph').click()

  await fits()
  diagnostics.check()
}

async function checkSessionLossDuringListing(page: Page, diagnostics: Diagnostics, pending: boolean) {
  const patches = origin + root + 'runs/' + run + '/patches'
  const release = new AbortController()
  const listing = pending ? page.waitForRequest(patches)
    : page.waitForEvent('requestfinished', request => request.url() === patches)
  const cancelled = pending && page.waitForEvent('requestfailed', request => request.url() === patches)
  if (pending) {
    await page.route(patches, async route => {
      if (!release.signal.aborted) await once(release.signal, 'abort')
      await route.fulfill({ json: { namespace: 'default', run_id: run, items: [], chunk: null } })
    })
  }
  await page.route(pagePath, route => route.fulfill({ json: history }))
  await page.route(version, async route => {
    await listing
    await route.fulfill({ status: 401, json: {} })
  })

  try {
    await page.goto(url)
    await page.getByRole('link', { name: 'Sign in with OIDC' }).waitFor()
    if (cancelled) assert.equal((await cancelled).failure()?.errorText, 'net::ERR_ABORTED')
  } finally {
    release.abort()
  }

  assert.equal(await page.locator('.graph-stage, .history-list, .run-patches, [data-personal]').count(), 0)
  assert.deepEqual(diagnostics.events.map(event => event.kind),
    pending ? ['http', 'console', 'requestfailed'] : ['http', 'console'])
}

export async function checkFirstScreen(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const finding = { path: ['run_id'], message: 'private-canary' }
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route =>
      route.fulfill({ status: 422, json: { error: { details: { errors: [finding] } } } }))
    await page.goto(url)
    await page.locator('#map-manual').waitFor()

    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText(/Ask an operator to check the saved event order/u).waitFor()

    assert.equal(await page.getByText(/private-canary|case pins/u).count(), 0)
    assert(await button('Refresh review').isEnabled())
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const owner = '01JCE8H63M86YBS2P0NN4R3JDR'
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const path = origin + root + 'runs/' + run
    const node = { ...row(3, 'node.succeeded', 'triage', 1), attempt_id: saved.attempt_id }
    const start = { ...row(1, 'run.started'), at: '2026-12-16T08:59:46.423456Z' }
    const items = [row(4, 'run.succeeded'), node, { ...node, id: row(2, 'node.running').id,
      kind: 'node.running', at: '2026-12-16T08:59:47.123456Z' }, start]
    let graph = 'ci_decision'
    let body = chain(['triage'])
    let records: (ReturnType<typeof row> & { reason?: string })[] = items
    let artifacts = 0
    await page.route(origin + '/api/v1/auth/current-session?**', route => route.fulfill({ json: {
      owner, approve: false, platform: false, observed_at: recorded, next_cursor: null, items: [{ name: 'default', transcripts: true }],
    } }))
    await page.route(pagePath, route => route.fulfill({ json: { ...history, graph, graph_version_number: 1, items: records } }))
    await page.route(origin + root + 'launchable-graphs/*/topology?**', route => route.fulfill({
      json: { ...topology, graph, number: 1, root: body },
    }))
    await page.route(path + '/result', route => route.fulfill({ json: { ...saved, node_path: 'triage',
      output: { decision: 'inspect_test', reason: 'The test timed out waiting for the worker.' } } }))
    await page.route(path + '/artifacts?**', route => {
      artifacts++
      return route.fulfill({ json: { items: [], observed_at: recorded, next_cursor: null } })
    })
    await page.goto(url)
    await page.locator('#map-triage').waitFor()
    await page.locator('#run-result').waitFor()
    await page.evaluate(async () => { await document.fonts.ready })

    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      for (const width of [320, 390, 640, 641, 760, 761, 768, 1000, 1001, 1023, 1024, 1279, 1280, 1440]) {
        await page.setViewportSize({ width, height: 844 })
        await page.locator(width <= 760 ? '.map-step' : '.map-node').waitFor()
        await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => { resolve() }))))

        assert.deepEqual(await page.evaluate(() => ['.run-version', '#map-triage', '.step-overview', '.result-status']
          .map(selector => document.querySelector<HTMLElement>(selector)?.innerText.match(/\bSucceeded\b/gu)?.length ?? 0)), [1, 1, 0, 0])
        assert.equal(await button('Find step').count(), 0)
        assert.equal(await page.locator('.run-tools').getByRole('button', { name: 'Sign out' }).count(), 0)
        assert.equal(await page.locator('.run-brand').getByRole('button', { name: 'Sign out' }).count(), 1)
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
        assert(await page.locator('.run-output pre').evaluate(el => el.getBoundingClientRect().top + 24 < innerHeight))
        const controls = page.locator('.run-tools button:visible')
        assert.equal(await controls.count(), width <= 640 ? 3 : 7)
        assert(await controls.evaluateAll(elements => {
          const boxes = elements.map(el => el.getBoundingClientRect())
          return Math.max(...boxes.map(box => box.top)) < Math.min(...boxes.map(box => box.bottom))
        }))
        if (width === 1280 || (width === 390 && colorScheme === 'light')) {
          await page.screenshot({ path: join(output, 'one-step-' + String(width) + '-' + colorScheme + '.png') })
        }
      }
    }
    assert.equal(await page.locator('.account bdi').innerText(), '')
    await button('Account and access, ' + owner).press('Enter')
    const modal = page.getByRole('dialog', { name: 'Account and access' })
    await modal.locator('summary').press('Enter')

    assert.equal(await modal.locator('.account-summary bdi').innerText(), owner)
    assert.equal(await button('Sign out').count(), 1)
    assert(await modal.getByRole('button', { name: 'Sign out' }).isVisible())
    await page.keyboard.press('Escape')
    await button('More').press('Enter')

    assert.equal(await button('Runs for this graph').count(), 1)
    assert.equal(await button('Open run by ID').count(), 1)
    assert.equal(await button('Task waits and process review').count(), 1)
    assert.equal(artifacts, 0)
    await page.keyboard.press('Escape')
    await checkKeyboardFocus(button('More'))
    await page.evaluate(() => {
      Object.defineProperty(navigator, 'clipboard', { value: {
        writeText: (value: string) => { document.body.dataset.copy = value; return Promise.resolve() },
      } })
    })
    await page.locator('.run-ids summary').press('Enter')

    assert.deepEqual(await page.locator('.run-ids code').allTextContents(), [run, pin.graph_version_id, saved.attempt_id])
    for (const [label, value] of [['run', run], ['version', pin.graph_version_id], ['final attempt', saved.attempt_id]] as const) {
      await button('Copy ' + label + ' ID').press('Enter')

      assert.equal(await page.locator('body').getAttribute('data-copy'), value)
    }

    graph = 'qa_type_check'
    body = chain(['validate'])
    records = [row(4, 'run.failed'), { ...node, kind: 'node.failed', node_path: 'validate', reason: 'artifact_invalid' }, start]
    await page.setViewportSize({ width: 1280, height: 844 })
    await page.emulateMedia({ colorScheme: 'light' })
    await page.reload()
    await page.locator('#map-validate').waitFor()
    await page.getByText('No saved result.').waitFor()
    await page.evaluate(async () => { await document.fonts.ready })

    assert.match(await page.locator('.step-overview').innerText(), /The step output failed validation. Check the run inputs and the step’s output schema./u)
    assert.equal(artifacts, 0)
    await page.screenshot({ path: join(output, 'failed-b15.png') })
    await button('Inspect step and attempts').press('Enter')
    await page.locator('#event-inspector').getByText(/The step output failed validation/u).waitFor()

    assert.equal(await page.getByText(/earlier summar/u).count(), 0)
    assert.equal(artifacts, 0)
    await button('Run artifacts').press('Enter')
    await page.getByText('No published artifacts on this page.').waitFor()

    assert.equal(artifacts, 1)
    await page.keyboard.press('Escape')
    const failure = { ...node, kind: 'node.failed', node_path: 'validate' }
    const attempt = { ...failure, id: row(2, 'attempt.failed').id, kind: 'attempt.failed', reason: 'artifact_invalid' }
    for (const evidence of [attempt, { ...attempt, attempt_id: 'att_' + '1'.repeat(26) },
      { ...attempt, node_path: 'unrelated', node_instance_id: 'node_' + '2'.repeat(26) }]) {
      records = [row(4, 'run.failed'), failure, evidence, start]
      await page.reload()
      await page.locator('#map-validate').waitFor()

      assert.equal(await page.locator('.step-actions p').innerText(), evidence === attempt
        ? 'The step output failed validation. Check the run inputs and the step’s output schema.'
        : 'Check the events for this step.')
      assert.equal(artifacts, 1)
    }

    records = [row(4, 'run.failed'), { ...failure, reason: 'missing_message_id' }, start]
    await page.reload()
    await page.locator('#map-validate').waitFor()

    assert.match(await page.locator('.step-overview').innerText(), /missing_message_id/u)
    assert.match(await page.locator('.step-actions p').innerText(), /A required ID is missing.*coverage/u)
    assert.equal(artifacts, 1)

    graph = 'release_checks'
    records = [row(4, 'run.failed'), failure, attempt, start]
    body = chain(['fetch', 'prepare', 'compile', 'lint', 'test', 'validate', 'publish', 'review', 'merge', 'report'])
    await page.reload()
    await page.locator('#map-validate').waitFor()
    await page.evaluate(async () => { await document.fonts.ready })

    assert.equal(await page.locator('.zoom-level').innerText(), '100%')
    assert.equal(await page.locator('#map-validate').getAttribute('aria-pressed'), 'true')
    await page.screenshot({ path: join(output, 'chain-100.png') })
    await button('Fit graph').press('Enter')
    await page.locator('.step-outcome .run-state').waitFor()

    assert(parseFloat(await page.locator('.zoom-level').innerText()) < 60)
    assert.equal(await page.locator('.step-outcome .run-state').innerText(), 'Failed')
    diagnostics.check()
  }, true, true, true)
}

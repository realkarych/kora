import assert from 'node:assert/strict'
import type { Page } from 'playwright'
import { checkKeyboardFocus, type Diagnostics } from './page.ts'
import { heldResponse } from './review-responses.ts'
import { journey, origin, root, withPatchListing } from './run-list.ts'
import { saved } from './run-result.ts'
import {
  button, chain, extended, history, pagePath, pin, recorded, row, run, topology, url, version,
} from './topology-fixture.ts'

export async function checkStepActionLayout() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const start = row(1, 'run.started')
    const failure = { ...row(4, 'node.failed', 'validate', 1), attempt_id: saved.attempt_id }
    const matching = { ...failure, id: row(3, 'attempt.failed').id, kind: 'attempt.failed', reason: 'harness_error' }
    const otherAttempt = { ...matching, id: row(2, 'attempt.failed').id, attempt_id: 'att_' + '1'.repeat(26), reason: 'artifact_invalid' }
    let records: unknown[] = [row(5, 'run.failed'), failure, matching, otherAttempt, start]
    let rootGraph = chain(['validate'])
    let actionRequests = 0
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items: records } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: rootGraph } }))
    await page.route(origin + root + 'runs/' + run + '/actions?**', route => {
      actionRequests += 1
      return route.fulfill({ json: { run_id: run, items: [], observed_at: recorded, next_cursor: null } })
    })
    async function loadStep(selector: '#map-validate' | '#map-verify', navigate = () => page.reload()) {
      await withPatchListing(page, navigate)
      await page.locator(selector).waitFor()
      await page.evaluate(async () => { await document.fonts.ready })
    }

    await loadStep('#map-validate', () => page.goto(url))

    const harnessGuidance = 'The attempt failed with a harness error. Check the attempt outcome and any available records for this step.'
    assert.equal(await page.locator('.step-actions p').innerText(), harnessGuidance)
    assert.equal(await page.locator('.step-actions').getByRole('button', { name: 'Check external actions', exact: true }).count(), 0)

    for (const width of [390, 320]) {
      await page.setViewportSize({ width, height: 844 })
      await button('Inspect step and attempts').press('Enter')
      const inspector = page.locator('#event-inspector')
      await inspector.locator('.step-actions p').waitFor()

      assert.equal(await inspector.locator('.step-actions p').innerText(), harnessGuidance)
      assert(await inspector.evaluate(element => {
        const text = element.querySelector('.step-actions > p')?.getBoundingClientRect()
        const buttons = Array.from(element.querySelectorAll('.step-actions > button')).map(item => item.getBoundingClientRect())
        const [firstButton, secondButton] = buttons
        if (!text || !firstButton || !secondButton || buttons.length !== 2) return false
        return text.bottom <= firstButton.top && text.bottom <= secondButton.top
          && Math.abs(firstButton.top - secondButton.top) <= 2
          && firstButton.right <= secondButton.left
          && element.scrollWidth <= element.clientWidth
      }))

      await inspector.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: 'att_' + '1'.repeat(26) }).press('Enter')
      assert.equal(await inspector.locator('.step-actions').count(), 0)
      await page.keyboard.press('Escape')
      await inspector.waitFor({ state: 'detached' })
    }

    records = [row(5, 'run.failed'), failure, { ...matching, attempt_id: 'att_' + '1'.repeat(26) }, start]
    await page.setViewportSize({ width: 1280, height: 844 })
    await loadStep('#map-validate')
    assert.equal(await page.locator('.step-actions p').innerText(), 'Check the events for this step.')

    records = [row(5, 'run.failed'), { ...failure, reason: 'missing_message_id' }, start]
    await page.setViewportSize({ width: 320, height: 844 })
    await loadStep('#map-validate')
    await button('Inspect step and attempts').press('Enter')
    const inspector = page.locator('#event-inspector')
    await inspector.locator('.step-actions p').waitFor()

    assert.match(await inspector.locator('.step-actions p').innerText(), /A required ID is missing.*coverage/u)
    assert(await inspector.evaluate(element => {
      const text = element.querySelector('.step-actions > p')?.getBoundingClientRect()
      const buttons = Array.from(element.querySelectorAll('.step-actions > button')).map(item => item.getBoundingClientRect())
      const [firstButton, secondButton] = buttons
      if (!text || !firstButton || !secondButton || buttons.length !== 2) return false
      return text.bottom <= firstButton.top && text.bottom <= secondButton.top
        && Math.abs(firstButton.top - secondButton.top) <= 2
        && firstButton.right <= secondButton.left
        && element.scrollWidth <= element.clientWidth
    }))

    const commandGuidance = 'The command exited with a nonzero status. Command output is not recorded in attempt trace. '
      + 'Review the command profile and code before reproducing manually in isolation using the recorded revision if present.'
    const processGuidance = 'The step process exited with a nonzero status. Check the step events and any saved records for this step.'
    const commandRoot = { nodes: [{ id: 'verify', kind: 'command', body: null }], edges: [] }
    const commandFailure = { ...row(4, 'node.failed', 'verify', 1), attempt_id: saved.attempt_id }
    const commandAttempt = { ...commandFailure, id: row(3, 'attempt.failed').id, kind: 'attempt.failed', reason: 'nonzero_exit' }
    const commandOther = { ...commandAttempt, id: row(2, 'attempt.failed').id, attempt_id: 'att_' + '1'.repeat(26), reason: 'artifact_invalid' }
    rootGraph = commandRoot
    records = [
      row(5, 'run.failed'),
      { ...commandFailure, reason: 'command_failed' },
      commandAttempt,
      commandOther,
      start,
    ]
    await page.setViewportSize({ width: 320, height: 844 })
    await loadStep('#map-verify')
    assert.equal(await page.locator('.step-actions p').innerText(), commandGuidance)
    await button('Inspect step and attempts').press('Enter')
    await inspector.locator('.step-actions p').waitFor()
    assert.equal(await inspector.locator('.step-actions p').innerText(), commandGuidance)
    assert(await inspector.evaluate(element => {
      const text = element.querySelector('.step-actions > p')?.getBoundingClientRect()
      const buttons = Array.from(element.querySelectorAll('.step-actions > button')).map(item => item.getBoundingClientRect())
      const [firstButton, secondButton] = buttons
      if (!text || !firstButton || !secondButton || buttons.length !== 2) return false
      return text.bottom <= firstButton.top && text.bottom <= secondButton.top
        && Math.abs(firstButton.top - secondButton.top) <= 2
        && firstButton.right <= secondButton.left
        && element.scrollWidth <= element.clientWidth
    }))
    await inspector.getByRole('button', { name: /Inspect attempt/u }).filter({ hasText: 'att_' + '1'.repeat(26) }).press('Enter')
    assert.equal(await inspector.locator('.step-actions').count(), 0)
    await page.keyboard.press('Escape')
    await inspector.waitFor({ state: 'detached' })

    const omittedReasonFailure: Record<string, unknown> = { ...commandFailure }
    delete omittedReasonFailure.reason
    for (const stepFailure of [{ ...commandFailure, reason: null }, omittedReasonFailure]) {
      records = [row(5, 'run.failed'), stepFailure, commandAttempt, start]
      await page.setViewportSize({ width: 1280, height: 844 })
      await loadStep('#map-verify')
      assert.equal(await page.locator('.step-actions p').innerText(), commandGuidance)
    }

    rootGraph = chain(['validate'])
    const agentOmittedFailure: Record<string, unknown> = { ...failure }
    delete agentOmittedFailure.reason
    for (const [agentFailure, expected] of [
      [{ ...failure, reason: null }, processGuidance],
      [agentOmittedFailure, processGuidance],
      [{ ...failure, reason: 'harness_error' }, 'Check the events for this step.'],
    ] as const) {
      records = [row(5, 'run.failed'), agentFailure, { ...matching, reason: 'nonzero_exit' }, start]
      await page.setViewportSize({ width: 1280, height: 844 })
      await loadStep('#map-validate')
      assert.equal(await page.locator('.step-actions p').innerText(), expected)
    }

    rootGraph = commandRoot
    for (const [caseRecords, expected, expectExternalActions] of [
      [
        [row(5, 'run.failed'), { ...commandFailure, reason: 'command_failed' }, { ...commandAttempt, reason: 'command_failed' }, start],
        'Check the events for this step.',
        true,
      ],
      [
        [row(5, 'run.failed'), { ...commandFailure, attempt_id: null, reason: 'command_failed' }, row(3, 'wait.timed_out', 'verify', 1), start],
        'The wait for an event timed out. A late signal cannot resume this step.',
        false,
      ],
      [
        [row(5, 'run.failed'), { ...commandFailure, reason: 'worker_shutdown' }, commandAttempt, start],
        'Check the events for this step.',
        false,
      ],
      [
        [row(5, 'run.failed'), { ...commandFailure, reason: 'command_failed' }, { ...commandAttempt, attempt_id: 'att_' + '1'.repeat(26) }, start],
        'Check the events for this step.',
        true,
      ],
    ] as const) {
      records = [...caseRecords]
      await page.setViewportSize({ width: 1280, height: 844 })
      await loadStep('#map-verify')
      assert.equal(await page.locator('.step-actions p').innerText(), expected)
      assert.equal(
        await page.locator('.step-actions').getByRole('button', { name: 'Check external actions', exact: true }).count(),
        expectExternalActions ? 1 : 0,
      )
      assert.equal(actionRequests, 0)
    }

    const actionsDialog = page.getByRole('dialog', { name: 'External actions' })
    await page.locator('.step-actions').getByRole('button', { name: 'Check external actions', exact: true }).click()
    await actionsDialog.getByText('No external actions recorded on this page.').waitFor()
    assert.equal(actionRequests, 1)
    await page.keyboard.press('Escape')
    await actionsDialog.waitFor({ state: 'detached' })
    assert(await button('Show external actions').evaluate(element => element === document.activeElement))

    await button('Inspect step and attempts').click()
    await inspector.locator('.step-actions').getByRole('button', { name: 'Check external actions', exact: true }).waitFor()
    assert.equal(actionRequests, 1)
    await inspector.locator('.step-actions').getByRole('button', { name: 'Check external actions', exact: true }).click()
    await inspector.waitFor({ state: 'detached' })
    await actionsDialog.getByText('No external actions recorded on this page.').waitFor()
    assert.equal(actionRequests, 2)
    await page.keyboard.press('Escape')
    await actionsDialog.waitFor({ state: 'detached' })
    diagnostics.check()
  }, false, true, true)

  await journey('disabled', async (page, diagnostics) => {
    const start = row(1, 'run.started')
    const commandFailure = { ...row(4, 'node.failed', 'verify', 1), attempt_id: saved.attempt_id, reason: 'command_failed' }
    const commandAttempt = { ...commandFailure, id: row(3, 'attempt.failed').id, kind: 'attempt.failed', reason: 'nonzero_exit' }
    const processGuidance = 'The step process exited with a nonzero status. Check the step events and any saved records for this step.'
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items: [row(5, 'run.failed'), commandFailure, commandAttempt, start] } }))
    await page.route(version, route => route.fulfill({ status: 404, json: { error: {
      code: 'API001', message: 'Not found.', location: null, details: {}, request_id: 'req_missing', retryable: false,
    } } }))
    await page.goto(url)
    await page.locator('.graph-notice').getByText(/Recorded events are still available/u).waitFor()
    const failedRow = page.getByRole('list', { name: 'Run events' }).locator('li').nth(1)
    await failedRow.getByRole('button', { name: /Inspect step for/u }).click()
    const inspector = page.locator('#event-inspector')
    await inspector.locator('.step-actions p').waitFor()
    assert.equal(await inspector.locator('.step-actions p').innerText(), processGuidance)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
  }, false, true, true)
}

async function checkUniquePagingNames(page: Page) {
  const duplicates = await page.evaluate(() => {
    const names = new Map<string, number>()
    for (const element of document.querySelectorAll<HTMLButtonElement>('button')) {
      if (element.closest('[hidden]') || getComputedStyle(element).display === 'none') continue
      const label = (element.getAttribute('aria-label') ?? element.textContent).replace(/\s+/gu, ' ').trim()
      if (!label) continue
      names.set(label, (names.get(label) ?? 0) + 1)
    }
    return Array.from(names.entries()).filter(([label, count]) =>
      count > 1 && ['Earlier event page', 'Latest event page', 'Earlier events', 'Reload latest', 'Latest events'].includes(label))
  })
  assert.deepEqual(duplicates, [])
}

function graphPosition() {
  return {
    zoom: document.querySelector('.zoom-level')?.textContent,
    transform: document.querySelector<HTMLElement>('.map-plane')?.style.transform,
  }
}

async function checkPagingControls(page: Page, earlier: 0 | 1, latest: 0 | 1) {
  assert.equal(await button(page, 'Earlier event page').count(), earlier)
  assert.equal(await button(page, 'Latest event page').count(), latest)
}

async function checkMobileStepPages(page: Page) {
  const title = page.locator('#step-title')
  const overview = page.locator('.step-overview')

  for (const width of [375, 320]) {
    await page.setViewportSize({ width, height: 667 })
    await page.locator('.map-steps').waitFor()
    await page.locator('#map-match').press('Enter')
    await button(page, 'Earlier event page').waitFor()
    assert.equal(await button(page, 'Steps').getAttribute('aria-pressed'), 'true')
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    assert(await overview.evaluate(element => element.scrollWidth <= element.clientWidth))

    await withPatchListing(page, () => button(page, 'Earlier event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('20 on this page').waitFor()
    assert.equal(await button(page, 'Steps').getAttribute('aria-pressed'), 'true')
    assert.equal(await title.innerText(), 'match')
    await checkKeyboardFocus(title)
    assert(await title.evaluate(element => {
      const rect = element.getBoundingClientRect()
      return rect.top >= 0 && rect.bottom <= innerHeight
    }))
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    assert(await overview.evaluate(element => element.scrollWidth <= element.clientWidth))

    await withPatchListing(page, () => button(page, 'Latest event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
    assert.equal(await button(page, 'Steps').getAttribute('aria-pressed'), 'true')
    assert.equal(await title.innerText(), 'match')
    await checkKeyboardFocus(title)
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  }
}

async function checkStepEventPages(page: Page, diagnostics: Diagnostics) {
  const title = page.locator('#step-title')
  const overview = page.locator('.step-overview')
  const records = page.getByRole('list', { name: 'Run events' }).locator('li')
  const links = page.getByRole('combobox', { name: 'Graph links' })
  const pageOne = {
    ...history,
    next_cursor: 'page-2',
    items: [
      row(131, 'run.failed'),
      row(130, 'node.failed', 'manual', 4),
      { ...row(129, 'attempt.claimed', 'route', 2), attempt_id: 'att_' + '2'.repeat(26) },
      row(128, 'node.succeeded', 'link', 30),
      row(127, 'node.succeeded', 'link', 31),
      ...Array.from({ length: 95 }, (_, index) => row(126 - index, 'run.observed')),
    ],
  }
  const pageTwo = {
    ...history,
    next_cursor: 'page-3',
    items: [
      row(31, 'node.running', 'manual', 4),
      row(30, 'node.succeeded', 'route', 2),
      ...Array.from({ length: 18 }, (_, index) => row(29 - index, 'run.observed')),
    ],
  }
  const pageThree = {
    ...history,
    next_cursor: null,
    items: [
      { ...row(11, 'node.succeeded', 'match', 1), attempt_id: saved.attempt_id },
      { ...row(10, 'node.running', 'match', 1), attempt_id: saved.attempt_id, at: '2026-12-16T08:59:59.000000Z' },
      ...Array.from({ length: 8 }, (_, index) => row(9 - index, 'run.observed')),
      row(1, 'run.started'),
    ],
  }
  const cursors: Array<string | null> = []
  let topologyReads = 0
  await page.route(pagePath, async (route, request) => {
    const query = new URL(request.url()).searchParams
    assert.equal(query.get('limit'), '100')
    const cursor = query.get('cursor')
    cursors.push(cursor)
    const body = cursor === 'page-2' ? pageTwo : cursor === 'page-3' ? pageThree : pageOne
    await route.fulfill({ json: body })
  })
  await page.route(version, route => {
    topologyReads++
    return route.fulfill({ json: extended })
  })

  await page.setViewportSize({ width: 1440, height: 900 })
  await withPatchListing(page, () => page.goto(url))
  await page.locator('#map-manual').waitFor()

  assert.equal(await records.count(), 100)
  assert.deepEqual(cursors, [null])
  await checkPagingControls(page, 0, 0)
  for (const [selector, explanation, earlier] of [
    ['#map-link', /Check individual instances in Events\./u, 0],
    ['#map-route', /No node state was recorded on this page\./u, 1],
    ['#map-match', /No update for this step on this page\./u, 1],
  ] as const) {
    await page.locator(selector).click()

    assert.match(await overview.innerText(), explanation, selector)
    await checkPagingControls(page, earlier, 0)
  }
  assert.equal(await button(page, 'Earlier events').count(), 1)
  await checkUniquePagingNames(page)

  await links.selectOption('main')
  await button(page, 'Zoom in').click()
  await button(page, 'Zoom in').click()
  await page.getByRole('region', { name: 'Graph canvas' }).press('ArrowRight')
  const beforeState = await page.evaluate(graphPosition)

  await withPatchListing(page, () => button(page, 'Earlier event page').press('Enter'))
  await page.locator('.timeline-observed').getByText('20 on this page').waitFor()

  assert.deepEqual(cursors, [null, 'page-2'])
  assert.equal(topologyReads, 1)
  assert.equal(await title.innerText(), 'match')
  assert.equal(await button(page, 'Graph').getAttribute('aria-pressed'), 'true')
  assert.equal(await links.inputValue(), 'main')
  assert.deepEqual(await page.evaluate(graphPosition), beforeState)
  await checkKeyboardFocus(title)
  assert(await title.evaluate(element => {
    const rect = element.getBoundingClientRect()
    return rect.top >= 0 && rect.bottom <= innerHeight
  }))
  await checkPagingControls(page, 1, 1)
  assert.equal(await button(page, 'Earlier events').count(), 1)
  await checkUniquePagingNames(page)

  await withPatchListing(page, () => button(page, 'Earlier event page').press('Enter'))
  await page.locator('#map-match').getByText('Succeeded').waitFor()

  assert.deepEqual(cursors, [null, 'page-2', 'page-3'])
  assert.equal(topologyReads, 1)
  assert.equal(await title.innerText(), 'match')
  await checkPagingControls(page, 0, 1)
  assert.equal(await button(page, 'Inspect step and attempts').count(), 1)
  await checkKeyboardFocus(title)
  assert.deepEqual(await page.evaluate(graphPosition), beforeState)

  await button(page, 'Inspect step and attempts').press('Enter')
  const inspector = page.locator('#event-inspector')
  await inspector.waitFor()
  await checkPagingControls(page, 0, 0)
  await page.keyboard.press('Escape')
  await inspector.waitFor({ state: 'detached' })
  assert.equal(await button(page, 'Latest event page').count(), 1)

  await withPatchListing(page, () => button(page, 'Latest event page').press('Enter'))
  await page.locator('.timeline-observed').getByText('100 on this page').waitFor()

  assert.deepEqual(cursors, [null, 'page-2', 'page-3', null])
  assert.equal(topologyReads, 1)
  assert.equal(await title.innerText(), 'match')
  await checkPagingControls(page, 1, 0)
  await checkKeyboardFocus(title)
  assert.deepEqual(await page.evaluate(graphPosition), beforeState)

  await checkMobileStepPages(page)
  diagnostics.check()
}

async function checkPendingStepPages(page: Page, diagnostics: Diagnostics) {
  const title = page.locator('#step-title')
  const activePageOne = {
    ...history,
    next_cursor: 'earlier-1',
    items: [
      { ...row(105, 'node.running', 'manual', 4), attempt_id: saved.attempt_id },
      ...Array.from({ length: 99 }, (_, index) => row(104 - index, 'run.observed')),
    ],
  }
  const activePageTwo = {
    ...history,
    next_cursor: null,
    items: [
      row(2, 'node.succeeded', 'match', 1),
      row(1, 'run.started'),
    ],
  }
  let pending: { cursor: string | null; response: ReturnType<typeof heldResponse> } | undefined
  let failStatus: 503 | 403 | null = null
  let requests = 0
  await page.clock.install({ time: 1000 })
  await page.route(pagePath, async (route, request) => {
    const cursor = new URL(request.url()).searchParams.get('cursor')
    requests++
    if (pending?.cursor === cursor) {
      const current = pending
      pending = undefined
      await current.response.wait()
    }
    if (cursor === 'earlier-1' && failStatus === 503) {
      failStatus = null
      await route.fulfill({ status: 503, json: { error: {
        code: 'API011', message: 'Required service is unavailable.', location: null, details: {}, request_id: 'req_step_fail', retryable: true,
      } } })
      return
    }
    if (cursor === 'earlier-1' && failStatus === 403) {
      failStatus = null
      await route.fulfill({ status: 403, headers: { 'X-Request-ID': 'req_step_denied' }, json: { error: {
        code: 'API005', message: 'Denied', location: null, details: {}, request_id: 'req_step_denied', retryable: false,
      } } })
      return
    }
    await route.fulfill({ json: cursor === 'earlier-1' ? activePageTwo : activePageOne })
  })
  await page.route(version, route => route.fulfill({ json: topology }))
  const during = (name: string, inspect: () => Promise<void>, click = false) => withPatchListing(page, async () => {
    const before = requests
    const response = heldResponse()
    pending = { cursor: name === 'Earlier event page' ? 'earlier-1' : null, response }
    try {
      if (click) await button(page, name).click()
      else await button(page, name).press('Enter')
      await response.started
      assert.equal(requests, before + 1)
      await inspect()
      assert.equal(requests, before + 1)
    } finally {
      response.release()
    }
  })
  const returnFromStep = async () => {
    await during('Latest event page', async () => {
      for (const selector of ['.graph-tabs', '.graph-stage', '.step-overview']) {
        assert.equal(await page.locator(selector).getAttribute('inert'), '')
      }
      const latest = button(page, 'Latest event page')
      assert.equal(await latest.getAttribute('aria-disabled'), 'true')
      for (const control of [latest, page.locator('#map-manual')]) {
        await control.evaluate(element => { if (element instanceof HTMLElement) element.click() })
      }
      assert.equal(await title.innerText(), 'match')
    })
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
    assert.equal(await page.locator('.graph-stage').getAttribute('inert'), null)
    assert.equal(await page.locator('.step-overview').getAttribute('inert'), null)
    await checkKeyboardFocus(title)
  }

  await page.setViewportSize({ width: 1280, height: 844 })
  await withPatchListing(page, () => page.goto(url))
  await page.locator('#map-manual').waitFor()
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000))

  await button(page, 'Inspect step and attempts').press('Enter')
  await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
  await button(page, 'Follow this attempt').press('Enter')
  await page.getByRole('heading', { name: 'Attempt history' }).waitFor()
  await checkPagingControls(page, 0, 0)
  await page.keyboard.press('Escape')
  await page.getByRole('heading', { name: 'Attempt history' }).waitFor({ state: 'detached' })

  await page.locator('#map-match').click()
  await button(page, 'Earlier event page').waitFor()

  await during('Earlier event page', async () => {
    assert.equal(await page.locator('.step-overview').getAttribute('inert'), '')
    assert.equal(await button(page, 'Earlier event page').getAttribute('aria-disabled'), 'true')
    await button(page, 'Earlier event page').evaluate(element => { if (element instanceof HTMLElement) element.click() })
  }, true)
  await page.locator('#map-match').getByText('Succeeded').waitFor()
  assert(await title.evaluate(element => {
    const rect = element.getBoundingClientRect()
    return element === document.activeElement && rect.top >= 4 && rect.bottom <= innerHeight - 4
  }))

  await returnFromStep()

  await page.setViewportSize({ width: 375, height: 667 })
  await page.locator('.map-steps').waitFor()
  await withPatchListing(page, () => button(page, 'Earlier event page').press('Enter'))
  await page.locator('#map-match').getByText('Succeeded').waitFor()
  await returnFromStep()

  await page.setViewportSize({ width: 1280, height: 844 })
  await page.locator('.map-canvas').waitFor()
  await during('Reload latest', async () => {
    assert.equal(await page.locator('.graph-stage').getAttribute('inert'), null)
    assert.equal(await page.locator('.step-overview').getAttribute('inert'), null)
    assert.equal(await page.locator('.refreshing').getAttribute('data-visible'), 'true')
  })
  await page.locator('.refreshing[data-visible="false"]').waitFor({ state: 'attached' })
  await checkKeyboardFocus(button(page, 'Reload latest'))

  await during('Earlier event page', () => button(page, 'Reload latest').focus())
  await page.locator('#map-match').getByText('Succeeded').waitFor()
  await checkKeyboardFocus(button(page, 'Reload latest'))

  await during('Latest event page', () => button(page, 'Reload latest').focus())
  await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
  await checkKeyboardFocus(button(page, 'Reload latest'))

  await withPatchListing(page, () => button(page, 'Earlier events').press('Enter'))
  await page.locator('#map-match').getByText('Succeeded').waitFor()
  await checkKeyboardFocus(button(page, 'Reload latest'))

  await withPatchListing(page, () => button(page, 'Reload latest').press('Enter'))
  await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
  await checkKeyboardFocus(button(page, 'Reload latest'))

  const polled = page.waitForResponse(pagePath)
  await page.clock.runFor(2500)
  await polled
  await page.locator('.refreshing[data-visible="false"]').waitFor({ state: 'attached' })
  await checkKeyboardFocus(button(page, 'Reload latest'))

  failStatus = 503
  await button(page, 'Earlier event page').press('Enter')
  await button(page, 'Retry page').waitFor()
  await checkKeyboardFocus(button(page, 'Retry page'))
  assert.equal(await button(page, 'Earlier event page').count(), 0)
  await withPatchListing(page, () => button(page, 'Retry page').press('Enter'))
  await page.locator('#map-match').getByText('Succeeded').waitFor()
  await checkKeyboardFocus(page.getByRole('heading', { name: 'Events' }))

  await withPatchListing(page, () => button(page, 'Latest event page').press('Enter'))
  await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
  await checkKeyboardFocus(title)

  failStatus = 403
  await button(page, 'Earlier event page').press('Enter')
  await page.locator('.history-notice').getByText('API005').waitFor()
  assert.match(await page.locator('.history-notice').innerText(), /don’t have access.*events/u)
  await checkPagingControls(page, 0, 0)
  assert.equal(await page.locator('.step-overview').count(), 0)
  assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'http', 'console'])
}

async function checkNestedStepPages(page: Page, diagnostics: Diagnostics) {
  const title = page.locator('#step-title')
  const selector = page.getByRole('combobox', { name: 'Graph body' })
  const nestedTopology = {
    ...topology,
    root: { nodes: [{ id: 'loop', kind: 'subgraph', body: 'retry' }], edges: [] },
    subgraphs: {
      retry: {
        nodes: [
          { id: 'draft', kind: 'agent', body: null },
          { id: 'review', kind: 'agent', body: null },
        ],
        edges: [{ source: 'draft', target: 'review', kinds: ['input'] }],
      },
    },
  }
  const callPageOne = {
    ...history,
    next_cursor: 'call-p2',
    items: [
      row(30, 'run.failed'),
      row(29, 'node.succeeded', 'loop@2.draft', 21),
      row(28, 'node.succeeded', 'loop', 1),
    ],
  }
  const callPageTwo = {
    ...history,
    next_cursor: 'call-p3',
    items: [
      row(20, 'node.failed', 'loop@1.review', 12),
      row(19, 'node.succeeded', 'loop@1.draft', 11),
    ],
  }
  const callPageThree = {
    ...history,
    next_cursor: null,
    items: [
      { ...row(10, 'node.succeeded', 'loop@2.review', 22), attempt_id: saved.attempt_id },
      row(1, 'run.started'),
    ],
  }
  await page.route(pagePath, async (route, request) => {
    const cursor = new URL(request.url()).searchParams.get('cursor')
    const body = cursor === 'call-p2' ? callPageTwo : cursor === 'call-p3' ? callPageThree : callPageOne
    await route.fulfill({ json: body })
  })
  await page.route(version, route => route.fulfill({ json: nestedTopology }))
  await page.route(origin + root + 'launchable-graphs/' + pin.graph, route => route.fulfill({
    headers: { 'X-Kora-Start': 'request' },
    json: { graph: pin.graph, number: 2, graph_version_id: pin.graph_version_id, params_schema: {} },
  }))
  const optionValues = () => selector.locator('option').evaluateAll(elements =>
    elements.map(element => (element as HTMLOptionElement).value))

  await page.setViewportSize({ width: 1280, height: 844 })
  await withPatchListing(page, () => page.goto(url))
  await selector.waitFor()
  await selector.selectOption('loop@2')
  await page.locator('#map-review').click()

  assert.equal(await selector.inputValue(), 'loop@2')
  assert.match(await page.locator('#map-draft').innerText(), /Succeeded/u)
  assert.match(await page.locator('#map-review').innerText(), /No event/u)
  assert.equal(await button(page, 'Earlier event page').count(), 1)

  await withPatchListing(page, () => button(page, 'Earlier event page').press('Enter'))
  await page.locator('.timeline-observed').getByText('2 on this page').waitFor()

  assert.equal(await selector.inputValue(), 'loop@2')
  assert.deepEqual(await optionValues(), ['', 'retry', 'loop@1', 'loop@2'])
  assert.equal(await title.innerText(), 'review')
  await checkKeyboardFocus(title)
  assert.match(await page.locator('#map-draft').innerText(), /No event/u)
  assert.match(await page.locator('#map-review').innerText(), /No event/u)
  await checkPagingControls(page, 1, 1)

  const session = origin + '/api/v1/auth/current-session?limit=100'
  await Promise.all([
    page.waitForEvent('requestfinished', request => request.url() === session),
    button(page, 'New run on default').press('Enter'),
  ])
  await button(page, 'Start run').waitFor()
  await withPatchListing(page, () => page.goBack())
  await page.locator('.timeline-observed').getByText('2 on this page').waitFor()
  await selector.waitFor()

  assert.equal(await selector.inputValue(), 'loop@2')
  assert.equal(await title.innerText(), 'review')
  assert.match(await page.locator('#map-review').innerText(), /No event/u)
  assert.equal(await button(page, 'Inspect step and attempts').count(), 0)

  await withPatchListing(page, () => button(page, 'Earlier event page').press('Enter'))
  await page.locator('#map-review').getByText('Succeeded').waitFor()

  assert.equal(await selector.inputValue(), 'loop@2')
  assert.deepEqual(await optionValues(), ['', 'retry', 'loop@2'])
  assert.equal(await title.innerText(), 'review')
  await checkKeyboardFocus(title)
  assert.match(await page.locator('#map-draft').innerText(), /No event/u)
  assert.equal(await button(page, 'Inspect step and attempts').count(), 1)
  await checkPagingControls(page, 0, 1)

  await withPatchListing(page, () => button(page, 'Latest event page').press('Enter'))
  await page.locator('.timeline-observed').getByText('3 on this page').waitFor()

  assert.equal(await selector.inputValue(), 'loop@2')
  assert.equal(await title.innerText(), 'review')
  await checkKeyboardFocus(title)
  assert.match(await page.locator('#map-draft').innerText(), /Succeeded/u)
  assert.match(await page.locator('#map-review').innerText(), /No event/u)
  await checkPagingControls(page, 1, 0)

  await withPatchListing(page, () => button(page, 'Earlier event page').press('Enter'))
  await page.locator('.timeline-observed').getByText('2 on this page').waitFor()
  await selector.selectOption('loop@1')

  assert.equal(await selector.inputValue(), 'loop@1')
  assert.deepEqual(await optionValues(), ['', 'retry', 'loop@1'])
  assert.match(await page.locator('#map-review').innerText(), /Failed/u)
  diagnostics.check()
}

export async function checkStepPaging() {
  await journey('disabled', checkStepEventPages, false, true)
  await journey('disabled', checkPendingStepPages, false, true)
  await journey('disabled', checkNestedStepPages, false, true)
}

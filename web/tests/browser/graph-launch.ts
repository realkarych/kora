import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import type { Page, Request, Route } from 'playwright'
import { evaluationChecks } from './evaluations.ts'
import { experimentChecks } from './experiments.ts'
import { candidateChecks } from './candidates.ts'
import { checkPhase } from './check-phase.ts'
import { boundInboxChecks } from './bound-inbox.ts'
import { personalInboxChecks } from './personal-inbox.ts'
import { runInspectionChecks } from './run-inspection.ts'
import { journey, origin, root, runListChecks } from './run-list.ts'
import { webRoot } from './build.ts'
import { inboxFocusChecks } from './inbox-focus.ts'
import { checkCleanup, Ownership } from './ownership.ts'
import { checkKeyboardFocus, contextFor, Diagnostics } from './page.ts'
import { events, nestedOutput, saved } from './run-result.ts'
import { checkSessionReturn, checkSessionRow } from './session-run.ts'

const list = root + 'launchable-graphs'
const graph = { graph: 'weekly_report', number: 7, graph_version_id: saved.graph_version_id }
const details = list + '/' + graph.graph
const start = root + 'graphs/' + graph.graph + '/runs'
const run = '/console/runs/default/' + saved.run_id
const session = '/console/session'
const assets = join(webRoot, '../src/kora/api/static')
const csrf = 'a'.repeat(64)
const card = { ...graph, params_schema: {
  type: 'object', required: ['messages'],
  properties: { messages: { type: 'array', description: 'Supply 1 to 1000 messages with id, customer_id and text.' } },
} }
const receipt = { outcome: 'accepted', status: 'pending', run_id: saved.run_id, graph_version_id: graph.graph_version_id }

const overlap = { outcome: 'skipped', reason: 'overlap', run_id: null }

type Release = typeof graph & { params_schema: object }
type Reply = Parameters<Route['fulfill']>[0]
type Submission = { key: string | null; body: string | null }

function releaseResponse(access = 'request', json: Release = card) {
  return { json, headers: { 'X-Kora-Start': access } }
}

async function publishReport(page: Page, read: () => Reply = releaseResponse) {
  await page.route(origin + list + '?**', route => route.fulfill({ json: { items: [graph], next_cursor: null } }))
  await page.route(origin + details, route => route.fulfill(read()))
}

async function openReportByKeyboard(page: Page) {
  await page.goto(origin + session)
  await page.getByRole('button', { name: 'default', exact: true }).press('Enter')
  await page.getByRole('button', { name: 'weekly_report Version 7', exact: true }).press('Enter')
}

async function inspect(page: Page) {
  await page.getByRole('button', { name: 'default' }).press('Enter')
  await page.getByText('No compatible graphs on this page.').waitFor()

  assert.equal(await page.getByText(/Choose a graph/u).count(), 0)
  assert.equal(await page.getByText('kora deploy').count(), 0)

  await page.getByRole('button', { name: 'Next page' }).press('Enter')
  await page.getByRole('button', { name: 'weekly_report Version 7' }).press('Enter')
}

async function appearance(page: Page, output: string) {
  await page.getByText('Published input schema').press('Enter')
  await page.evaluate(async () => { await document.fonts.ready })

  assert.deepEqual(JSON.parse(await page.locator('pre').innerText()), card.params_schema)
  assert(await page.getByText('Pinned version · v7').isVisible())
  assert(await page.getByText('Required', { exact: true }).isVisible())
  assert(await page.getByRole('form').getByText('Supply 1 to 1000', { exact: false }).isVisible())
  await page.keyboard.press('Tab')

  assert(await page.getByRole('region', { name: 'Published input schema' }).evaluate(el => el === document.activeElement))
  await responsive(page, output, 'launch')
}

async function responsive(page: Page, output: string, name: string) {
  for (const colorScheme of ['light', 'dark'] as const) {
    await page.emulateMedia({ colorScheme })
    for (const width of [1280, 768, 375, 320]) {
      await page.setViewportSize({ width, height: 900 })

      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      await page.screenshot({ path: join(output, `${name}-${colorScheme}-${String(width)}.png`), fullPage: true })
    }
  }
}

function refusal(status: number, code: string) {
  return { status, json: { error: {
    code, message: status === 401 ? 'Authentication is required.'
      : status === 503 ? 'Required service is unavailable.' : 'private details',
    location: null, details: {}, request_id: 'req_synthetic', retryable: false,
  } } }
}

async function checkLocalValidation(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const properties = {
      budget: { type: 'number', maximum: 50 }, ticket: { type: 'string', minLength: 2, maxLength: 5 },
      region: { type: 'string', enum: ['north', 'east'] }, seats: { type: 'integer', minimum: 1 },
      category: { type: 'string', enum: ['standard', 'suite'] }, large: { enum: ['x'.repeat(121)] },
      spacing: { type: 'string', enum: ['a  b', 'a   b'] }, mixed: { enum: [null, { size: 1 }] },
      rush: { type: 'boolean' }, teams: { type: 'array' }, options: { type: 'object' },
    }
    const params_schema = { required: ['budget', 'ticket', 'region', 'seats', 'rush'], properties, additionalProperties: false }
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const field = (name: keyof typeof properties) => page.getByRole('textbox', { name: new RegExp(name, 'u') })
    const errors = page.locator('.parameter-error')
    const submissions: (string | null)[] = []
    const invalid = refusal(422, 'API003')
    invalid.json.error.details = { field_path: 'params.teams', rule: 'minItems', expected: '1' }
    await publishReport(page, () => releaseResponse('request', { ...graph, params_schema }))
    await page.route(origin + start, (route, request) => {
      submissions.push(request.postData())
      return route.fulfill(invalid)
    })
    await page.setViewportSize({ width: 320, height: 256 })
    await openReportByKeyboard(page)
    await field('ticket').fill('"A"')
    await field('region').fill('"south"')
    await field('seats').fill('0')
    await field('rush').fill('"false"')
    await page.evaluate(async () => { await document.fonts.ready })

    await button('Start run').press('Enter')

    await checkKeyboardFocus(field('budget'))
    assert.equal(await page.getByRole('alert').innerText(), 'Check 5 fields before starting the run.')
    assert.deepEqual(await errors.allTextContents(), ['Enter a number.', 'Minimum length is 2.',
      'Choose "north" or "east".', 'Enter at least 1.', 'Enter true or false.'])
    assert(await errors.first().evaluate(error => error.getBoundingClientRect().bottom <= innerHeight))
    assert.equal(await page.locator('[aria-invalid="true"]').count(), 5)
    assert(await errors.evaluateAll(nodes => nodes.every(node => node.id && document.getElementById(node.id) === node
      && node.previousElementSibling?.getAttribute('aria-describedby')?.split(' ').includes(node.id))))
    assert.equal(submissions.length, 0)
    await page.screenshot({ path: join(output, 'launch-local.png') })

    await field('budget').fill('NaN')
    await field('ticket').fill('"ABCDEF"')
    await field('region').fill('"east"')
    await field('seats').fill('1.5')
    await field('rush').fill('false')
    await field('teams').fill('{}')
    await field('options').fill('{')

    await button('Start run').press('Enter')

    assert.deepEqual(await errors.allTextContents(), ['Enter a number.', 'Maximum length is 5.', 'Enter an integer.',
      'Enter a JSON array in square brackets.', 'Enter a JSON object with unique keys.'])
    assert.equal(submissions.length, 0)

    await field('budget').fill('50.5')
    await field('ticket').fill('"A😀BCD"')
    await field('seats').fill('1')
    await field('teams').fill('[]')
    await field('options').fill('{"count":9007199254740993}')

    await button('Start run').press('Enter')

    assert.deepEqual(await errors.allTextContents(), ['Enter at most 50.'])
    assert.equal(submissions.length, 0)

    await field('budget').fill('49.75')
    await field('category').fill('"deluxe"')
    await field('large').fill('1')
    await field('spacing').fill('"a b"')
    await field('mixed').fill('false')

    await button('Start run').press('Enter')

    await checkKeyboardFocus(field('category'))
    const fallback = 'Use one of the allowed values in the published schema.'
    assert.deepEqual(await errors.allTextContents(), ['Choose "standard" or "suite".', fallback, 'Choose "a  b" or "a   b".', fallback])
    assert.equal(await errors.nth(2).innerText(), 'Choose "a  b" or "a   b".')
    assert(await errors.first().evaluate(error => error.getBoundingClientRect().bottom <= innerHeight))
    assert.equal(submissions.length, 0)
    await page.screenshot({ path: join(output, 'launch-enum.png') })

    await field('category').fill('"suite"')
    await field('large').fill('')
    await field('spacing').fill('"a  b"')
    await field('mixed').fill('')

    await button('Start run').press('Enter')
    await page.getByText(/API003/u).waitFor()

    assert.equal(submissions.length, 1)
    assert(submissions[0]?.includes('"count":9007199254740993'))
    await checkKeyboardFocus(field('teams'))
    assert.equal(await field('teams').getAttribute('aria-invalid'), 'true')
    assert.equal(await field('budget').inputValue(), '49.75')
    assert(await page.getByText('Pinned version · v7').isVisible())
    assert.deepEqual(diagnostics.events.filter(event => event.kind === 'http').map(event => event.detail), ['422'])
    assert(diagnostics.events.every(event => event.kind === 'http' || event.kind === 'console'))
  })
}

async function checkParameterSources() {
  await journey('disabled', async (page, diagnostics) => {
    const properties = {
      cost: { type: ['number'] }, credit: { type: ['number', 'null'] }, budget: { type: 'integer' },
      limit: { type: 'integer', maximum: 'exactLimit' }, choice: { type: 'integer', enum: ['exactChoice'] },
      decimal: { type: 'number', enum: [9007199254740992] }, exponent: { type: 'number', enum: [9007199254740992] },
      ceiling: { type: 'integer', maximum: 1e23 },
    }
    const params_schema = { required: ['cost', 'credit'], properties }
    const release = JSON.stringify({ ...graph, params_schema })
      .replace('"exactLimit"', '9007199254740992').replace('"exactChoice"', '9007199254740993')
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const field = (name: string) => page.getByRole('textbox', { name: new RegExp(name, 'u') })
    const extra = field('Additional')
    const errors = page.locator('.parameter-error')
    const submissions: (string | null)[] = []
    await publishReport(page, () => ({
      headers: { 'X-Kora-Start': 'request' }, contentType: 'application/json', body: release,
    }))
    await page.route(origin + start, (route, request) => {
      submissions.push(request.postData())
      return route.fulfill({ json: overlap })
    })
    await openReportByKeyboard(page)

    await button('Start run').press('Enter')

    assert.deepEqual(await errors.allTextContents(), ['Enter a number.', 'Enter a number or null.'])

    await extra.fill('{"other":1}')

    assert.deepEqual(await errors.allTextContents(), ['Enter a number.', 'Enter a number or null.'])
    assert.equal(await field('cost').getAttribute('aria-invalid'), 'true')
    assert.equal(await field('credit').getAttribute('aria-invalid'), 'true')

    await extra.fill('{"credit":null}')

    assert.deepEqual(await errors.allTextContents(), ['Enter a number.'])
    assert.equal(await field('cost').getAttribute('aria-invalid'), 'true')
    assert.equal(await field('credit').getAttribute('aria-invalid'), 'false')

    await extra.fill('')
    await field('credit').fill('"oops"')

    await button('Start run').press('Enter')

    await checkKeyboardFocus(field('cost'))
    assert.deepEqual(await errors.allTextContents(), ['Enter a number.', 'Enter a number or null.'])
    assert.equal(submissions.length, 0)

    await field('cost').fill('1.25')
    await field('credit').fill('null')
    await field('limit').fill('9007199254740993')
    await field('choice').fill('9007199254740992')
    await extra.fill('{"budget":false}')

    await button('Start run').press('Enter')

    assert.deepEqual(await errors.allTextContents(), ['Enter at most 9007199254740992.',
      'Use 9007199254740993.', 'Enter an integer.'])
    assert.equal(await extra.getAttribute('aria-invalid'), 'true')
    assert.equal(submissions.length, 0)

    await field('limit').fill('')
    await field('choice').fill('9007199254740993')
    await field('budget').fill('3')
    await extra.fill('{"budget":4,"limit":9007199254740993}')

    await button('Start run').press('Enter')

    await checkKeyboardFocus(extra)
    assert.deepEqual(await errors.allTextContents(), ['Supply each parameter only once.'])
    assert.equal(submissions.length, 0)

    await field('cost').fill('1.5')

    assert.equal(await extra.getAttribute('aria-invalid'), 'true')

    await field('budget').fill('')

    assert.equal(await extra.getAttribute('aria-invalid'), 'false')
    assert.equal(await errors.count(), 0)

    await button('Start run').press('Enter')

    assert.deepEqual(await errors.allTextContents(), ['Enter at most 9007199254740992.'])
    assert.equal(submissions.length, 0)

    const additional = '{"budget":4,"limit":9007199254740992,"unknown":9007199254740995,"ceiling":100000000000000000000000}'
    await field('decimal').fill('9007199254740992.0')
    await field('exponent').fill('9.007199254740992e15')
    await extra.fill(additional)

    await button('Start run').press('Enter')
    await page.getByText(/Skipped because/u).waitFor()

    assert.equal(submissions.length, 1)
    assert(submissions[0]?.includes('"cost":1.5,"credit":null,"choice":9007199254740993,'
      + '"decimal":9007199254740992.0,"exponent":9.007199254740992e15,' + additional.slice(1)))
    diagnostics.check()
  })
}

async function refreshDuringStart() {
  for (const busy of [false, true]) {
    await journey('disabled', async (page, diagnostics) => {
      const next = { ...card, number: 8, graph_version_id: 'gv_' + '0'.repeat(26) }
      const headers = { 'X-Kora-Start': 'request' }
      const field = page.getByRole('textbox', { name: /messages/u })
      const button = (name: string) => page.getByRole('button', { name, exact: true })
      const requests: Submission[] = []
      const release = new AbortController()
      const held = once(release.signal, 'abort')
      let reads = 0
      await publishReport(page, () => ({ headers, json: ++reads === 1 ? card : next }))
      await page.route(origin + details + '?graph_version=' + graph.graph_version_id, route => route.fulfill({ headers, json: card }))
      await page.route(origin + start, async (route, request) => {
        requests.push({ body: request.postData(), key: await request.headerValue('idempotency-key') })
        await held
        await route.fulfill(busy && requests.length === 1 ? refusal(503, 'API011')
          : { json: overlap })
      })
      await page.goto(origin + session)
      await button('default').click()
      await button('weekly_report Version 7').click()
      await field.fill('[123]')
      const starting = page.waitForRequest(origin + start)
      await button('Start run').click()
      await starting

      await page.evaluate(() => {
        window.dispatchEvent(new Event('focus'))
        document.dispatchEvent(new Event('visibilitychange'))
      })
      const during = reads
      release.abort()
      await button('Switch to v8').waitFor()

      assert.equal(during, 1)
      assert.equal(reads, 2)
      assert.equal(requests.length, 1)
      assert.equal(await field.inputValue(), '[123]')
      await page.locator('[data-disclosure="version"] summary').press('Enter')
      assert.equal(await page.locator('.graph-version').innerText(), graph.graph_version_id)
      if (busy) {
        assert(await button('Retry same request').isVisible())
        assert(requests[0]?.key)

        await button('Retry same request').click()
        await page.getByText(/Skipped because/u).waitFor()

        assert.equal(requests.length, 2)
        assert.deepEqual(requests[1], requests[0])
        assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
      } else {
        assert(await page.getByText(/Skipped because/u).isVisible())
        diagnostics.check()
      }
    })
  }
}

async function rejectionAfterRefresh() {
  for (const scenario of ['invalid', 'unavailable', 'moved during start', 'moved during refresh']) {
    await journey('disabled', async (page, diagnostics) => {
      const button = (name: string) => page.getByRole('button', { name, exact: true })
      const field = page.getByRole('textbox', { name: /messages/u })
      const other = page.getByRole('textbox', { name: /topic/u })
      const alert = page.getByRole('alert')
      const properties = { ...card.params_schema.properties, topic: {}, region: {}, owner: {}, report: {} }
      const json = { ...card, params_schema: { ...card.params_schema, properties, additionalProperties: false } }
      const headers = { 'X-Kora-Start': 'request' }
      const invalid = refusal(422, 'API003')
      invalid.json.error.details = { field_path: 'params.messages', rule: 'minItems', expected: '1' }
      const submission = new AbortController()
      const refresh = new AbortController()
      const heldStart = once(submission.signal, 'abort')
      const heldRead = once(refresh.signal, 'abort')
      await publishReport(page, () => ({ headers, json }))
      await page.route(origin + start, async route => {
        await heldStart
        await route.fulfill(scenario === 'unavailable' ? refusal(503, 'API011') : invalid)
      })
      await page.setViewportSize({ width: 390, height: 740 })
      await openReportByKeyboard(page)
      await page.getByText('Published input schema').press('Enter')
      await field.fill('[]')
      await page.evaluate(async () => { await document.fonts.ready })
      await page.route(origin + details, async route => {
        await heldRead
        await route.fulfill({ headers, json })
      })

      await button('Start run').press('Enter')
      await page.getByText('Starting run…').waitFor()
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      if (scenario === 'moved during start') await other.focus()
      const reading = page.waitForRequest(origin + details)
      submission.abort()
      await reading
      if (scenario === 'moved during refresh') {
        await button('Back to graphs').press('Enter')
        await checkKeyboardFocus(button('Keep editing'))
        await page.keyboard.press('Escape')
      }
      refresh.abort()
      await alert.waitFor()

      if (scenario === 'moved during start') await checkKeyboardFocus(other)
      else if (scenario === 'moved during refresh') await checkKeyboardFocus(button('Back to graphs'))
      else {
        await checkKeyboardFocus(scenario === 'invalid' ? field : alert)
        assert(await alert.evaluate(element => element.getBoundingClientRect().top >= 0
          && element.getBoundingClientRect().bottom <= innerHeight))
      }
      assert.equal(await field.inputValue(), '[]')
      assert.equal(await field.getAttribute('aria-invalid'), String(scenario !== 'unavailable'))
      assert(await page.getByRole('region', { name: 'Published input schema' }).isVisible())

      await other.focus()
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      await alert.waitFor()

      await checkKeyboardFocus(other)
      assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
    })
  }
}

async function catalogBack() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const field = page.getByRole('textbox', { name: /messages/u })
    const empty = page.getByText(/No runs in this namespace/u)
    const retry = button('Retry same request')
    const invalid = refusal(422, 'API003')
    invalid.json.error.details = { field_path: 'params.messages', rule: 'minItems', expected: '1' }
    const submissions: Submission[] = []
    const stay = async () => {
      const prompt = page.waitForEvent('dialog')
      await page.evaluate(() => { history.back() })
      const dialog = await prompt
      await dialog.dismiss()
      return dialog.message()
    }
    await page.route(origin + root + 'runs?**', route => route.fulfill({
      json: { items: [], next_cursor: null, observed_at: '2026-12-16T09:00:00.123456Z' },
    }))
    await publishReport(page)
    await page.route(origin + start, async (route, request) => {
      submissions.push({ key: await request.headerValue('idempotency-key'), body: request.postData() })
      await route.fulfill(submissions.length === 1 ? invalid : submissions.length === 2 ? { status: 201, json: {} } : { json: receipt })
    })
    await page.goto(origin + session)
    await button('Runs').press('Enter')
    await empty.waitFor()
    await button('Graphs').press('Enter')
    await button('weekly_report Version 7').press('Enter')
    await field.fill('[]')
    await button('Start run').press('Enter')
    await page.getByText('API003').waitFor()

    const draft = await stay()

    assert.equal(draft, 'Discard unsaved parameter values?')
    assert.equal(await field.inputValue(), '[]')
    assert(await page.getByText('API003').isVisible())
    assert.equal(submissions.length, 1)

    page.once('dialog', dialog => dialog.accept())
    await page.goBack()
    await empty.waitFor()
    await page.goForward()
    await button('default').press('Enter')
    await button('weekly_report Version 7').press('Enter')

    assert.equal(await field.inputValue(), '')
    assert.equal(await retry.count(), 0)
    const messages = '[{"id":"private-draft"}]'
    await field.fill(messages)
    await button('Start run').press('Enter')
    await retry.waitFor()

    const uncertain = await stay()

    assert.match(uncertain, /lose the option to retry this request/u)
    assert.equal(await field.inputValue(), messages)
    assert(!await field.isEditable())
    assert.equal(submissions.length, 2)
    const key = submissions[1]?.key
    assert(key)
    assert(await page.evaluate(key => !localStorage.length && !sessionStorage.length
      && !JSON.stringify(history.state).includes('private-draft') && !JSON.stringify(history.state).includes(key), key))

    await retry.press('Enter')
    await page.getByRole('heading', { name: 'Run history', level: 1 }).waitFor()

    assert.equal(page.url(), origin + run)
    assert.equal(submissions.length, 3)
    assert.deepEqual(submissions[2], submissions[1])
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
  }, true)
}

async function changedDefault() {
  await journey('disabled', async (page, diagnostics) => {
    const next = { ...graph, number: 8, graph_version_id: 'gv_' + '0'.repeat(26), params_schema: {} }
    const headers = { 'X-Kora-Start': 'request' }
    const field = page.getByRole('textbox', { name: /messages/u })
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const requests: (string | null)[] = []
    let changed = false
    await publishReport(page, () => ({ headers, json: changed ? next : card }))
    await page.route(origin + details + '?graph_version=' + graph.graph_version_id, route => route.fulfill({ headers, json: card }))
    await page.route(origin + start, (route, request) => {
      requests.push(request.postData())
      return route.fulfill({ json: overlap })
    })
    await page.goto(origin + session)
    await button('default').click()
    await button('weekly_report Version 7').click()
    await field.fill('[{"id":"draft"}]')
    changed = true

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await button('Switch to v8').waitFor()

    assert.match(await page.getByRole('form').innerText(), /v8 is now the default.*pinned to v7/u)
    assert.equal(await field.inputValue(), '[{"id":"draft"}]')
    assert.deepEqual(requests, [])

    await button('Switch to v8').press('Enter')
    await button('Keep editing').press('Enter')
    await button('Start run on v7').click()
    await page.getByText(/Skipped because/u).waitFor()

    assert.deepEqual(requests, [JSON.stringify({ graph_version: graph.graph_version_id, params: { messages: [{ id: 'draft' }] } })])

    await button('Switch to v8').click()
    await button('Discard and leave').click()
    await page.getByText('Pinned version · v8').waitFor()

    assert.equal(await field.count(), 0)
    assert.equal(await page.getByRole('textbox').inputValue(), '')
    assert.equal(requests.length, 1)
    diagnostics.check()
  })
}

async function rejectionChecks(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const field = page.getByRole('textbox', { name: /messages/u })
    const alert = page.getByRole('alert')
    const invalid = refusal(422, 'API003')
    const expected = 'x'.repeat(120)
    invalid.json.error.details = { field_path: 'params.messages', rule: 'additionalProperties', expected }
    await publishReport(page)
    await page.route(origin + start, route => route.fulfill(invalid))
    await page.setViewportSize({ width: 320, height: 256 })
    await page.goto(origin + session)
    await page.getByRole('button', { name: 'default' }).press('Enter')
    await page.getByRole('button', { name: 'weekly_report Version 7' }).press('Enter')
    await field.fill('[{}]')
    await page.evaluate(async () => { await document.fonts.ready })

    await page.getByRole('button', { name: 'Start run' }).press('Enter')
    await alert.waitFor()

    assert.equal(await field.getAttribute('rows'), '6')
    await checkKeyboardFocus(field)
    const bounds = await field.boundingBox()
    assert(bounds && bounds.y >= 0)
    assert.equal(await alert.locator('bdi').textContent(), 'params.messages — additionalProperties (' + expected + ')')
    assert(await alert.evaluate(element => element.getBoundingClientRect().top >= 0
      && element.getBoundingClientRect().bottom <= innerHeight))
    await page.screenshot({ path: join(output, 'launch-rejected-array.png') })
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console'])
  })
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const ticket = page.getByRole('textbox', { name: /ticket/u })
    const alert = page.getByRole('alert')
    const submit = button('Start run')
    const params_schema = { required: ['ticket'], properties: { ticket: { type: 'string' } } }
    const invalid = refusal(422, 'API003')
    invalid.json.error.details = { field_path: 'params.ticket', rule: 'enum', expected: 'enum' }
    await publishReport(page, () => releaseResponse('request', { ...graph, params_schema }))
    const release = new AbortController()
    await page.route(origin + start, async route => {
      if (!release.signal.aborted) await once(release.signal, 'abort')
      await route.fulfill(invalid)
    })
    await page.setViewportSize({ width: 320, height: 256 })
    await openReportByKeyboard(page)
    await ticket.fill('"draft"')
    await page.evaluate(async () => { await document.fonts.ready })

    try {
      await submit.press('Enter')
      await page.getByText('Starting run…').waitFor()

      assert(await submit.evaluate(element => element === document.activeElement))
      assert.equal(await submit.getAttribute('aria-disabled'), 'true')
    } finally {
      release.abort()
    }
    await alert.waitFor()

    await checkKeyboardFocus(ticket)
    assert.equal(await ticket.getAttribute('aria-invalid'), 'true')
    assert.equal(await ticket.getAttribute('aria-describedby'), 'parameter-help input-error')
    assert.equal(await alert.getAttribute('id'), 'input-error')
    assert(await alert.evaluate(element => element.getBoundingClientRect().top >= 0
      && element.getBoundingClientRect().bottom <= innerHeight))
    assert.equal(await alert.locator('bdi').textContent(), 'params.ticket — enum')
    assert(await page.locator('.graph-toolbar span').evaluate(element => element.getBoundingClientRect().height <= 20))
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await page.screenshot({ path: join(output, 'launch-rejected.png') })
    invalid.json.error.details = { field_path: 'params.unknown', rule: 'required' }
    await ticket.fill('"revised"')

    assert.equal(await alert.count(), 0)
    assert.equal(await ticket.getAttribute('aria-invalid'), 'false')

    await submit.press('Enter')
    await alert.waitFor()

    await checkKeyboardFocus(alert)
    assert.equal(await page.locator('[aria-invalid="true"]').count(), 0)
    assert.equal(await ticket.inputValue(), '"revised"')
    await page.emulateMedia({ colorScheme: 'dark' })
    for (const exit of ['Runs', 'Switch namespace, default', 'Back to graphs']) {
      await ticket.fill('"private"')
      await button(exit).press('Enter')
      const prompt = page.getByRole('group', { name: 'Discard unsaved parameter values?' })
      const keep = prompt.getByRole('button', { name: 'Keep editing' })

      await checkKeyboardFocus(keep)
      if (exit === 'Back to graphs') await page.screenshot({ path: join(output, 'discard-draft-dark.png') })
      await page.keyboard.press('Enter')

      await checkKeyboardFocus(button(exit))
      assert.equal(await prompt.count(), 0)
      assert.equal(await ticket.inputValue(), '"private"')
      assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length
        && !JSON.stringify(history.state).includes('private')))

      if (exit === 'Runs') continue
      await button(exit).press('Enter')
      const discard = button('Discard and leave')
      if (exit === 'Back to graphs') await discard.press('Enter')
      else await checkSessionReturn(page, async () => {
        await discard.press('Enter')
        await button('default').press('Enter')
      })
      await button('weekly_report Version 7').press('Enter')

      assert.equal(await ticket.inputValue(), '')
    }
    await button('Back to graphs').press('Enter')
    await button('weekly_report Version 7').waitFor()

    assert.equal(await button('Keep editing').count(), 0)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'http', 'console'])
  })
}

async function reloadChecks() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const field = page.getByRole('textbox', { name: 'Parameters as a JSON object' })
    const reload = button('Reload graphs')
    const submissions: Submission[] = []
    const interrupt = async () => {
      await page.route(origin + details, route => route.fulfill(refusal(503, 'API011')), { times: 1 })
      await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      await reload.waitFor()
    }
    await publishReport(page, () => releaseResponse('request', { ...graph, params_schema: {} }))
    await page.route(origin + start, async (route, request) => {
      submissions.push({ key: await request.headerValue('idempotency-key'), body: request.postData() })
      await route.fulfill({ json: submissions.length === 1 ? {} : overlap })
    })
    await openReportByKeyboard(page)
    await field.fill('{"ticket":42}')
    await interrupt()

    await reload.press('Enter')
    await checkKeyboardFocus(button('Keep editing'))
    await page.keyboard.press('Escape')
    await checkKeyboardFocus(reload)
    await button('Recheck access').press('Enter')

    assert.equal(await field.inputValue(), '{"ticket":42}')
    await interrupt()
    await reload.press('Enter')
    await button('Discard and leave').press('Enter')
    await button('weekly_report Version 7').press('Enter')

    assert.equal(await field.inputValue(), '')
    await button('Start run').press('Enter')
    await button('Retry same request').waitFor()
    await interrupt()

    await reload.press('Enter')
    await button('Keep editing').press('Enter')
    await button('Recheck access').press('Enter')
    await button('Retry same request').press('Enter')
    await page.getByText(/Skipped because/u).waitFor()

    assert.equal(submissions.length, 2)
    assert.equal(submissions[0]?.key?.length, 36)
    assert.deepEqual(submissions[0], submissions[1])
    assert.deepEqual(diagnostics.events.map(event => event.kind), Array<string[]>(3).fill(['http', 'console']).flat())
  })
}

export async function checkStringQuoting() {
  await journey('disabled', async (page, diagnostics) => {
    const properties = {
      note: { type: 'string', minLength: 2 },
      optional_note: { type: ['string', 'null'] },
      mode: { type: 'string', enum: ['fast', 'slow'] },
      meta: { type: 'object' },
      raw: {},
    }
    const params_schema = { required: ['note'], properties }
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const field = (name: string) => page.getByRole('textbox', { name: new RegExp(`^${name}\\b`, 'u') })
    const quoteButtons = page.getByRole('button', { name: /Quote as JSON string/u })
    const submissions: (string | null)[] = []
    let detailReads = 0
    const release = new AbortController()
    const held = once(release.signal, 'abort')
    await publishReport(page, () => {
      detailReads++
      return releaseResponse('request', { ...graph, params_schema })
    })
    await page.route(origin + start, async (route, request) => {
      submissions.push(request.postData())
      await held
      await route.fulfill({ json: overlap })
    })
    await page.setViewportSize({ width: 320, height: 812 })
    await openReportByKeyboard(page)

    assert.equal(await quoteButtons.count(), 0)

    await field('optional_note').fill('plain')
    await field('mode').fill('fast')
    await field('meta').fill('plain')
    await field('raw').fill('plain')
    await field('Additional').fill('plain')

    assert.equal(await quoteButtons.count(), 0)

    await field('optional_note').fill('')
    await field('mode').fill('')
    await field('meta').fill('')
    await field('raw').fill('')
    await field('Additional').fill('')

    const spaced = '\u00a0"draft"'
    await field('note').fill(spaced)
    await button('Quote as JSON string for note').press('Enter')

    assert.equal(await field('note').inputValue(), JSON.stringify(spaced))
    assert.equal(await quoteButtons.count(), 0)

    await field('note').fill('  "valid"  ')

    assert.equal(await quoteButtons.count(), 0)

    const pasted = 'Line 1 "quoted"\nC:\\dir\\file\tend'
    await field('note').fill(pasted)

    assert.equal(await field('note').inputValue(), pasted)
    assert.equal(await quoteButtons.count(), 1)
    assert.equal(await quoteButtons.getAttribute('type'), 'button')
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)

    await button('Start run').press('Enter')

    assert.equal(await page.locator('.parameter-error').innerText(), 'Enter a string in double quotes.')
    assert.equal(await field('note').getAttribute('aria-invalid'), 'true')
    assert.equal(submissions.length, 0)

    await button('Quote as JSON string for note').press('Enter')

    assert.equal(await field('note').inputValue(), JSON.stringify(pasted))
    assert.equal(await quoteButtons.count(), 0)
    assert.equal(await page.locator('.parameter-error').count(), 0)
    assert.equal(await field('note').getAttribute('aria-invalid'), 'false')
    await checkKeyboardFocus(field('note'))
    assert.equal(submissions.length, 0)
    assert.equal(detailReads, 1)

    await field('note').fill('x')
    await button('Quote as JSON string for note').press('Enter')
    await button('Start run').press('Enter')

    assert.equal(await field('note').inputValue(), '"x"')
    assert.equal(await page.locator('.parameter-error').innerText(), 'Minimum length is 2.')
    assert.equal(submissions.length, 0)

    const quote = button('Quote as JSON string for note')
    await field('note').fill(pasted)
    await field('note').press('Tab')
    await checkKeyboardFocus(quote)
    const recheck = page.waitForResponse(origin + details)
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await recheck
    await quote.waitFor()

    await checkKeyboardFocus(quote)
    assert.equal(await field('note').inputValue(), pasted)
    assert.equal(detailReads, 2)
    assert.equal(submissions.length, 0)

    await quote.press('Enter')
    const starting = page.waitForRequest(origin + start)
    await button('Start run').press('Enter')
    await starting

    assert.equal(await quoteButtons.count(), 0)
    release.abort()
    await page.getByText(/Skipped because/u).waitFor()

    assert.equal(submissions.length, 1)
    assert.deepEqual(JSON.parse(submissions[0] ?? '{}'), {
      graph_version: graph.graph_version_id,
      params: { note: pasted },
    })
    assert.equal(detailReads, 2)
    diagnostics.check()
  })
}

const account = { owner: 'operator', approve: false, platform: false,
  items: [{ name: 'default', transcripts: true }], next_cursor: null, observed_at: '2026-12-16T09:00:00.123456Z' }
const empty = 'run_01JCE8H63M86YBS2P0NN4R3JDJ'
const monthly = { ...graph, graph: 'monthly_report', graph_version_id: 'gv_' + '2'.repeat(26) }
const messages = '[{"id":"M1","customer_id":"C1","text":"Late\\ndelivery"}]'

class PublishedGraphs {
  firstPage: { items: (typeof graph)[]; next_cursor: string | null } = {
    items: [{ ...graph, graph: 'daily_report' }, monthly, graph], next_cursor: 'more',
  }
  details: Reply | Promise<Reply> = releaseResponse()
  receipt: Reply = { status: 201, json: receipt }
  readonly submissions: Submission[] = []

  holdDetails(signal: AbortSignal, json: Release = card) {
    this.details = once(signal, 'abort').then(() => releaseResponse('request', json))
  }

  async startRun(route: Route, request: Request) {
    assert.equal(await request.headerValue('x-csrf-token'), csrf)
    assert.equal(await request.headerValue('content-type'), 'application/json')
    assert.equal(await request.headerValue('origin'), origin)
    this.submissions.push({ key: await request.headerValue('idempotency-key'), body: request.postData() })
    await route.fulfill(this.receipt)
  }
}

function pendingReview() {
  const item = {
    version: 1, question: 'Accept these classifications?', step: 'review', graph: graph.graph, agent: saved.node_path,
    deadline: new Date(Date.now() + 42 * 60000).toISOString().replace('Z', '000Z'), id: '01JCE8H63M86YBS2P0NN4R3JDQ',
    run_id: saved.run_id, graph_version_id: saved.graph_version_id, attempt_id: saved.attempt_id.slice(4),
    result_id: '01JCE8H63M86YBS2P0NN4R3JDP', session_id: '01JCE8H63M86YBS2P0NN4R3JDR',
    result_digest: 'a'.repeat(64), session_digest: 'b'.repeat(64), cost_digest: 'c'.repeat(64),
    source_digest: 'd'.repeat(64), schema_digest: 'e'.repeat(64), graph_digest: 'f'.repeat(64),
  }
  const revision = '0'.repeat(64)
  const cost = { version: 1, usd_estimate: null, pricing_status: 'not_billable', completeness: 'partial' }
  const historyPage = events(saved.run_id, false)
  const [approval, step, started] = historyPage.items
  assert(approval && step && started)
  const node = { node_instance_id: 'node_' + item.id, attempt_id: null }
  const waiting = { ...historyPage, items: [
    { ...approval, ...node, kind: 'approval.requested' }, { ...step, ...node }, started,
  ] }
  return { item, revision, cost, waiting }
}

class RunReview {
  readonly question = pendingReview()
  readonly answers: unknown[] = []
  granted = true
  history = events(saved.run_id, true)
  output: typeof saved.output | ReturnType<typeof nestedOutput> = saved.output

  async respond(route: Route, request: Request) {
    assert.equal(request.method(), 'POST')
    assert.equal(await request.headerValue('x-csrf-token'), csrf)
    assert.equal(await request.headerValue('origin'), origin)
    this.answers.push(request.postDataJSON())
    await route.fulfill(this.answers.length === 1 ? refusal(409, 'API006')
      : { json: { id: this.question.item.id, decision: 'approve', run_status: 'succeeded' } })
  }
}

async function serveOperatorConsole(page: Page, diagnostics: Diagnostics, graphs: PublishedGraphs, review: RunReview) {
  const { item, revision, cost, waiting } = review.question
  await page.route(origin + '/**', async (route, request) => {
    const url = new URL(request.url())
    const path = url.pathname + url.search
    assert.equal(await request.headerValue('authorization'), null)
    if (path === session || path === run) {
      await route.fulfill({ path: join(assets, 'index.html'), headers: {
        'Set-Cookie': '__Host-kora_csrf=' + csrf + '; Secure; Path=/; SameSite=Strict',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src data:; form-action 'none'",
      } })
    } else if (/^\/assets\/[\w.-]+\.(?:js|css|woff2)$/u.test(path)) {
      await route.fulfill({ path: join(assets, path) })
    } else if (path === '/api/v1/auth/current-session?limit=100') {
      await route.fulfill({ headers: review.granted ? { 'X-Kora-Inbox': 'default' } : {}, json: account })
    } else if (path === '/api/v1/auth/session' && request.method() === 'DELETE') {
      await route.fulfill({ status: 204 })
    } else if (path === root + 'inbox') {
      await route.fulfill({ json: { items: [item], next_cursor: null } })
    } else if (path === root + 'inbox/' + item.id) {
      await route.fulfill({ json: { item, revision, result: { ...saved, output: review.output }, cost } })
    } else if (path === root + 'inbox/' + item.id + '/respond') {
      await review.respond(route, request)
    } else if (path === start && request.method() === 'POST') {
      await graphs.startRun(route, request)
    } else {
      assert.equal(request.method(), 'GET')
      assert((await request.headerValue('cookie'))?.includes('__Host-kora_session=synthetic'))
      if (path === list + '?limit=100') await route.fulfill({ json: graphs.firstPage })
      else if (path === list + '?limit=100&cursor=more') await route.fulfill({ json: { items: [graph], next_cursor: null } })
      else if (path === details) await route.fulfill(await graphs.details)
      else if (path === root + 'runs/' + saved.run_id + '/events?limit=20') {
        await route.fulfill({ json: review.history })
      } else if (path === root + 'runs/' + empty + '/events?limit=20') {
        await route.fulfill({ json: { ...waiting, items: [] } })
      } else if (path === root + 'runs/' + saved.run_id + '/result') await route.fulfill({ json: saved })
      else { diagnostics.add('unexpected', 'request'); await route.abort() }
    }
  })
}

function launchForm(page: Page) {
  return {
    field: page.getByRole('textbox', { name: /messages/u }),
    send: page.getByRole('button', { name: 'Start run' }),
    retry: page.getByRole('button', { name: 'Retry same request' }),
    back: page.getByRole('button', { name: 'Back to graphs' }),
    select: page.getByRole('button', { name: 'weekly_report Version 7' }),
    reload: page.getByRole('button', { name: 'Reload graphs' }),
  }
}

async function recheckOnFocus(page: Page, url: string) {
  const refreshed = page.waitForResponse(url)
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await refreshed
}

async function reopenMessages(page: Page, graphs: PublishedGraphs) {
  const { back, select, field } = launchForm(page)
  graphs.details = releaseResponse()

  await back.click()
  await select.click()
  await field.fill(messages)
}

async function expectLaunchCleared(page: Page) {
  const { field, retry, send } = launchForm(page)

  assert.equal(await field.count(), 0)
  assert.equal(await retry.count(), 0)
  assert.equal(await send.count(), 0)
}

async function expectUnconfirmedSignOut(page: Page) {
  assert.equal(await page.locator('[data-personal]').count(), 0)
  assert(await page.getByText(/check whether it started/u).isVisible())
}

async function recoverCatalog(page: Page, graphs: PublishedGraphs) {
  const { reload, select } = launchForm(page)

  await page.goto(origin + session)
  await page.getByRole('button', { name: 'default' }).press('Enter')
  await page.locator('.graph-catalog [role="alert"], .graph-catalog ul').waitFor()

  assert.equal(await page.locator('.graph-catalog li').count(), 0)
  assert.match(await page.getByRole('alert').innerText(), /CLT003/u)
  assert.equal(await page.getByRole('button', { name: 'Next page' }).count(), 0)
  graphs.firstPage.items = [{ ...graph, graph: 'daily_report', graph_version_id: 'gv_' + '1'.repeat(26) }, monthly, graph]

  await reload.click()
  await select.waitFor()

  assert.equal(await page.locator('.graph-catalog li').count(), 3)
  assert.equal(await page.getByText(/Choose a graph/u).count(), 0)
  assert.equal(graphs.submissions.length, 0)

  graphs.firstPage = { items: [], next_cursor: null }

  await page.getByRole('button', { name: 'Refresh graphs' }).press('Enter')
  await page.getByText('kora deploy').waitFor()
  assert(await page.getByText(/No published graphs yet/u).isVisible())

  assert.equal(await page.getByText(/Choose a graph/u).count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Next page' }).count(), 0)

  graphs.firstPage.next_cursor = 'more'
  await page.getByRole('button', { name: 'Switch namespace,' }).click()
  await inspect(page)
}

async function validateAndLaunchReport(page: Page, submissions: readonly Submission[]) {
  const { field, send } = launchForm(page)

  assert.equal(await field.getAttribute('aria-describedby'), 'description-0')
  await field.fill('[invalid]')
  await send.press('Enter')
  await page.getByText('Enter a JSON array in square brackets.').waitFor()

  assert(await field.evaluate(el => el === document.activeElement))
  assert.equal(await field.getAttribute('aria-invalid'), 'true')
  assert(await field.evaluate(element => {
    const error = element.nextElementSibling
    return error?.id === 'input-error' && error.getBoundingClientRect().bottom <= innerHeight
  }))
  assert.equal(await field.getAttribute('aria-describedby'), 'description-0 input-error')
  assert.equal(submissions.length, 0)
  await field.fill('[{"text":"First line\nSecond line"}]')

  await send.press('Enter')
  await page.getByText('Use \\n for line breaks').waitFor()

  assert(await field.evaluate(el => el === document.activeElement))
  assert.equal(await page.getByText(/Put strings in double quotes/u).count(), 0)
  assert.equal(submissions.length, 0)
  const extra = page.getByRole('textbox', { name: /Additional/u })
  await field.fill(messages)
  await extra.fill('{\n"note":"raw\ttab"\n}')

  await send.press('Enter')
  await page.getByText('Use \\n for line breaks and \\t for tabs.').waitFor()

  assert(await extra.evaluate(el => el === document.activeElement))
  assert.equal(submissions.length, 0)
  await extra.fill('{"messages":[]}')
  await send.click()
  await page.getByText('Supply each parameter only once.').waitFor()

  assert.equal(submissions.length, 0)
  assert(await extra.evaluate(el => el === document.activeElement))
  assert.equal(await extra.getAttribute('aria-describedby'), 'parameter-help input-error')
  assert.equal(await field.getAttribute('aria-invalid'), 'false')

  await extra.fill('{"count":9007199254740993}')
  await send.press('Enter')
  await page.getByRole('table', { name: 'Feedback report' }).waitFor()

  assert.equal(page.url(), origin + run)
  assert(await page.getByRole('heading', { level: 1, name: 'Run history' })
    .evaluate(el => el === document.activeElement && el.matches(':focus-visible')))
  assert.equal(submissions.length, 1)
  assert.equal(submissions[0]?.body, `{"graph_version":"${graph.graph_version_id}","params":{"messages":${messages},"count":9007199254740993}}`)
  assert.equal(submissions[0].key?.length, 36)
  assert(await page.evaluate(() => {
    const state: unknown = history.state
    return typeof state === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/u.test(state)
      && !localStorage.length && !sessionStorage.length
  }))

  return submissions[0].key
}

async function recheckSchemaDraft(page: Page, graphs: PublishedGraphs) {
  const { field, back, select, send } = launchForm(page)

  await page.goBack()
  graphs.details = releaseResponse('request', { ...card, number: 8 })
  await inspect(page)
  await page.getByText(/default version changed/u).waitFor()

  assert.equal(await field.count(), 0)
  graphs.details = releaseResponse('request', { ...graph, params_schema: { $ref: 'artifact:messages', minimum: 0.5 } })
  await back.click()
  await select.click()
  const raw = page.getByRole('textbox', { name: 'Parameters as a JSON object' })
  await raw.fill('not JSON')
  await send.click()
  await page.getByRole('alert').filter({ hasText: /unique keys/u }).waitFor()

  assert.match(await page.getByRole('alert').innerText(), /\\n.*"key": "value"/u)
  await raw.fill('{"secret":"draft"}')
  await page.getByText('Full release with input schema').click()

  assert.match(await page.locator('pre').innerText(), /"minimum":0\.5/u)
  await raw.focus()
  await raw.evaluate(element => {
    if (element instanceof HTMLTextAreaElement) element.setSelectionRange(2, 8, 'backward')
  })
  await recheckOnFocus(page, origin + details)

  assert.equal(await raw.inputValue(), '{"secret":"draft"}')
  assert(await raw.evaluate(element => element === document.activeElement))
  assert.deepEqual(await raw.evaluate(element => element instanceof HTMLTextAreaElement
    && [element.selectionStart, element.selectionEnd, element.selectionDirection]), [2, 8, 'backward'])
  assert(await page.getByRole('region', { name: 'Published input schema' }).isVisible())

  const releaseRead = new AbortController()
  graphs.holdDetails(releaseRead.signal, { ...graph, params_schema: {} })
  try {
    const rechecking = page.waitForRequest(origin + details)
    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await rechecking
    await page.getByText('Loading parameters…').waitFor()

    assert.equal(await raw.count(), 0)

    await back.focus()
  } finally {
    releaseRead.abort()
  }
  await raw.waitFor()

  assert(await back.evaluate(element => element === document.activeElement))
  assert(await page.getByRole('region', { name: 'Published input schema' }).isVisible())
}

async function inspectWithoutStartAccess(page: Page, graphs: PublishedGraphs) {
  const { back, select, send } = launchForm(page)
  graphs.details = releaseResponse('denied')
  await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
  await page.getByText(/need Operator access/u).waitFor()

  assert.equal(await page.locator('textarea').count(), 0)
  assert.equal(await page.locator('details[data-disclosure="schema"][open]').count(), 0)

  const schema = page.getByText('Published input schema', { exact: true })
  await schema.press('Enter')
  await schema.evaluate(element => { element.scrollIntoView({ block: 'center' }) })
  await recheckOnFocus(page, origin + details)
  await page.getByRole('region', { name: 'Published input schema' }).waitFor()

  await checkKeyboardFocus(schema)
  assert.equal(await send.count(), 0)
  assert.equal(await page.locator('textarea').count(), 0)

  for (const grant of ['cli-session', 'denied', 'unavailable', 'unrecognized']) {
    graphs.details = releaseResponse(grant)

    await back.press('Enter')
    await select.press('Enter')
    await page.getByText('Published input schema').waitFor()

    assert.equal(await send.count(), 0)
    assert.equal(await page.locator('textarea').count(), 0)
  }
}

async function retryMismatchedReceipt(page: Page, graphs: PublishedGraphs, originalKey: string) {
  const { field, send, retry } = launchForm(page)
  const { submissions } = graphs
  await reopenMessages(page, graphs)
  graphs.receipt = { json: { ...receipt, graph_version_id: 'gv_01JCE8H63M86YBS2P0NN4R3JDJ' } }

  await send.click()
  await retry.waitFor()

  assert.equal(page.url(), origin + session)
  assert(!await field.isEditable())
  assert.notEqual(originalKey, submissions[1]?.key)
  graphs.receipt = { json: overlap }

  await retry.click()
  await page.getByText(/Skipped because/u).waitFor()

  assert.deepEqual(submissions[2], submissions[1])
  assert.equal(page.url(), origin + session)
}

async function rejectInvalidAndForbiddenStarts(page: Page, graphs: PublishedGraphs) {
  const { field, send, retry } = launchForm(page)
  const invalid = refusal(422, 'API003')
  invalid.json.error.details = { field_path: 'params.messages[0].id', rule: 'required', expected: 'required field' }
  graphs.receipt = invalid
  await send.click()
  await page.getByText(/API003/u).waitFor()
  assert(await page.getByText('params.messages[0].id — required (required field)').isVisible())

  assert.equal(await field.inputValue(), messages)
  assert.equal(await page.getByText(/private details/u).count(), 0)
  graphs.receipt = refusal(403, 'API005')

  await send.click()
  await page.getByText(/API005/u).waitFor()

  assert.equal(await field.count(), 0)
  assert.equal(graphs.submissions.length, 5)
  assert(await page.getByText(/original run may have started/u).isVisible())
  assert(await page.getByText(/Check Operator access/u).isVisible())
  assert.equal(await retry.count(), 0)
  assert.equal(await send.count(), 0)
}

async function loseAccessDuringRetry(page: Page, graphs: PublishedGraphs) {
  const { field, send, retry, reload, select } = launchForm(page)
  const { submissions } = graphs
  for (const action of ['focus', 'retry']) {
    await reopenMessages(page, graphs)
    graphs.details = refusal(503, 'API011')

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    const recheckAccess = page.getByRole('button', { name: 'Recheck access' })
    await recheckAccess.waitFor()

    assert(await page.getByText(/temporarily busy/u).isVisible())
    assert.equal(await field.count(), 0)
    graphs.details = releaseResponse()
    await recheckAccess.click()
    await field.waitFor()

    assert.equal(await field.inputValue(), messages)
    graphs.receipt = { status: 201, json: {} }
    await send.click()
    await retry.waitFor()
    graphs.details = refusal(403, 'API005')
    graphs.receipt = graphs.details

    if (action === 'focus') await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    else await retry.click()
    await page.getByText(/original run may have started/u).waitFor()

    await expectLaunchCleared(page)
    assert.equal(await page.locator('pre').count(), 0)
  }
  assert.equal(submissions.length, 8)
  assert.deepEqual(submissions[6], submissions[7])
  graphs.details = refusal(401, 'API009')

  await reload.click()
  await page.getByRole('button', { name: 'Next page' }).click()
  await select.click()
  await page.getByText(/Sign in to view/u).waitFor()

  await expectUnconfirmedSignOut(page)
}

async function clearDraftOnUnreadableDenial(page: Page, graphs: PublishedGraphs) {
  const { field, send, retry } = launchForm(page)
  for (const [action, requestId, body, visibleIds] of [
    ['start', 'req_denied', 'private refusal', 1],
    ['focus', 'req_' + csrf, '{}', 0],
  ] as const) {
    for (const status of [401, 403]) {
      const denied = { status, contentType: 'application/json', headers: { 'X-Request-ID': requestId }, body }
      graphs.details = releaseResponse()
      graphs.receipt = action === 'start' ? denied : { status: 201, json: {} }
      await page.goto(origin + session)
      await inspect(page)
      await field.fill(messages)

      await send.click()
      if (action === 'focus') {
        await retry.waitFor()
        graphs.details = denied
        await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
      }
      await page.getByText(status === 401 ? /Sign in to view/u : /original run may have started/u).waitFor()

      await expectLaunchCleared(page)
      assert.equal(await page.getByText(/private refusal/u).count(), 0)
      if (status === 401) {
        await expectUnconfirmedSignOut(page)
      } else {
        assert.equal(await page.getByText('req_denied').count(), visibleIds)
        assert.equal(await page.getByText(csrf).count(), 0)
        assert(await page.getByText('HTTP 403').isVisible())
        graphs.details = releaseResponse()

        await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })

        assert.equal(await field.inputValue(), '')
        assert(!await field.isEditable())
        assert.equal(await retry.count(), 0)
        assert.equal(await send.count(), 0)
      }
    }
  }
  assert.equal(graphs.submissions.length, 12)
}

async function leaveReviewWithoutAccess(page: Page, review: RunReview) {
  const { item, waiting } = review.question
  review.history = waiting
  const reviewButton = page.getByRole('button', { name: 'Review in Inbox' })
  await page.goto(origin + run)
  await reviewButton.click()
  await page.getByText(item.question).waitFor()
  await page.getByRole('textbox', { name: /Feedback/u }).fill('Private draft')
  await page.locator('#more-actions').press('Enter')
  await page.getByRole('button', { name: 'Open run by ID' }).press('Enter')
  await page.getByLabel('Run ID in default').fill(empty)
  await page.keyboard.press('Enter')
  await page.getByText('No events yet.').waitFor()
  await page.getByRole('button', { name: /Account and access, operator/u }).waitFor()

  assert.equal(await page.locator('.inbox').count(), 0)
  review.granted = false
  await page.evaluate(() => { history.back() })
  await page.waitForURL(origin + run)
  await page.locator('.history-list').getByText('approval.requested', { exact: true }).waitFor()
  await page.getByRole('button', { name: 'Check for result' }).waitFor()

  assert.equal(await reviewButton.count(), 0)
  assert.equal(await page.locator('textarea').count(), 0)
  assert.deepEqual(review.answers, [])
  review.granted = true
}

async function reviewReport(page: Page, review: RunReview, output: string) {
  const { item, revision } = review.question
  const feedback = page.getByRole('textbox', { name: /Feedback/u })
  const questions = page.getByRole('button', { name: 'All questions' })

  await page.goto(origin + session)
  await checkSessionRow(page)
  await page.getByRole('button', { name: 'Inbox' }).click()
  await page.getByText(item.question).click()
  await page.getByText('Versions and SHA-256 digests').click()
  await page.getByText(item.result_digest).waitFor()
  assert.deepEqual(JSON.parse(await page.locator('pre').innerText()), saved.output)
  await responsive(page, output, 'inbox')
  await feedback.fill('Please revise')
  await recheckOnFocus(page, origin + root + 'inbox/' + item.id)
  assert.equal(await feedback.inputValue(), 'Please revise')
  await page.getByRole('button', { name: 'Reject' }).click()
  await page.getByText(/changed, expired/u).waitFor()

  assert(await page.locator('.inbox-error').evaluate(el => el === document.activeElement))
  assert.deepEqual(await page.locator('.inbox-error code').allTextContents(), ['API006', 'req_synthetic'])
  assert.doesNotMatch(await page.locator('.inbox').innerText(), /private details/u)
  assert.equal(await page.locator('pre').count(), 0)
  review.output = nestedOutput('array', 17)
  await questions.click()

  await page.getByText(item.question).click()
  await page.getByText('The API response was invalid. Try again.').waitFor()
  assert.equal(await page.locator('.inbox-error code').textContent(), 'CLT003')

  assert.equal(await page.locator('pre').count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Approve and finish' }).count(), 0)
  assert.equal(await page.getByRole('button', { name: 'Reject' }).count(), 0)

  review.output = saved.output
  await questions.click()
  await page.getByText(item.question).click()
  await page.getByRole('button', { name: 'Approve and finish' }).click()
  await page.getByText('Result approved. Run succeeded.').waitFor()

  assert(await page.getByRole('status').filter({ hasText: 'Result approved. Run succeeded.' })
    .evaluate(el => el === document.activeElement))
  assert.deepEqual(review.answers, [
    { decision: 'reject', revision, comments: 'Please revise' },
    { decision: 'approve', revision, comments: '' },
  ])
}

async function signOutDuringRead(page: Page, hold: AbortController) {
  await page.getByRole('button', { name: 'Switch namespace,' }).click()
  const pending = page.waitForRequest(origin + details)

  await inspect(page)
  const held = await pending
  const cancelled = page.waitForEvent('requestfailed', { predicate: request => request === held })
  await page.getByRole('button', { name: 'Sign out' }).click()
  await page.getByText(/Sign in to view/u).waitFor()
  hold.abort()

  assert.equal((await cancelled).failure()?.errorText, 'net::ERR_ABORTED')
  assert.equal(await page.locator('textarea').count(), 0)
}

async function launchAndReviewReport(output: string) {
  const graphs = new PublishedGraphs()
  const review = new RunReview()
  const owner = new Ownership()
  owner.origin = origin
  const diagnostics = new Diagnostics()
  const hold = new AbortController()
  try {
    const browser = await owner.startBrowser()
    const context = await contextFor(browser, origin, diagnostics)
    const page = await context.newPage()
    await context.addCookies([{ url: origin, name: '__Host-kora_session', value: 'synthetic',
      secure: true, httpOnly: true, sameSite: 'Strict' }])
    await serveOperatorConsole(page, diagnostics, graphs, review)

    await recoverCatalog(page, graphs)
    await appearance(page, output)
    const originalKey = await validateAndLaunchReport(page, graphs.submissions)
    diagnostics.check()

    await recheckSchemaDraft(page, graphs)
    await inspectWithoutStartAccess(page, graphs)
    await retryMismatchedReceipt(page, graphs, originalKey)
    diagnostics.check()

    await rejectInvalidAndForbiddenStarts(page, graphs)
    await loseAccessDuringRetry(page, graphs)
    await clearDraftOnUnreadableDenial(page, graphs)
    await leaveReviewWithoutAccess(page, review)

    graphs.holdDetails(hold.signal)
    await reviewReport(page, review, output)
    await signOutDuringRead(page, hold)

    const errors = ['422', '403', '503', '403', '503', '403', '401', '401', '403', '401', '403', '409']
    assert.deepEqual(diagnostics.events.map(event => event.kind),
      [...errors.flatMap(() => ['http', 'console']), 'requestfailed'])
    assert.deepEqual(diagnostics.events.filter(event => event.kind === 'http').map(event => event.detail), errors)

    const { item, revision, waiting, cost } = review.question
    await inboxFocusChecks(page, diagnostics, origin, account, waiting, { item, revision, result: saved, cost })
    assert.equal(review.answers.length, 2)
    await context.close()
  } finally {
    hold.abort()
    checkCleanup(await owner.close())
  }
}

export async function graphLaunchChecks(output: string) {
  await candidateChecks()
  await evaluationChecks(output)
  await experimentChecks(output)
  await rejectionAfterRefresh()
  await catalogBack()
  await checkLocalValidation(output)
  await checkParameterSources()
  await checkStringQuoting()
  await checkPhase('launch-refresh', refreshDuringStart)
  await changedDefault()
  await checkPhase('launch-rejection', () => rejectionChecks(output))
  await checkPhase('launch-reload', reloadChecks)
  await runListChecks(output)
  await runInspectionChecks(output)
  await boundInboxChecks(output)
  await personalInboxChecks(output)
  await launchAndReviewReport(output)
}

import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import { appearance, journey, origin, root, withPatchListing } from './run-list.ts'
import { checkEventIds } from './event-ids.ts'
import { checkMappedAttempt } from './mapped-attempt.ts'
import { checkRunOverview } from './run-overview.ts'
import { costReport } from './run-cost.ts'
import { eventGraph, saved } from './run-result.ts'
import { checkKeyboardFocus, contextFor, Diagnostics } from './page.ts'
import { webRoot } from './build.ts'
import { Ownership, checkCleanup } from './ownership.ts'

const run = saved.run_id
const url = origin + '/console/runs/default/' + run
const pin = { ...eventGraph, graph: 'route_ticket', graph_version_number: 2 }
const version = origin + root + 'launchable-graphs/route_ticket/topology?graph_version=' + pin.graph_version_id
const recorded = '2026-12-16T09:00:00.123456Z'
const pagePath = origin + root + 'runs/' + run + '/events?**'
const rootBody = {
  nodes: [
    { id: 'match', kind: 'agent', body: null }, { id: 'route', kind: 'branch', body: null },
    { id: 'link', kind: 'command', body: null }, { id: 'manual', kind: 'command', body: null },
  ],
  edges: [
    { source: 'match', target: 'route', kinds: ['input'] },
    { source: 'route', target: 'manual', kinds: ['branch', 'control'] },
    { source: 'route', target: 'link', kinds: ['branch', 'control'] },
    { source: 'match', target: 'manual', kinds: ['input'] },
  ],
}
const topology = {
  graph: pin.graph, graph_version_id: pin.graph_version_id, number: pin.graph_version_number,
  root: rootBody, subgraphs: {},
}

function row(index: number, kind: string, path?: string, n = 0) {
  return {
    id: 'event_' + String(index).padStart(26, '0'), run_id: run, at: recorded, kind,
    node_path: path ?? null, node_instance_id: path ? 'node_' + String(n).padStart(26, '0') : null,
    attempt_id: path === 'manual' ? saved.attempt_id : null, actor: { kind: 'system', component: 'scheduler' },
  }
}
const history = {
  ...pin, observed_at: recorded, next_cursor: null,
  items: [
    row(10, 'run.failed'), { ...row(9, 'node.failed', 'manual', 4), reason: 'unknown_candidate_id' },
    { ...row(8, 'node.running', 'manual', 4), at: '2026-12-16T08:59:59.381456Z' },
    row(7, 'node.skipped', 'link', 3), row(6, 'node.succeeded', 'route', 2),
    { ...row(5, 'branch.selected', 'route', 2), selected_targets: ['manual'] },
    row(4, 'node.succeeded', 'match', 1), row(3, 'run.started'),
  ],
}

async function checkMapViewport(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const items = [row(3, 'run.succeeded'), { ...row(2, 'node.succeeded', 'triage', 1), attempt_id: saved.attempt_id }, row(1, 'run.started')]
    const body = { nodes: [{ id: 'triage', kind: 'agent', body: null }], edges: [] }
    const triage = page.locator('#map-triage')
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: body } }))
    await page.route(origin + root + 'runs/' + run + '/result', route => route.fulfill({ json: { ...saved, node_path: 'triage' } }))
    await page.setViewportSize({ width: 320, height: 256 })
    await page.goto(url)
    await triage.waitFor()
    await page.evaluate(async () => { await document.fonts.ready })
    await page.getByRole('button', { name: 'Graph', exact: true }).press('Enter')

    for (let i = 0; i < 4; i++) await page.keyboard.press('Tab')

    await checkKeyboardFocus(triage)

    await page.keyboard.press('Space')
    await page.keyboard.press('Tab')
    await page.keyboard.press('Tab')

    await checkKeyboardFocus(page.getByRole('button', { name: 'Close step details' }))

    await page.keyboard.press('Enter')

    await checkKeyboardFocus(triage)

    await page.setViewportSize({ width: 761, height: 256 })
    await page.waitForFunction(() => {
      const card = document.getElementById('map-triage')?.getBoundingClientRect()
      const plot = document.querySelector('.map-plot')?.getBoundingClientRect()
      return card && plot && card.left >= plot.left && card.right <= plot.right
        && card.top >= Math.max(4, plot.top) && card.bottom <= Math.min(innerHeight - 4, plot.bottom)
    })

    await checkKeyboardFocus(triage)
    assert.equal(await triage.locator('b').innerText(), 'triage')
    await page.screenshot({ path: join(output, 'graph-widen.png') })
    diagnostics.check()
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const graph = page.getByRole('button', { name: 'Graph', exact: true })
    const hint = page.getByText('Zoom in or use Steps to read labels.')
    const title = page.locator('#step-title')
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.setViewportSize({ width: 390, height: 844 })
    await page.goto(url)
    await graph.press('Enter')
    await graph.evaluate(element => { element.scrollIntoView({ block: 'start' }) })
    await page.locator('#map-link').press('Enter')
    await page.getByRole('button', { name: 'Actual size, current zoom 100%' }).waitFor()

    await page.setViewportSize({ width: 844, height: 390 })
    await page.waitForFunction(() => {
      const plot = document.querySelector('.map-plot')?.getBoundingClientRect()
      const cards = document.querySelectorAll('.map-node')
      const heading = document.getElementById('step-title')?.getBoundingClientRect()
      return plot && heading && heading.bottom <= innerHeight - 4 && cards.length === 4 && Array.from(cards).every(card => {
        const rect = card.getBoundingClientRect()
        return rect.left >= plot.left && rect.right <= plot.right && rect.top >= plot.top && rect.bottom <= plot.bottom
      })
    })

    await checkKeyboardFocus(title)
    assert.equal(await title.innerText(), 'link')
    assert.equal(await hint.isVisible(), false)
    await page.screenshot({ path: join(output, 'graph-landscape.png') })

    await page.setViewportSize({ width: 844, height: 256 })
    await page.waitForFunction(() => {
      const heading = document.getElementById('step-title')?.getBoundingClientRect()
      return heading && heading.top >= 4 && heading.bottom <= innerHeight - 4
    })

    await checkKeyboardFocus(title)

    await page.setViewportSize({ width: 360, height: 740 })
    await page.locator('.map-step').first().waitFor()
    await graph.press('Enter')
    await page.getByRole('button', { name: 'Actual size, current zoom 100%' }).waitFor()
    await page.getByRole('button', { name: 'Fit graph' }).press('Enter')
    await hint.waitFor()

    assert(await page.getByRole('button', { name: 'Fit graph' }).isVisible())
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await page.emulateMedia({ colorScheme: 'dark' })
    await page.locator('.graph-stage').screenshot({ path: join(output, 'graph-narrow.png') })

    await page.locator('.zoom-level').press('Enter')

    assert.equal(await hint.isVisible(), false)

    await page.getByRole('button', { name: 'Fit graph' }).press('Enter')
    await hint.waitFor()

    assert(await page.locator('.map-node').first().isVisible())
    diagnostics.check()
  }, false, true)
}

async function checkUnchangedPlot() {
  await journey('disabled', async (page, diagnostics) => {
    const nodes = rootBody.nodes.slice(0, 2)
    const edges = rootBody.edges.slice(0, 1)
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const zoom = button('Zoom in')
    const position = () => page.evaluate(() => {
      const plot = document.querySelector('.map-plot')
      return {
        width: plot?.clientWidth, height: plot?.clientHeight, offset: scrollY,
        zoom: document.querySelector('.zoom-level')?.textContent,
        transform: document.querySelector<HTMLElement>('.map-plane')?.style.transform,
      }
    })
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: { nodes, edges } } }))
    await page.setViewportSize({ width: 360, height: 630 })
    await page.goto(url)
    await button('Graph').press('Enter')
    await button('Fit graph').press('Enter')
    await page.getByRole('region', { name: 'Graph canvas' }).press('ArrowRight')
    await zoom.press('Enter')
    await zoom.press('Enter')
    await page.evaluate(async () => {
      await document.fonts.ready
      window.scrollTo(0, document.documentElement.scrollHeight)
    })
    await page.locator('.step-outcome .run-state').waitFor()
    const before = await position()

    await page.setViewportSize({ width: 360, height: 629 })
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => { resolve() }))))

    assert.equal(before.zoom, '82%')
    assert(before.offset > 630)
    assert(await zoom.evaluate(element => element === document.activeElement && element.getBoundingClientRect().bottom < 0))
    assert.deepEqual(await position(), before)
    diagnostics.check()
  }, false, true)
}

async function checkMapNavigation(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const nodes = ['cause', 'symptom', 'compare'].map(id => ({ id, kind: 'agent', body: null }))
    const edges = ['cause', 'symptom'].map(source => ({ source, target: 'compare', kinds: ['input'] }))
    const items = [row(5, 'run.succeeded'), { ...row(4, 'node.succeeded', 'compare', 3), attempt_id: saved.attempt_id },
      row(3, 'node.succeeded', 'symptom', 2), row(2, 'node.succeeded', 'cause', 1), row(1, 'run.started')]
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const cause = page.locator('#map-cause')
    const inspect = button('Inspect step and attempts')
    const zoom = page.locator('.zoom-level')
    const title = page.locator('#step-title')
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: { nodes, edges } } }))
    await page.route(version, route => route.fulfill({ status: 503, json: {
      error: { code: 'API011', message: 'Required service is unavailable.', details: {}, request_id: 'req_busy', location: null, retryable: true },
    } }), { times: 1 })
    await page.route(origin + root + 'runs/' + run + '/result', route => route.fulfill({ json: { ...saved, node_path: 'compare' } }))
    await page.route(origin + root + 'launchable-graphs/' + pin.graph, route => route.fulfill({
      headers: { 'X-Kora-Start': 'request' },
      json: { graph: pin.graph, number: 2, graph_version_id: pin.graph_version_id, params_schema: {} },
    }))

    await page.goto(url)
    await button('Retry graph').waitFor()

    assert.match(await page.locator('.graph-notice').innerText(), /temporarily busy.*API011/u)

    await button('Retry graph').click()
    await page.setViewportSize({ width: 1280, height: 520 })
    await page.locator('#map-compare').click()
    await button('View run result').press('Enter')

    await checkKeyboardFocus(page.locator('#run-result'))
    await page.setViewportSize({ width: 1280, height: 900 })
    const ports = await page.locator('path[data-wire]').evaluateAll(paths => paths.map(path => path.getAttribute('d')?.split(' ').at(-1)))
    assert.equal(new Set(ports).size, 2)

    await button('Fit graph').click()
    const fit = await zoom.innerText()
    await button('Zoom in').click()
    await button('Zoom in').click()
    const scale = await zoom.innerText()
    await cause.click()

    assert.equal(scale, '148%')
    assert.equal(await title.innerText(), 'cause')

    for (const open of [false, true]) {
      if (open) await cause.click()
      else await button('Close step details').click()

      await button('New run on default').click()
      await button('Start run').waitFor()
      await page.goBack()
      await cause.waitFor()

      assert.equal(await zoom.innerText(), scale)
      assert.equal(await title.isVisible(), open)
      if (open) assert.equal(await title.innerText(), 'cause')
    }

    await button('Close step details').click()
    await button('Zoom out').click()
    const reloaded = page.waitForResponse(version)

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await reloaded
    await title.waitFor()

    assert.equal(await zoom.innerText(), fit)
    assert.equal(await title.innerText(), 'compare')

    await page.setViewportSize({ width: 1440, height: 960 })
    await button('Fit graph').click()
    await button('Actual size, current zoom 106%').waitFor()

    await button('Zoom in').click()
    await button('Zoom in').click()
    await page.locator('.graph-stage').evaluate(element => { element.scrollIntoView({ block: 'center' }) })

    assert.equal(await zoom.innerText(), '153%')
    const symptom = page.locator('#map-symptom')
    assert(await symptom.getByText('Succeeded', { exact: true }).isVisible())
    assert(await symptom.evaluate(card => {
      const rect = card.getBoundingClientRect()
      const tools = document.querySelector('.canvas-tools')?.getBoundingClientRect()
      const status = card.querySelector('.node-status')?.getBoundingClientRect()
      return tools && tools.bottom < rect.top && status && [rect, status].every(box =>
        [box.left + 24, box.x + box.width / 2, box.right - 24].every(x =>
          [box.top + 2, box.y + box.height / 2, box.bottom - 2].every(y => card.contains(document.elementFromPoint(x, y)))))
    }))
    await page.screenshot({ path: join(output, 'graph-zoom.png') })

    await cause.press('Enter')
    await page.setViewportSize({ width: 1440, height: 950 })
    await inspect.focus()

    await page.setViewportSize({ width: 761, height: 950 })

    await checkKeyboardFocus(inspect)

    for (const [from, to, mode] of [[899, 740, 'step'], [480, 820, 'node']] as const) {
      await page.setViewportSize({ width: from, height: 950 })
      await cause.focus()

      await page.setViewportSize({ width: to, height: 950 })
      await page.locator('.map-' + mode).first().waitFor()

      await checkKeyboardFocus(cause)
    }

    await button('Find step').focus()

    await page.setViewportSize({ width: 740, height: 950 })
    await page.locator('.map-step').first().waitFor()

    await checkKeyboardFocus(button('Find step'))
    assert.deepEqual(diagnostics.events.map(item => item.kind), ['http', 'console'])
  }, false, true)
}

async function checkMapLabelsAndJoins() {
  await journey('disabled', async (page, diagnostics) => {
    const labels = {
      normalize_customer_east_summary: 'east_s',
      normalize_customer_west_summary: 'west_s',
      normalize_customer_east_detail_summary: 'east_d',
      normalize_customer_west_detail_summary: 'west_d',
      wwwwwwwwwwwwwx: 'x',
      wwwwwwwwwwwwwy: 'y',
    }
    const names = Object.keys(labels)
    const node = (id: string) => ({ id, kind: 'agent', body: null })
    const sources = [...names, ...Array.from({ length: 20 - names.length }, (_, index) => 'input_' + String(index))]
    const nodes = [...sources, 'manual'].map(node)
    const edges = sources.map(source => ({ source, target: 'manual', kinds: ['input'] }))
    const join = page.locator('#map-manual')
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: { nodes, edges } } }))
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto(url)
    await join.waitFor()
    await page.evaluate(async () => { await document.fonts.ready })

    await page.locator('.zoom-level').click()
    const ports = await join.locator('.port.input').evaluateAll(elements => elements.map(element => {
      const { top, bottom } = element.getBoundingClientRect()
      return { top, bottom }
    }))
    const heights = await page.locator('path[data-wire]').evaluateAll(paths => paths.map(path => {
      const id = path.getAttribute('marker-end')?.slice(5, -1)
      return Number(id && document.getElementById(id)?.getAttribute('markerHeight'))
    }))

    assert.equal(ports.length, 20)
    assert.equal(heights.length, 20)
    assert(ports.every((port, index) => port.bottom > port.top && port.bottom < (ports[index + 1]?.top ?? Infinity)))
    const spacing = Math.min(...ports.slice(1).map((port, index) => port.top - (ports[index]?.top ?? port.top)))
    assert(heights.every(height => height > 0 && height < spacing))

    for (const [name, distinguishing] of Object.entries(labels)) {
      const button = page.locator('.map-canvas').getByRole('button', { name: new RegExp(name, 'u') })

      await button.focus()
      const visible = await button.locator('b').evaluate((label, segment) => {
        const text = Array.from(label.childNodes).find(child => child.nodeType === Node.TEXT_NODE && child.textContent?.includes(segment))
        if (!text) return false
        const range = document.createRange()
        range.selectNodeContents(text)
        const bounds = label.getBoundingClientRect()
        const part = range.getBoundingClientRect()
        return part.width > 0 && part.left >= bounds.left - 1 && part.right <= bounds.right + 1
      }, distinguishing)

      assert(visible, name)
    }
    diagnostics.check()
  }, false, true)
}

function chain(names: string[]) {
  return {
    nodes: names.map(id => ({ id, kind: 'agent', body: null })),
    edges: names.slice(1).map((target, i) => ({ source: names[i], target, kinds: ['input'] })),
  }
}

async function checkMobileBack(output: string, short = false) {
  await journey('disabled', async (page, diagnostics) => {
    const steps = short ? ['group', 'summarize', 'daily_report'] : ['normalize', 'group', 'summarize', 'daily_report']
    const before = short ? 'task_60' : 'social_daily_metrics'
    const prefix = short ? Array.from({ length: 60 }, (_, i) => 'task_' + String(i))
      : Array.from({ length: 11 }, (_, i) => 'step_' + String(i))
    const body = chain([...prefix, before, ...steps])
    const count = body.nodes.length
    const items = [row(count + 2, 'run.succeeded'), { ...row(count + 1, 'node.succeeded', 'daily_report', count), attempt_id: saved.attempt_id }]
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: body } }))
    await page.route(origin + root + 'runs/' + run + '/result', route => route.fulfill({ json: { ...saved, node_path: 'daily_report' } }))
    await page.route(origin + root + 'launchable-graphs/' + pin.graph, route => route.fulfill({
      headers: { 'X-Kora-Start': 'request' },
      json: { graph: pin.graph, number: 2, graph_version_id: pin.graph_version_id, params_schema: {} },
    }))
    await page.setViewportSize(short ? { width: 320, height: 568 } : { width: 360, height: 800 })
    await page.goto(url)
    const report = page.locator('#map-daily_report[aria-pressed="true"]')
    await report.waitFor()

    assert.equal(await page.locator('.map-steps').evaluate(element => element.scrollTop), 0)

    for (const [mode, selection] of [['Steps', 'suggested'], ['Graph', 'manual'], ['Steps', 'manual']] as const) {
      if (mode === 'Graph') {
        await page.locator('#map-' + before).press('Enter')
        for (const view of ['Graph', 'Steps', 'Graph']) await button(view).press('Enter')
        for (const step of steps) await button(step).press('Enter')
      } else await button(mode).press('Enter')
      await page.evaluate(() => { scrollTo(0, 0) })
      await button('View run result').press('Enter')
      await checkKeyboardFocus(page.locator('#run-result'))
      assert(await page.locator('.topic-report tbody tr').first().evaluate(row => row.getBoundingClientRect().bottom <= innerHeight))
      await button('New run on default').press('Enter')
      await button('Start run').waitFor()

      await page.goBack()
      await report.waitFor()
      await page.waitForFunction(short => {
        const report = document.getElementById('map-daily_report')
        const card = report?.getBoundingClientRect()
        const plot = document.querySelector('.map-steps, .map-plot')?.getBoundingClientRect()
        return (!short || report === document.activeElement) && card && plot
          && card.top >= Math.max(0, plot.top) && card.bottom <= Math.min(innerHeight, plot.bottom)
          && card.left >= plot.left && card.right <= plot.right
      }, short)

      assert.equal(await button(mode).getAttribute('aria-pressed'), 'true')
      assert.equal(await page.locator('#step-title').innerText(), 'daily_report')
      await page.screenshot({ path: join(output, (short ? 'back-short-' : 'back-') + mode + '-' + selection + '.png') })
      if (short) {
        await checkKeyboardFocus(report)
        assert(await report.evaluate(element => {
          const style = getComputedStyle(element)
          const margin = parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset)
          const rect = element.getBoundingClientRect()
          return rect.top >= margin && rect.bottom <= innerHeight - margin
        }))

        await page.keyboard.press('Tab')

        await checkKeyboardFocus(button(mode === 'Graph' ? 'Zoom out' : 'Inspect step and attempts'))
        assert(await report.evaluate(element => {
          const rect = element.getBoundingClientRect()
          return rect.top >= 0 && rect.bottom <= innerHeight
        }))
      }
    }

    if (short) {
      const offset = () => page.locator('.map-steps').evaluate(element => element.scrollTop)
      await button('Find step').press('Enter')
      const search = page.getByRole('searchbox', { name: 'Step name' })
      await search.fill('task_60')
      await search.press('Enter')
      await button('Close step details').press('Enter')
      await checkKeyboardFocus(page.locator('#map-task_60'))
      const previous = await offset()
      await button('New run on default').press('Enter')
      await button('Start run').waitFor()

      await page.goBack()
      await page.locator('#map-task_60').waitFor()

      assert(previous > 0)
      assert.equal(await offset(), previous)
      assert.equal(await button('Steps').getAttribute('aria-pressed'), 'true')
      assert.equal(await page.locator('#step-title').count(), 0)
    }

    await button('Graph').press('Enter')
    const reloaded = page.waitForResponse(version)

    await page.evaluate(() => { window.dispatchEvent(new Event('focus')) })
    await reloaded
    await page.locator('.map-steps').waitFor()

    assert.equal(await button('Steps').getAttribute('aria-pressed'), 'true')
    assert.equal(await page.locator('.map-steps').evaluate(element => element.scrollTop), 0)
    diagnostics.check()
  }, false, true)
}

async function checkLargeMap(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const body = chain(Array.from({ length: 24 }, (_, i) => 'step_' + String(i)))
    const items = [row(5, 'run.failed'), row(4, 'node.failed', 'step_18', 18), row(3, 'node.running', 'step_20', 20)]
    const zoom = page.locator('.zoom-level')
    const centered = (id: string) => page.locator('#map-' + id).evaluate(element => {
      const card = element.getBoundingClientRect()
      const plot = element.closest('.map-plot')?.getBoundingClientRect()
      return plot && card.width >= 190 && Math.abs(card.left + card.right - plot.left - plot.right) < 2
    })
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: body } }))
    await page.setViewportSize({ width: 1440, height: 900 })

    await page.goto(url)
    await zoom.waitFor()

    assert.equal(await zoom.innerText(), '100%')
    assert(await centered('step_18'))
    await page.screenshot({ path: join(output, 'graph-large.png') })

    await page.getByRole('button', { name: 'Fit graph' }).press('Enter')

    assert(parseInt(await zoom.innerText(), 10) < 60)
    assert(await page.locator('.map-plot').evaluate(plot => {
      const bounds = plot.getBoundingClientRect()
      return Array.from(plot.querySelectorAll('.map-node')).every(node => {
        const card = node.getBoundingClientRect()
        return card.left >= bounds.left && card.right <= bounds.right
      })
    }))

    await page.setViewportSize({ width: 360, height: 800 })
    await page.reload()
    await page.locator('#map-step_0').press('Enter')

    await page.getByRole('button', { name: 'Graph', exact: true }).press('Enter')
    await zoom.waitFor()

    assert(await centered('step_18'))
    assert.equal(await page.locator('#step-title').innerText(), 'step_0')
    diagnostics.check()
  }, false, true)
}

async function checkBindings(output: string) {
  const owner = new Ownership()
  const diagnostics = new Diagnostics()
  try {
    const site = await owner.startServer('development', webRoot)
    const context = await contextFor(await owner.startBrowser(), site, diagnostics)
    const page = await context.newPage()
    const relations = page.locator('.step-overview .map-relation')
    const labels = page.locator('.edge-label')
    const fixture = site + '/tests/browser/graph-bindings.html'
    const checkSpacing = async (count: number) => {
      assert.equal(await labels.count(), count)
      assert(await labels.evaluateAll(elements => {
        const boxes = elements.map(element => element.getBoundingClientRect())
        return boxes.every((a, index) => a.width > 0 && a.height > 0 && boxes.slice(index + 1).every(b =>
          a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top))
      }))
    }
    await page.goto(fixture)

    await page.locator('#map-compare').press('Enter')
    await page.getByRole('heading', { name: 'Depends on' }).waitFor()

    assert.deepEqual(await relations.allTextContents(), ['left: symptom', 'right: cause'])
    assert.deepEqual(await labels.allTextContents(), ['left', 'right', 'right', 'left'])
    await checkSpacing(4)
    assert(await labels.evaluateAll(elements => {
      const boxes = elements.map(element => element.getBoundingClientRect())
      const [left, right, secondRight, secondLeft] = boxes
      return left && right && secondLeft && secondRight && right.bottom < left.top
        && left.bottom < secondRight.top && secondRight.bottom < secondLeft.top
    }))
    await page.screenshot({ path: join(output, 'graph-bindings.png') })

    await page.locator('.zoom-level').press('Enter')

    assert.equal(await page.locator('.zoom-level').innerText(), '100%')
    await checkSpacing(4)

    await page.locator('#map-contrast').press('Enter')

    assert.deepEqual(await relations.allTextContents(), ['right: cause', 'left: symptom'])

    await page.locator('#map-compare').press('Enter')
    await page.setViewportSize({ width: 360, height: 800 })
    await page.locator('.map-steps').waitFor()
    await page.emulateMedia({ colorScheme: 'dark' })

    assert.deepEqual(await relations.allTextContents(), ['left: symptom', 'right: cause'])
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await page.screenshot({ path: join(output, 'graph-bindings-mobile.png') })

    await relations.first().press('Enter')

    assert.equal(await page.locator('#step-title').innerText(), 'symptom')

    await page.setViewportSize({ width: 1440, height: 900 })
    for (const [name, count] of [['three', 6], ['four', 8], ['retry', 8], ['sharedJoins', 8]] as const) {
      await page.goto(fixture + '?' + name)
      await page.locator('#map-one').waitFor()
      await page.evaluate(async () => { await document.fonts.ready })

      await page.locator('.zoom-level').press('Enter')

      assert.equal(await page.locator('.zoom-level').innerText(), '100%')
      await checkSpacing(count)
      if (name === 'three') {
        assert(await labels.evaluateAll(elements => {
          const paths = document.querySelectorAll<SVGPathElement>('.edges path')
          return elements.every((label, index) => {
            const path = paths[index]
            if (!path || !(label instanceof HTMLElement)) return false
            const midpoint = path.getPointAtLength(path.getTotalLength() / 2)
            return Math.abs(label.offsetLeft - midpoint.x) < 1 && Math.abs(label.offsetTop - midpoint.y) < 1
          })
        }))
      }

      await page.getByRole('button', { name: 'Fit graph' }).press('Enter')

      assert.notEqual(await page.locator('.zoom-level').innerText(), '100%')
      await checkSpacing(count)
      await page.screenshot({ path: join(output, 'graph-bindings-' + name + '.png') })
    }

    await page.goto(fixture + '?shared')
    await page.locator('#map-compare').waitFor()

    await page.locator('.zoom-level').press('Enter')
    await page.locator('#map-compare').press('Enter')

    assert.deepEqual(await relations.allTextContents(), ['left: report', 'right: report'])
    assert.deepEqual(await labels.allTextContents(), ['left', 'right'])
    assert.equal(await page.locator('#map-compare .port.input').count(), 2)
    assert.equal(await page.locator('.edges path').count(), 2)
    await checkSpacing(2)
    await page.screenshot({ path: join(output, 'graph-bindings-shared.png') })

    await relations.last().press('Enter')
    await page.getByRole('button', { name: 'Fit graph' }).press('Enter')

    assert.deepEqual(await relations.allTextContents(), ['left: compare', 'right: compare'])
    await checkSpacing(2)

    await page.goto(site + '/tests/browser/benchmark-scatter.html')
    const axis = page.getByLabel('Horizontal axis')
    await page.getByRole('group', { name: 'Pass rate by Tokens' }).waitFor()

    await axis.selectOption('latency')

    assert.equal(await axis.inputValue(), 'latency')
    assert(await page.getByRole('group', { name: 'Pass rate by Latency (ms)' }).isVisible())
    assert.match(await page.locator('.benchmark [aria-live]').innerText(), /Mean latency 17 ms$/u)
    diagnostics.check()
    await context.close()
  } finally {
    checkCleanup(await owner.close())
  }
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

async function checkLongJoin(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const captions = page.locator('.edge-label')
    const checkCaptions = async (expected: string[]) => {
      assert.deepEqual(await captions.allTextContents(), expected)
      assert(await captions.evaluateAll(elements => {
        const plot = document.querySelector('.map-plot')?.getBoundingClientRect()
        const boxes = elements.map(element => element.getBoundingClientRect())
        return plot && boxes.every((box, index) => box.width && box.height && box.top >= plot.top && box.bottom <= plot.bottom
          && box.left >= plot.left && box.right <= plot.right && boxes.slice(index + 1).every(other =>
            box.right <= other.left || other.right <= box.left || box.bottom <= other.top || other.bottom <= box.top))
      }))
    }
    const nodes = ['alpha', 'beta', 'gamma', 'middle', 'report'].map(id => ({ id, kind: 'agent', body: null }))
    const labels = ['first', 'second', 'third', 'fourth']
    const edges = labels.map((input, index) => ({ source: nodes[index]?.id, target: 'report', kinds: ['input'], input }))
    edges.push({ source: 'beta', target: 'middle', kinds: ['input'], input: 'data' })
    const items = [row(4, 'run.failed'), row(3, 'node.upstream_failed', 'report', 3),
      row(2, 'node.failed', 'alpha', 1), row(1, 'run.started')]
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: { nodes, edges } } }))
    await page.setViewportSize({ width: 1440, height: 1320 })
    await page.goto(url)
    await page.locator('#map-report').press('Enter')
    await page.evaluate(async () => { await document.fonts.ready })

    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      for (const name of ['Fit graph', 'Actual size']) {
        await page.getByRole('button', { name }).press('Enter')

        await checkCaptions(labels)
        await page.locator('.graph-stage').screenshot({ path: join(output, 'join-' + colorScheme + '-' + name.replace(' ', '-') + '.png') })
      }
    }
    assert.match(await page.locator('#map-report').innerText(), /Upstream step failed/u)
    assert.equal(await page.locator('#step-title').getAttribute('aria-describedby'), 'map-report')
    assert.equal(await page.locator('#map-report [data-shape="failure"]').count(), 1)
    assert.equal(await page.locator('.edge-label[data-wire="skipped"], .edge-label[data-wire="chosen"]').count(), 0)
    await page.getByRole('button', { name: 'Steps', exact: true }).press('Enter')
    assert.match(await page.locator('#map-report').innerText(), /Upstream step failed/u)

    const producers = Array.from({ length: 14 }, (_, i) => 'p' + String(i))
    const inputs = [...producers, 'middle'].map(source => ({ source, target: 'report', kinds: ['input'], input: 'in_' + source }))
    const parallel = {
      nodes: [...producers, 'middle', 'report'].map(id => ({ id, kind: 'agent', body: null })),
      edges: [{ source: 'p13', target: 'middle', kinds: ['input'], input: 'data' }, ...inputs],
    }
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items: [
      row(4, 'run.failed'), row(3, 'node.upstream_failed', 'report', 3), row(2, 'node.failed', 'p0', 1), row(1, 'run.started'),
    ] } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root: parallel } }))
    await page.goto(url)
    await page.locator('#map-report').waitFor()
    await page.evaluate(async () => { await document.fonts.ready })
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      await page.getByRole('button', { name: 'Fit graph' }).press('Enter')

      await checkCaptions(inputs.map(edge => edge.input))
      await page.locator('.graph-stage').screenshot({ path: join(output, 'join-parallel-' + colorScheme + '.png') })
    }
    diagnostics.check()
  }, false, true)
}

export async function runTopologyChecks(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const details = page.locator('.step-overview')
    const entries = page.getByRole('list', { name: 'Run events' })
    const root = { nodes: [{ id: 'assemble', kind: 'command', body: null }], edges: [] }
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
  }, true, true)
  for (const personal of [true, false]) {
    await journey('disabled', async (page, diagnostics) => {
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
    }, personal, true)
  }
  await journey('disabled', async (page, diagnostics) => {
    const items = [row(4, 'wait.opened', 'confirm_size', 2), row(3, 'node.waiting', 'confirm_size', 2),
      row(2, 'node.ready', 'confirm_size', 2), row(1, 'run.started')]
    const root = { nodes: [{ id: 'confirm_size', kind: 'command', body: null }], edges: [] }
    const details = page.locator('.step-overview')
    await page.route(pagePath, route => route.fulfill({ json: { ...history, items } }))
    await page.route(version, route => route.fulfill({ json: { ...topology, root } }))

    await page.goto(url)
    await details.waitFor()

    assert.match(await details.innerText(), /This step opened an event wait/u)
    assert.doesNotMatch(await details.innerText(), /Another step may be using the worker/u)
    diagnostics.check()
  }, true, true)
  await journey('disabled', async (page, diagnostics) => {
    const root = { nodes: [{ id: 'select_region', kind: 'command', body: null }], edges: [] }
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
  }, true, true)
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
  await journey('enabled', async (page, diagnostics) => {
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
  }, false, true)

  await journey('enabled', async (page, diagnostics) => {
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
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    let reads = 0
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, async (route, request) => {
      assert.equal(request.method(), 'GET')
      assert.equal(await request.headerValue('authorization'), null)
      assert.equal(request.postData(), null)
      reads++
      await route.fulfill({ json: topology })
    })
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const canvas = page.getByRole('region', { name: 'Graph canvas' })
    const details = page.locator('.step-overview')
    const rows = page.getByRole('list', { name: 'Run events' }).locator('li')

    await page.goto(url)
    await canvas.waitFor()

    assert.equal(reads, 1)
    assert.equal(await button('Account and access, reviewer, R').locator('bdi').innerText(), 'R')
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

    await button('View branch decision').press('Enter')
    const dialog = page.getByRole('dialog', { name: 'Node instance' })
    await dialog.waitFor()

    assert(await dialog.locator('.event-targets').getByText('manual').isVisible())
    await page.keyboard.press('Escape')
    await checkKeyboardFocus(button('View branch decision'))

    await page.locator('#map-route').press('Enter')
    await button('View branch decision').press('Enter')
    await dialog.waitFor()

    assert(await dialog.locator('.event-targets').getByText('manual').isVisible())
    await page.keyboard.press('Escape')
    await checkKeyboardFocus(button('View branch decision'))
    assert.equal(await details.locator('.map-relation > b').evaluate(badge => getComputedStyle(badge).whiteSpace), 'nowrap')
    await page.locator('#map-manual').press('Enter')

    await button('Inspect step and attempts').press('Enter')
    await dialog.getByRole('button', { name: /Inspect attempt/u }).press('Enter')

    assert(await page.getByRole('dialog', { name: 'Attempt' }).isVisible())
    await page.keyboard.press('Escape')
    await checkKeyboardFocus(button('Inspect step and attempts'))

    await page.locator('.instance-events summary').press('Enter')
    await button('Only this step’s events').click()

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
    await button('Clear filter').click()
    assert.equal(await rows.count(), history.items.length)
    assert.doesNotMatch(await page.locator('.timeline-observed').innerText(), /of 8 on this page/u)

    await page.getByRole('combobox', { name: 'Graph links' }).selectOption('main')

    assert.equal(await canvas.locator('path[data-wire]').count(), 3)
    await page.getByRole('combobox', { name: 'Graph links' }).selectOption('all')
    const zoom = page.getByRole('button', { name: /^Actual size, current zoom /u })
    const initial = await zoom.innerText()
    await button('Zoom in').click()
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

    await button('Find step').press('Enter')
    await page.getByRole('searchbox').fill('link')
    await page.getByRole('dialog').getByRole('button', { name: 'link' }).press('Enter')

    assert.equal(await details.locator('h2').innerText(), 'link')
    assert.match(await details.innerText(), /Skipped by/u)
    assert.equal(await inFrame(), true)
    await checkKeyboardFocus(details.locator('h2'))
    await button('Close step details').press('Enter')
    await checkKeyboardFocus(page.locator('#map-link'))
    await button('Find step').press('Enter')
    const search = page.getByRole('searchbox')
    await search.fill('unknown')
    await search.press('Enter')

    assert(await page.getByText('No matching steps in this graph.').isVisible())

    await page.keyboard.press('Escape')
    await checkKeyboardFocus(button('Find step'))
    await button('Find step').click()
    await button('Close search').click()
    assert(await button('Find step').evaluate(element => document.activeElement === element))
    await button('Find step').press('Enter')
    assert.equal(await search.inputValue(), '')
    await search.fill('  MaN ')
    await search.press('Enter')

    assert.equal(await details.locator('h2').innerText(), 'manual')
    await checkKeyboardFocus(details.locator('h2'))
    await button('Steps').click()
    await page.locator('#map-manual').press('Enter')
    assert.equal(await details.locator('h2').innerText(), 'manual')
    await button('Graph').click()
    await appearance(page, output, 'graph-overlay')
    await page.locator('.map-steps').waitFor()
    assert.equal(await page.locator('.map-step').count(), 4)
    assert.match(await page.locator('#map-manual small').innerText(), /742 ms/u)

    await button('Graph').press('Enter')
    assert.equal(await page.locator('.zoom-level').innerText(), '100%')
    assert(await page.locator('#map-manual').evaluate(element => {
      const card = element.getBoundingClientRect()
      const plot = element.closest('.map-plot')?.getBoundingClientRect()
      return plot && card.left >= plot.left && card.right <= plot.right
    }))

    const fitsOnRequest = await button('Fit graph').evaluate(element => {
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
    assert.equal(reads, 1)
    diagnostics.check()
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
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
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const latest = {
      ...history, next_cursor: 'history',
      items: [row(102, 'run.failed'), row(101, 'node.failed', 'manual', 4),
        ...Array.from({ length: 98 }, (_, i) => row(100 - i, 'run.observed'))],
    }
    const earlier = { ...history, items: [row(2, 'node.running', 'manual', 4), row(1, 'node.succeeded', 'match', 1)] }
    const records = page.getByRole('list', { name: 'Run events' }).locator('li')
    const links = page.getByRole('combobox', { name: 'Graph links' })
    const extended = { ...topology, root: {
      nodes: [...rootBody.nodes, { id: 'done', kind: 'command', body: null }],
      edges: [...rootBody.edges, { source: 'manual', target: 'done', kinds: ['input'] },
        { source: 'match', target: 'done', kinds: ['control'] }],
    } }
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
    await button('Zoom in').click()
    const scale = page.getByRole('button', { name: /^Actual size, current zoom /u })
    const zoom = await scale.innerText()
    await page.locator('.instance-events summary').press('Enter')
    await button('Only this step’s events').click()
    assert.equal(await records.count(), 1)

    await button('Earlier events').click()
    await page.locator('#map-match').getByText('Succeeded').waitFor()

    assert.equal(reads, 1)
    assert.equal(await links.inputValue(), 'main')
    assert.equal(await scale.innerText(), zoom)
    assert.equal(await records.count(), 2)
    assert.equal(await button('Clear filter').count(), 0)
    assert.match(await page.locator('#map-manual').innerText(), /Running/u)
    assert.equal(await page.locator('.edge-label').count(), 0)
    assert.match(await page.locator('.step-overview').innerText(), /Earlier page/u)
    await button('Reload latest').click()
    await page.locator('#map-manual').getByText('Failed').waitFor()
    assert.equal(await records.count(), 100)
    assert.equal(reads, 1)
    assert.equal(await scale.innerText(), zoom)
    diagnostics.check()
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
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
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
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
  }, false, true)

  await journey('enabled', async (page, diagnostics) => {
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
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const nodes = Array.from({ length: 200 }, (_, index) => ({
      id: index === 199 ? 'step' : 'step_' + String(index), kind: 'command', body: null,
    }))
    const edges = nodes.slice(1).map(({ id }, index) => ({ source: 'step_' + String(index), target: id, kinds: ['control'] }))
    const button = (name: string) => page.getByRole('button', { name, exact: true })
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
    await button('Actual size, current zoom 100%').waitFor()

    assert(await page.locator('#map-step_0').evaluate(element => {
      const plot = element.closest('.map-plot')?.getBoundingClientRect()
      const card = element.getBoundingClientRect()
      return plot && card.left >= plot.left && card.right <= plot.right
    }))

    await button('Fit graph').press('Enter')

    await fits()

    await button('Find step').press('Enter')

    assert.equal(await page.getByRole('dialog').getByRole('listitem').count(), 50)
    assert.match(await page.getByRole('dialog').innerText(), /Showing 50 of 200/u)

    const search = page.getByRole('searchbox')
    await search.fill('step')
    await search.press('Enter')
    await checkKeyboardFocus(page.locator('#step-title'))

    assert.equal(await page.locator('#step-title').innerText(), 'step')
    assert.equal(await button('Actual size, current zoom 100%').innerText(), '100%')
    assert(await last.evaluate(element => {
      const outer = element.closest('.map-canvas')?.getBoundingClientRect()
      const rect = element.getBoundingClientRect()
      return outer && rect.width >= 150 && rect.left >= outer.left && rect.right <= outer.right
    }))

    await button('Fit graph').click()

    await fits()
    diagnostics.check()
  }, false, true)

  for (const pending of [false, true]) {
    await journey('disabled', async (page, diagnostics) => {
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
    }, false, true)
  }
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

export async function checkBenchmarkScatter(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const axis = page.getByLabel('Horizontal axis')
    const plot = page.locator('.benchmark-plot')
    const points = plot.getByRole('button')
    const cards = page.locator('.benchmark-key button')
    const scores = ['code', 'original', 'small', 'medium', 'large'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null,
      profile: index ? { name: variant_id, harness: 'local', model: 'test', skills: [], subscription: true } : null,
      pass_rate: index ? 1 : 0, first_round_pass: index ? 1 : 0, all_round_stability: index ? 1 : 0,
      incomplete: 0, defect_masked: false, pareto: !index, usd_estimate: index ? null : '0', known_usd: '0',
      human_minutes: null, tokens: [0, 45212, 36949, null, null][index],
      latency_ms: [0.01, 257586.66899999997, 489254.116, 223541.921, 546116.743][index],
    }))
    const matrix = { mode: 'live', checker: 'a'.repeat(64), baseline: 'original', state: 'finished',
      completed: 5, trials: 5, scores, rows: [] }
    const entry = { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key: 'sample', matrix }
    const complete = { ...entry, matrix: { ...matrix, scores: scores.map((score, i) => ({ ...score, tokens: i ? 12000 + i : 0 })) } }
    let current: typeof entry = complete
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route => route.fulfill({ json: {
      run_id: run, version_id: pin.graph_version_id, graph: pin.graph, sample: [run], can_review: false, judge_enabled: false,
      elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
      known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: [current], causes: [],
    } }))
    const checkPlot = async (width: number) => {
      await page.setViewportSize({ width, height: 844 })
      await plot.scrollIntoViewIfNeeded()
      await page.evaluate(async () => { await document.fonts.ready })
      const prefix = current === complete ? 'complete-' : 'mixed-'
      await plot.screenshot({ path: join(output, prefix + await axis.inputValue() + '-' + String(width) + '.png') })

      assert.equal(await points.count(), 5)
      assert.deepEqual(await plot.locator('.benchmark-mark').allTextContents(), ['A', 'B', 'C', 'D', 'E'])
      assert(await plot.evaluate(element => {
        const box = element.getBoundingClientRect()
        const circles = Array.from(element.querySelectorAll('circle'), circle => circle.getBoundingClientRect())
        return circles.length === 5 && box.right <= innerWidth && box.left >= 0 && element.scrollWidth <= element.clientWidth
          && Array.from(element.querySelectorAll('circle, text')).every(item => {
            const rect = item.getBoundingClientRect()
            return rect.left >= box.left && rect.right <= box.right && rect.top >= box.top && rect.bottom <= box.bottom && rect.height >= 12
          }) && circles.every((rect, i) => circles.slice(0, i).every(other => Math.hypot(rect.x - other.x, rect.y - other.y) >= rect.width))
      }))
    }
    await page.setViewportSize({ width: 320, height: 844 })
    await page.goto(url)
    await button('More').press('Enter')

    await button('Task waits and process review').press('Enter')
    await plot.waitFor()

    assert.equal(await axis.inputValue(), 'tokens')
    assert.equal(await page.getByText(/Pareto frontier/u).count(), 0)
    assert.equal(await plot.locator('polyline').count(), 0)
    assert.match(await cards.first().innerText(), /USD 0 · 0 tokens · 10 µs/u)
    assert.match(await cards.last().innerText(), /Unknown price · Known USD 0 · 12004 tokens · 9\.1 min/u)
    await checkPlot(320)
    await checkPlot(390)

    current = entry

    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await plot.waitFor()

    assert.equal(await axis.inputValue(), 'latency')
    assert.match(await cards.last().innerText(), /Unknown tokens · 9\.1 min/u)
    await checkPlot(320)
    await checkPlot(390)
    await checkPlot(1280)

    await axis.selectOption('tokens')
    await points.last().press('Space')

    assert.equal(await cards.last().getAttribute('aria-pressed'), 'true')
    assert.match(await page.locator('.benchmark [aria-live]').innerText(), /Mean latency 9\.1 min \(546116\.743 ms\)/u)
    assert.equal(await plot.getByRole('button', { name: /Unknown tokens/iu }).count(), 2)
    await checkPlot(320)
    await checkPlot(390)

    await axis.selectOption('cost')
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await plot.waitFor()

    assert.equal(await axis.inputValue(), 'cost')
    assert.equal(await plot.locator('polyline').count(), 1)
    assert.equal(await cards.getByText('Pareto frontier · USD').count(), 1)
    assert(await plot.evaluate(element => {
      const edge = element.querySelector('rect')?.getBoundingClientRect().left
      return edge !== undefined && Array.from(element.querySelectorAll('circle')).every((circle, i) =>
        i ? circle.getBoundingClientRect().left > edge : circle.getBoundingClientRect().right < edge)
    }))
    await checkPlot(320)
    await checkPlot(390)
    await checkPlot(1280)

    await axis.selectOption('latency')
    await axis.press('Tab')
    await page.keyboard.press('Enter')

    await checkKeyboardFocus(points.first())
    assert.equal(await page.getByText(/Pareto frontier/u).count(), 0)
    assert.equal(await plot.locator('polyline').count(), 0)
    assert.equal(await cards.first().getAttribute('aria-pressed'), 'true')
    assert.match(await page.locator('.benchmark [aria-live]').innerText(), /Mean latency 10 µs \(0\.01 ms\)/u)

    await cards.nth(1).click()

    assert.equal(await cards.nth(1).getAttribute('aria-pressed'), 'true')
    assert.match(await page.locator('.benchmark [aria-live]').innerText(), /Mean latency 4\.3 min \(257586\.669 ms\)/u)
    assert.equal(await cards.nth(1).locator('.benchmark-time').getAttribute('title'), '257586.669 ms')
    assert.match(await points.nth(1).getAttribute('aria-label') ?? '', /257586\.669 ms/u)
    assert(!(await page.locator('.benchmark').innerText()).includes('257586.66899999997'))
    diagnostics.check()
  }, false, true)
}

export async function checkInterruptedComparisons() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const entry = { run_id: run, version_id: pin.graph_version_id, at: recorded }
    const checker = 'a'.repeat(64)
    const comparison = { checker, trials: 3, scores: [], cases: [], reason: 'result_unavailable', state: 'cancelled' }
    const scores = ['original', 'candidate'].map(variant_id => ({ variant_id, version_id: pin.graph_version_id,
      pass_rate: 0, first_round_pass: 0, all_round_stability: 0, incomplete: 1, defect_masked: false,
      pareto: false, usd_estimate: null, known_usd: null, human_minutes: null, tokens: null, latency_ms: null }))
    const matrix = { mode: 'recorded', checker, baseline: 'original', completed: 0, trials: 2, scores,
      rows: scores.map(({ variant_id }) => ({ variant_id, case_id: 'claim', repeat: 1, outcome: 'incomplete',
        change: 'unpaired', defect_masked: false })) }
    const entries = [
      { ...entry, action: 'benchmark', key: 'pair', comparison },
      { ...entry, action: 'matrix_run', key: 'matrix-failure', matrix: { ...matrix, state: 'failed' } },
      { ...entry, action: 'matrix_run', key: 'matrix-stop', matrix: { ...matrix, state: 'cancelled' } },
      { ...entry, action: 'matrix_run', key: 'matrix-timeout', matrix: { ...matrix, state: 'timeout' } },
    ]
    const pending = [
      { ...entry, action: 'benchmark', key: 'pair', comparison: { ...comparison, state: 'running', reason: 'partial' } },
      { ...entry, action: 'matrix_run', key: 'matrix-timeout', matrix: { ...matrix, state: 'running' } },
    ]
    let refreshed = false
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route => route.fulfill({ json: {
      run_id: run, version_id: pin.graph_version_id, graph: pin.graph, sample: [run], can_review: true, outcomes: ['accept'],
      elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
      known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], causes: [],
      entries: refreshed ? entries : pending,
    } }))
    const receipts = page.locator('.process-review .workflow-view').filter({ hasText: checker })
    const checkUnscored = async (count: number) => {
      await page.evaluate(async () => { await document.fonts.ready })
      assert.equal(await receipts.count(), count)
      assert.equal(await receipts.getByText(/Pass rates are unknown/u).count(), count)
      assert.equal(await receipts.locator('table, .benchmark-plot').count(), 0)
      assert.doesNotMatch((await receipts.allInnerTexts()).join(' '), /0%/u)
      assert(await receipts.evaluateAll(elements => elements.every(element => element.scrollWidth <= element.clientWidth
        && element.getBoundingClientRect().left >= 0 && element.getBoundingClientRect().right <= innerWidth)))
    }
    await page.setViewportSize({ width: 320, height: 844 })
    await page.goto(url)
    await button('More').press('Enter')

    await button('Task waits and process review').press('Enter')
    await button('Stop comparison pair').waitFor()

    assert(await button('Stop comparison matrix-timeout').isEnabled())
    assert.equal(await receipts.getByText('Running', { exact: true }).count(), 2)
    await checkUnscored(2)

    refreshed = true

    await button('Refresh review').press('Enter')
    await page.getByText('matrix-failure', { exact: true }).waitFor()

    await checkUnscored(4)
    const pair = page.getByRole('region', { name: 'Paired comparison' })
    assert(await pair.getByText('pair', { exact: true }).isVisible())
    assert.match(await pair.innerText(), /Cancelled[\s\S]*0 of 3 checks[\s\S]*result unavailable/iu)
    for (const [key, state] of [['matrix-failure', 'Failed'], ['matrix-stop', 'Cancelled'], ['matrix-timeout', 'Timed out']] as const) {
      const receipt = receipts.filter({ hasText: key })
      assert(await receipt.getByText(state, { exact: true }).isVisible())
      assert.match(await receipt.innerText(), /0 of 2 trials/u)
    }
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
    diagnostics.check()
  }, false, true)
}

export async function checkJudgeSettings(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const toggle = page.getByRole('switch', { name: 'AI judge' })
    const settings = { enabled: false, include_output: false, include_input: false, criterion: null,
      allow_input: true, allow_output: true, revision: 'c'.repeat(64), criterion_from_graph: false,
      step: 'route', destination: 'Local model' }
    const question = 'Did the response follow the routing rule?'
    const updated = { ...settings, enabled: true, include_input: true, criterion: question, revision: 'd'.repeat(64) }
    const savedAgain = { ...updated, include_output: true, revision: 'e'.repeat(64) }
    let policy: unknown = settings
    let entries: { key: string; [name: string]: unknown }[] = []
    let failNextPost = false
    let failNextGet503 = false
    let postGate: { arrived: () => void; release: Promise<void> } | null = null
    const commands: Record<string, unknown>[] = []
    const keys: string[] = []
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (failNextGet503) {
          failNextGet503 = false
          await route.fulfill({ status: 503, json: { error: { code: 'API011', message: 'unavailable', retryable: true } } })
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: pin.graph, sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries, causes: [],
          can_review: true, outcomes: ['hold', 'process'], judge_settings: policy } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      commands.push(operation)
      keys.push(key)
      if (failNextPost) {
        failNextPost = false
        await route.abort('failed')
        return
      }
      if (postGate) {
        const gate = postGate
        postGate = null
        gate.arrived()
        await gate.release
      }
      if (operation.action === 'draft') {
        await route.fulfill({ status: 422, json: { error: { code: 'API003', message: 'invalid draft', retryable: false } } })
        return
      }
      if (operation.action === 'judge_settings') {
        policy = operation.revision === updated.revision ? savedAgain : updated
        await route.fulfill({ json: { run_id: run, key, judge_settings: policy } })
        return
      }
      const assessment = { task_id: operation.task_id, step: 'route', checker: 'a'.repeat(64), rubric: 'step_review.v1',
        check: 'pass', reason: null, judge: entries.length > 1 ? 'insufficient_evidence' : 'unavailable',
        citation: null, judge_microusd: null, model: null, needs_human_review: true }
      const savedEntry = { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'assess', key, assessment }
      entries = [...entries, savedEntry]
      await route.fulfill({ json: { run_id: run, key, entry: savedEntry } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('No pending task waits.', { exact: true }).waitFor()
    await page.getByText('Evaluate this run or prepare a case').press('Enter')

    await toggle.press('Space')

    assert(await page.getByLabel('Step output', { exact: true }).isChecked())
    assert(!(await page.getByLabel('Step inputs', { exact: true }).isChecked()))
    assert(await button('Assess').isDisabled())
    assert(await button('Save AI judge').isDisabled())

    await page.getByRole('textbox', { name: /Judge question/u }).fill(question)
    await page.getByLabel('Step output', { exact: true }).press('Space')

    assert(await button('Save AI judge').isDisabled())

    await page.getByLabel('Step inputs', { exact: true }).press('Space')
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      await page.setViewportSize({ width: colorScheme === 'light' ? 1280 : 320, height: 900 })
      const form = page.locator('.judge-settings')

      assert(await form.evaluate(el => el.scrollWidth <= el.clientWidth && el.getBoundingClientRect().right <= innerWidth))
      await form.screenshot({ path: join(output, 'judge-' + colorScheme + '.png') })
    }
    await button('Save AI judge').press('Enter')
    await page.getByText('AI judge settings saved.').waitFor()

    assert.deepEqual(commands, [{ action: 'judge_settings', revision: settings.revision, enabled: true,
      include_output: false, include_input: true, criterion: question }])
    await checkKeyboardFocus(toggle)
    assert(await button('Assess').isEnabled())

    const assessTask = page.locator('.process-review input[name="task"]').first()
    const draftTask = page.locator('.process-review input[name="task"]').nth(1)
    assert.equal(await assessTask.inputValue(), '')
    assert(!(await assessTask.getAttribute('readonly') !== null))

    await assessTask.fill('routing')
    await page.locator('.process-review select[name="expected"]').selectOption('process')
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    assert.equal(await assessTask.inputValue(), 'routing')
    assert.equal(await page.locator('.process-review select[name="expected"]').inputValue(), 'process')

    failNextPost = true
    await button('Assess').press('Enter')
    await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()

    assert.equal(await assessTask.inputValue(), 'routing')
    assert.equal(await page.locator('.process-review select[name="expected"]').inputValue(), 'process')

    await draftTask.fill('other-task')
    await page.locator('.process-review input[name="case"]').fill('case-1')
    await page.locator('.process-review input[name="revision"]').fill('a'.repeat(40))
    await button('Prepare case draft').press('Enter')
    await page.getByText('Invalid review request. Check the case pins, rule, inputs and limits.').waitFor()

    entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'assess', key: 'other-operator',
      assessment: { task_id: 'routing', step: 'route', checker: 'a'.repeat(64), rubric: 'step_review.v1',
        check: 'pass', reason: null, judge: 'not_selected', citation: null, judge_microusd: null, model: null,
        needs_human_review: false } }]
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    let arrived!: () => void
    const entered = new Promise<void>(resolve => { arrived = resolve })
    let releasePost!: () => void
    const release = new Promise<void>(resolve => { releasePost = resolve })
    postGate = { arrived, release }
    const submitting = button('Assess').press('Enter')
    await entered
    assert(await button('Assess').isDisabled())
    await button('Assess').click({ force: true })
    assert.equal(commands.length, 4)
    releasePost()
    await submitting
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await page.getByText('Review saved. Release remains manual.').waitFor()

    assert.equal(keys[3], keys[1])
    assert.deepEqual(commands[3], { action: 'assess', expected: 'process', task_id: 'routing', judge_revision: updated.revision })
    assert.equal(await assessTask.inputValue(), 'routing')
    assert(await assessTask.getAttribute('readonly') !== null)
    assert.equal(await draftTask.inputValue(), 'other-task')
    assert(await page.getByText(/Using the task reference already recorded on this run/u).isVisible())
    assert(await page.getByText(/No judge verdict was completed/u).isVisible())

    await button('Assess').press('Enter')
    await page.getByText('No judge call was sent. Each selected step source must be present and fit within 2,048 UTF-8 bytes.').waitFor()
    assert.equal(commands.length, 5)
    assert.deepEqual(commands[4], { action: 'assess', expected: 'process', task_id: 'routing', judge_revision: updated.revision })
    assert.notEqual(keys[4], keys[3])
    assert.match(await page.locator('.process-review').innerText(), /Eligible\s+1[\s\S]*Selected\s+1[\s\S]*Scored\s+0[\s\S]*Unknown\s+1/u)

    await page.getByLabel('Step output', { exact: true }).press('Space')
    assert(await button('Save AI judge').isEnabled())
    failNextPost = true
    await button('Save AI judge').press('Enter')
    await page.getByText('AI judge settings outcome unknown. Refresh review to check the current settings before retrying.').waitFor()
    assert.equal(await page.getByText(/saved an entry/u).count(), 0)
    assert(await button('Save AI judge').isEnabled())

    failNextGet503 = true
    await button('Save AI judge').press('Enter')
    await page.getByText('AI judge settings saved, but refreshing the review failed. Choose Refresh review to sync the latest run evidence.').waitFor()
    assert.equal(keys[6], keys[5])
    assert.equal(await button('Save AI judge').count(), 0)
    assert.equal(await button('Discard changes').count(), 0)
    assert(await page.getByLabel('Step output', { exact: true }).isChecked())
    assert(await button('Assess').isEnabled())
    await button('Assess').press('Enter')
    await page.getByText('Review saved. Release remains manual.').waitFor()
    assert.equal(commands.length, 8)
    assert.deepEqual(commands[7], { action: 'assess', expected: 'process', task_id: 'routing', judge_revision: savedAgain.revision })

    policy = { ...settings, criterion_from_graph: true, criterion: question, allow_output: false }
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await toggle.press('Space')

    assert(await page.getByText(question).isVisible())
    assert.equal(await page.getByRole('textbox', { name: /Judge question/u }).count(), 0)
    assert(await page.getByLabel('Step output', { exact: true }).isDisabled())
    assert(!(await page.getByLabel('Step output', { exact: true }).isChecked()))
    assert(await button('Save AI judge').isDisabled())
    policy = { ...settings, allow_input: false, allow_output: false, destination: null }
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    assert(await page.getByText(/Ask an administrator to configure a judge/u).isVisible())
    assert(await toggle.isDisabled())
    assert(await button('Assess').isEnabled())
    assert.deepEqual(diagnostics.events, [
      { kind: 'requestfailed', detail: 'net::ERR_FAILED' },
      { kind: 'console', detail: 'Failed to load resource: net::ERR_FAILED' },
      { kind: 'http', detail: '422' },
      { kind: 'console', detail: 'Failed to load resource: the server responded with a status of 422 (Unprocessable Entity)' },
      { kind: 'requestfailed', detail: 'net::ERR_FAILED' },
      { kind: 'console', detail: 'Failed to load resource: net::ERR_FAILED' },
      { kind: 'http', detail: '503' },
      { kind: 'console', detail: 'Failed to load resource: the server responded with a status of 503 (Service Unavailable)' },
    ])
  }, false, true)
}

export async function checkReviewRecovery() {
  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    let entries: { key: string; [name: string]: unknown }[] = []
    let nextGetStatus: 'ok' | 'budget' | 'abort' = 'ok'
    let nextPostMode: 'ok' | 'budget' | 'lost_saved' = 'ok'
    let previewMode: 'ok' | 'budget' | 'denied' | 'cookie_abort' = 'ok'
    let matrixRunMode: 'ok' | 'budget' = 'ok'
    let holdNextGet: { arrived: () => void; release: Promise<void>; entries: unknown[] } | null = null
    let holdDraftPost: { arrived: () => void; release: Promise<void> } | null = null
    let holdMatrixRun: { arrived: () => void; release: Promise<void> } | null = null
    const matrixKeys: string[] = []
    const keys: string[] = []
    const commands: Record<string, unknown>[] = []
    const budgetBody = { error: { code: 'API002', message: 'limit', retryable: false, details: { reason: 'read_budget_exceeded' } } }
    const scores = ['code', 'baseline'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
      pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
      defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
      human_minutes: null, tokens: index ? 10 : 0, latency_ms: index ? 20 : 10,
    }))
    const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
      state: 'running', completed: 0, trials: 2, scores, rows: [] }
    const finishedMatrix = { ...runningMatrix, state: 'finished', completed: 2 }
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (holdNextGet) {
          const gate = holdNextGet
          holdNextGet = null
          gate.arrived()
          await gate.release
          await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
            elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
            known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: gate.entries, causes: [],
            can_review: true, judge_enabled: true } })
          return
        }
        const mode = nextGetStatus
        nextGetStatus = 'ok'
        if (mode === 'budget') {
          await route.fulfill({ status: 409, json: budgetBody })
          return
        }
        if (mode === 'abort') {
          await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: 'e'.repeat(64), secure: true, sameSite: 'Strict' }])
          await route.abort('failed')
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries, causes: [],
          can_review: true, judge_enabled: true } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      keys.push(key)
      commands.push(operation)
      const mode = nextPostMode
      nextPostMode = 'ok'
      if (mode === 'budget') {
        await route.fulfill({ status: 409, json: budgetBody })
        return
      }
      if (operation.action === 'matrix_preview') {
        const previewState = previewMode
        previewMode = 'ok'
        if (previewState === 'budget') {
          await route.fulfill({ status: 409, json: budgetBody })
          return
        }
        if (previewState === 'denied') {
          await route.fulfill({ status: 403, json: { error: { code: 'API005', message: 'denied', retryable: false } } })
          return
        }
        if (previewState === 'cookie_abort') {
          await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: 'f'.repeat(64), secure: true, sameSite: 'Strict' }])
          await route.abort('failed')
          return
        }
        const preview = {
          mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
          checker: 'ci_decision.v1', state: 'preview', plan_digest: 'b'.repeat(64),
          publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
          trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
          limits: operation.limits, variants: [{ variant_id: 'baseline' }],
          preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
            { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
        }
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_preview', key, matrix: preview } } })
        return
      }
      if (operation.action === 'draft') {
        if (holdDraftPost) {
          const gate = holdDraftPost
          holdDraftPost = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ json: { run_id: run, key, draft: { run_id: run, version_id: pin.graph_version_id,
          case_id: operation.case_id, task_id: operation.task_id, revision: operation.revision,
          source: operation.source, reproducible: false } } })
        return
      }
      if (operation.action === 'matrix_run') {
        matrixKeys.push(key)
        if (holdMatrixRun) {
          const gate = holdMatrixRun
          holdMatrixRun = null
          gate.arrived()
          await gate.release
        }
        const runState = matrixRunMode
        matrixRunMode = 'ok'
        if (runState === 'budget') {
          await route.fulfill({ status: 409, json: budgetBody })
          return
        }
        entries = [...entries, { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key, matrix: finishedMatrix }]
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_run', key, matrix: finishedMatrix } } })
        return
      }
      const savedEntry = { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'assess', key,
        assessment: { task_id: operation.task_id, step: 'triage', checker: 'ci_decision.v1', rubric: 'ci_quote.v1',
          check: 'pass', reason: null, judge: operation.judge ? 'supports' : 'not_selected', citation: null,
          judge_microusd: null, model: operation.judge ? 'test-judge' : null, needs_human_review: false } }
      entries = [...entries, savedEntry]
      if (mode === 'lost_saved') {
        await route.abort('failed')
        return
      }
      await route.fulfill({ json: { run_id: run, key, entry: savedEntry } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Evaluate this run or prepare a case').press('Enter')

    const assessTask = page.locator('.process-review input[name="task"]').first()
    const consent = page.getByLabel('Send sanitized evidence to the configured judge')
    await assessTask.fill('ci-1')
    await consent.check()
    assert(await consent.isChecked())

    await button('Evaluate').press('Enter')
    await page.getByText('Review saved. Release remains manual.').waitFor()
    assert(!(await consent.isChecked()))
    assert.equal(commands[0]?.judge, true)

    await button('Evaluate').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(commands[1]?.judge, false)

    await consent.check()
    nextPostMode = 'budget'
    await button('Evaluate').press('Enter')
    await page.getByText('Review timed out or exceeded the response limit. Refresh review to check for a saved entry before retrying with the same request key.').waitFor()
    assert(await consent.isChecked())

    nextGetStatus = 'budget'
    await button('Refresh review').press('Enter')
    await page.getByText('Review timed out or exceeded the response limit. Retry in a moment.').waitFor()
    assert(await consent.isChecked())

    nextPostMode = 'lost_saved'
    await button('Evaluate').press('Enter')
    await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
    assert.equal(keys[3], keys[2])
    assert(await consent.isChecked())

    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(!(await consent.isChecked()))

    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')

    previewMode = 'budget'
    await button('Preview benchmark').press('Enter')
    await page.locator('.benchmark-builder').getByText('Review timed out or exceeded the response limit. Retry in a moment.').waitFor()

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    matrixRunMode = 'budget'
    await button('Check recordings').press('Enter')
    await page.locator('.benchmark-builder').getByText('Review timed out or exceeded the response limit. Refresh review to check for a saved entry before retrying with the same request key.').waitFor()
    await button('Retry benchmark with same key').waitFor()

    nextGetStatus = 'budget'
    await button('Refresh review').press('Enter')
    await page.getByText('Review timed out or exceeded the response limit. Retry in a moment.').waitFor()
    assert(await button('Retry benchmark with same key').isVisible())

    let runArrived!: () => void
    const runStarted = new Promise<void>(resolve => { runArrived = resolve })
    let releaseRun!: () => void
    const runGate = new Promise<void>(resolve => { releaseRun = resolve })
    holdMatrixRun = { arrived: runArrived, release: runGate }
    await button('Retry benchmark with same key').press('Enter')
    await runStarted
    assert.equal(matrixKeys.length, 2)
    assert.equal(matrixKeys[1], matrixKeys[0])

    let draftArrived!: () => void
    const draftStarted = new Promise<void>(resolve => { draftArrived = resolve })
    let releaseDraft!: () => void
    const draftGate = new Promise<void>(resolve => { releaseDraft = resolve })
    holdDraftPost = { arrived: draftArrived, release: draftGate }
    await page.locator('.process-review input[name="task"]').nth(1).fill('ci-1')
    await page.locator('.process-review input[name="case"]').fill('case-draft')
    await page.locator('.process-review input[name="revision"]').fill('a'.repeat(40))
    await button('Prepare case draft').press('Enter')
    await draftStarted

    releaseRun()
    await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
    releaseDraft()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await page.getByLabel('Review and sanitize before saving to Git').waitFor()
    assert.match(await page.getByLabel('Review and sanitize before saving to Git').inputValue(), /"case_id": "case-draft"/u)
    assert.equal(await button('Retry benchmark with same key').count(), 0)
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

    let getArrived!: () => void
    const getStarted = new Promise<void>(resolve => { getArrived = resolve })
    let releaseGet!: () => void
    const getGate = new Promise<void>(resolve => { releaseGet = resolve })
    holdNextGet = { arrived: getArrived, release: getGate, entries }
    await button('Refresh review').press('Enter')
    await getStarted

    previewMode = 'denied'
    await button('Preview benchmark').press('Enter')
    await page.getByText('Check Operator and transcript access.').waitFor()
    assert(await button('Refresh review').isEnabled())
    assert(await button('Close process review').isEnabled())
    assert.equal(await page.getByText('Checking run evidence…').count(), 0)
    assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
    releaseGet()

    await button('Refresh review').press('Enter')
    await page.getByText('Build a Quality vs Cost benchmark').waitFor()
    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')
    previewMode = 'cookie_abort'
    await button('Preview benchmark').press('Enter')
    await page.getByText('Evaluate this run or prepare a case').waitFor({ state: 'detached' })
    assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    let abortGet = false
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (abortGet) {
        await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: 'e'.repeat(64), secure: true, sameSite: 'Strict' }])
        await route.abort('failed')
        return
      }
      await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
        elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
        known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: [], causes: [],
        can_review: true, judge_enabled: true } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Evaluate this run or prepare a case').waitFor()

    abortGet = true
    await button('Refresh review').press('Enter')
    await page.getByText('Evaluate this run or prepare a case').waitFor({ state: 'detached' })
    assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
  }, false, true)
}

export async function checkReviewPhases() {
  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const recorded = '2026-12-29T10:00:00.000000Z'
    const budgetBody = { error: { code: 'API002', message: 'limit', retryable: false, details: { reason: 'read_budget_exceeded' } } }
    const scores = ['code', 'baseline'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
      pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
      defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
      human_minutes: null, tokens: index ? 10 : 0, latency_ms: index ? 20 : 10,
    }))
    const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
      state: 'running', completed: 0, trials: 2, scores, rows: [] }
    const cancelledMatrix = { ...runningMatrix, state: 'cancelled' }
    const finishedMatrix = { ...runningMatrix, state: 'finished', completed: 2 }
    let entries: { key: string; [name: string]: unknown }[] = []
    let matrixRunMode: 'ok' | 'invalid' | 'conflict' = 'ok'
    let stopMode: 'ok' | 'budget' | 'conflict' = 'ok'
    let assessMode: 'ok' | 'invalid' | 'lost' | 'lost_saved' = 'ok'
    let failGetSequence: ('ok' | '500' | '503' | '403')[] = []
    let holdMatrixRun: { arrived: () => void; release: Promise<void> } | null = null
    let holdStopPost: { arrived: () => void; release: Promise<void> } | null = null
    let holdDraftPost: { arrived: () => void; release: Promise<void> } | null = null
    let holdPreviewPost: { arrived: () => void; release: Promise<void> } | null = null
    const stopKeys: string[] = []
    const stoppedMatrices = new Set<string>()
    const assessKeys: string[] = []
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        const next = failGetSequence.shift() ?? 'ok'
        if (next === '500') {
          await route.fulfill({ status: 500, json: { error: { code: 'API010', message: 'internal', retryable: false } } })
          return
        }
        if (next === '503') {
          await route.fulfill({ status: 503, json: { error: { code: 'API011', message: 'busy', retryable: true } } })
          return
        }
        if (next === '403') {
          await route.fulfill({ status: 403, json: { error: { code: 'API005', message: 'denied', retryable: false } } })
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries, causes: [],
          can_review: true, judge_enabled: true } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'matrix_preview') {
        const preview = {
          mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
          checker: 'ci_decision.v1', state: 'preview', plan_digest: 'b'.repeat(64),
          publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
          trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
          limits: operation.limits, variants: [{ variant_id: 'baseline' }],
          preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
            { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
        }
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_preview', key, matrix: preview } } })
        return
      }
      if (operation.action === 'matrix_run') {
        const mode = matrixRunMode
        matrixRunMode = 'ok'
        if (mode === 'invalid') {
          await route.fulfill({ status: 422, json: { error: { code: 'API003', message: 'expired source', retryable: false } } })
          return
        }
        if (mode === 'conflict') {
          await route.fulfill({ status: 409, json: { error: { code: 'API004', message: 'conflict', retryable: false } } })
          return
        }
        entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key, matrix: runningMatrix }, ...entries]
        if (holdMatrixRun) {
          const gate = holdMatrixRun
          holdMatrixRun = null
          gate.arrived()
          await gate.release
        }
        if (stoppedMatrices.has(key)) {
          await route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'cancelled', retryable: false } } })
          return
        }
        entries = entries.map(item => item.key === key ? { ...item, matrix: finishedMatrix } : item)
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_run', key, matrix: finishedMatrix } } })
        return
      }
      if (operation.action === 'stop') {
        stopKeys.push(key)
        const mode = stopMode
        stopMode = 'ok'
        if (mode === 'budget') {
          await route.fulfill({ status: 409, json: budgetBody })
          return
        }
        const targetKey = String(operation.benchmark_key)
        if (mode !== 'conflict') {
          stoppedMatrices.add(targetKey)
          entries = entries.map(item => item.key === targetKey ? { ...item, matrix: cancelledMatrix } : item)
        }
        if (holdStopPost) {
          const gate = holdStopPost
          holdStopPost = null
          gate.arrived()
          await gate.release
        }
        if (mode === 'conflict') {
          await route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'already finished', retryable: false } } })
          return
        }
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'stop', key, benchmark_key: targetKey, matrix: cancelledMatrix } } })
        return
      }
      if (operation.action === 'draft') {
        if (holdDraftPost) {
          const gate = holdDraftPost
          holdDraftPost = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ json: { run_id: run, key, draft: { run_id: run, version_id: pin.graph_version_id,
          case_id: operation.case_id, task_id: operation.task_id, revision: operation.revision,
          source: operation.source, reproducible: false } } })
        return
      }
      if (operation.action === 'preview') {
        if (holdPreviewPost) {
          const gate = holdPreviewPost
          holdPreviewPost = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'preview', key, comparison: { state: 'preview', plan_digest: 'c'.repeat(64),
            live_calls: 0, mode: 'recorded', checker: 'ci_decision.v1', budget: 'within',
            trials: 2, without_model: 1, usd_estimate: '0' } } } })
        return
      }
      assessKeys.push(key)
      const mode = assessMode
      assessMode = 'ok'
      if (mode === 'invalid') {
        await route.fulfill({ status: 422, json: { error: { code: 'API003', message: 'invalid', retryable: false } } })
        return
      }
      if (mode === 'lost') {
        await route.abort('failed')
        return
      }
      const savedEntry = { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'assess', key,
        assessment: { task_id: operation.task_id, step: 'triage', checker: 'ci_decision.v1', rubric: 'ci_quote.v1',
          check: 'pass', reason: null, judge: operation.judge ? 'supports' : 'not_selected', citation: null,
          judge_microusd: null, model: operation.judge ? 'test-judge' : null, needs_human_review: false } }
      entries = [savedEntry, ...entries]
      if (mode === 'lost_saved') {
        await route.abort('failed')
        return
      }
      await route.fulfill({ json: { run_id: run, key, entry: savedEntry } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    matrixRunMode = 'invalid'
    await button('Check recordings').press('Enter')
    await page.locator('.benchmark-builder').getByText('Invalid review request. Check the case pins, rule, inputs and limits.').waitFor()
    assert.equal(await page.locator('.benchmark-builder').getByText(/Execution unconfirmed/u).count(), 0)
    assert.equal(await button('Retry benchmark with same key').count(), 0)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    matrixRunMode = 'conflict'
    await button('Check recordings').press('Enter')
    await page.locator('.benchmark-builder').getByText('Review conflict. Refresh to check for changes before retrying.').waitFor()
    assert.equal(await button('Retry benchmark with same key').count(), 0)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let runArrived!: () => void
    const runStarted = new Promise<void>(resolve => { runArrived = resolve })
    let releaseRun!: () => void
    const runGate = new Promise<void>(resolve => { releaseRun = resolve })
    holdMatrixRun = { arrived: runArrived, release: runGate }
    await button('Check recordings').press('Enter')
    await runStarted

    stopMode = 'budget'
    await button('Stop benchmark').press('Enter')
    await page.locator('.benchmark-builder').getByText('Stop timed out or exceeded the response limit. Refresh review to check whether the benchmark stopped before retrying.').waitFor()
    assert.equal(await page.locator('.benchmark-builder').getByText(/same request key/u).count(), 0)

    await button('Stop benchmark').press('Enter')
    await page.locator('.benchmark-builder').getByText('Stop timed out or exceeded the response limit. Refresh review to check whether the benchmark stopped before retrying.').waitFor({ state: 'hidden' })
    assert.equal(stopKeys.length, 2)
    assert.equal(stopKeys[1], stopKeys[0])
    releaseRun()
    await button('Stop benchmark').waitFor({ state: 'detached' })
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    assert(await button('Preview benchmark').isEnabled())
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await page.getByText('0 of 2 trials completed').waitFor()
    await page.getByText('No trial results to compare. Pass rates are unknown.').waitFor()
    assert.equal(await page.locator('.benchmark-builder').getByText(/Review conflict|Execution unconfirmed/u).count(), 0)
    assert.equal(await button('Retry benchmark with same key').count(), 0)
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let parentStopArrived!: () => void
    const parentStopStarted = new Promise<void>(resolve => { parentStopArrived = resolve })
    let releaseParentStop!: () => void
    const parentStopGate = new Promise<void>(resolve => { releaseParentStop = resolve })
    holdMatrixRun = { arrived: parentStopArrived, release: parentStopGate }
    await button('Check recordings').press('Enter')
    await parentStopStarted

    await button('Refresh review').press('Enter')
    await page.getByRole('button', { name: /Stop comparison/u }).waitFor()
    await page.getByRole('button', { name: /Stop comparison/u }).press('Enter')
    await page.getByRole('button', { name: /Stop comparison/u }).waitFor({ state: 'detached' })
    releaseParentStop()
    await button('Stop benchmark').waitFor({ state: 'detached' })
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    assert(await button('Preview benchmark').isEnabled())
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.locator('.benchmark-builder').getByText(/Review conflict|Execution unconfirmed/u).count(), 0)
    assert.equal(await button('Retry benchmark with same key').count(), 0)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let revRunArrived!: () => void
    const revRunStarted = new Promise<void>(resolve => { revRunArrived = resolve })
    let releaseRevRun!: () => void
    const revRunGate = new Promise<void>(resolve => { releaseRevRun = resolve })
    holdMatrixRun = { arrived: revRunArrived, release: revRunGate }
    await button('Check recordings').press('Enter')
    await revRunStarted

    await button('Refresh review').press('Enter')
    await page.getByRole('button', { name: /Stop comparison/u }).waitFor()
    let stopArrived!: () => void
    const stopStarted = new Promise<void>(resolve => { stopArrived = resolve })
    let releaseStop!: () => void
    const stopGate = new Promise<void>(resolve => { releaseStop = resolve })
    holdStopPost = { arrived: stopArrived, release: stopGate }
    await page.getByRole('button', { name: /Stop comparison/u }).press('Enter')
    await stopStarted

    releaseRevRun()
    await button('Stop benchmark').waitFor({ state: 'detached' })
    await page.locator('.benchmark-builder').getByText('Review conflict. Refresh to check for changes before retrying.').waitFor()
    releaseStop()
    await page.getByRole('button', { name: /Stop comparison/u }).waitFor({ state: 'detached' })
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.locator('.benchmark-builder').getByText(/Review conflict|Execution unconfirmed/u).count(), 0)
    assert.equal(await button('Retry benchmark with same key').count(), 0)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    matrixRunMode = 'conflict'
    await button('Check recordings').press('Enter')
    await page.locator('.benchmark-builder').getByText('Review conflict. Refresh to check for changes before retrying.').waitFor()

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let stop503RunArrived!: () => void
    const stop503RunStarted = new Promise<void>(resolve => { stop503RunArrived = resolve })
    let releaseStop503Run!: () => void
    const stop503RunGate = new Promise<void>(resolve => { releaseStop503Run = resolve })
    holdMatrixRun = { arrived: stop503RunArrived, release: stop503RunGate }
    await button('Check recordings').press('Enter')
    await stop503RunStarted

    await button('Refresh review').press('Enter')
    await page.getByRole('button', { name: /Stop comparison/u }).waitFor()
    failGetSequence = ['503']
    await page.getByRole('button', { name: /Stop comparison/u }).press('Enter')
    await page.getByText('Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.').waitFor()
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
    assert.equal(await button('Stop benchmark').count(), 0)
    releaseStop503Run()
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    assert(await button('Preview benchmark').isEnabled())
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let runAArrived!: () => void
    const runAStarted = new Promise<void>(resolve => { runAArrived = resolve })
    let releaseRunA!: () => void
    const runAGate = new Promise<void>(resolve => { releaseRunA = resolve })
    holdMatrixRun = { arrived: runAArrived, release: runAGate }
    await button('Check recordings').press('Enter')
    await runAStarted

    let staleStopArrived!: () => void
    const staleStopStarted = new Promise<void>(resolve => { staleStopArrived = resolve })
    let releaseStaleStop!: () => void
    const staleStopGate = new Promise<void>(resolve => { releaseStaleStop = resolve })
    stopMode = 'conflict'
    holdStopPost = { arrived: staleStopArrived, release: staleStopGate }
    await button('Stop benchmark').press('Enter')
    await staleStopStarted

    releaseRunA()
    await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let runBArrived!: () => void
    const runBStarted = new Promise<void>(resolve => { runBArrived = resolve })
    let releaseRunB!: () => void
    const runBGate = new Promise<void>(resolve => { releaseRunB = resolve })
    holdMatrixRun = { arrived: runBArrived, release: runBGate }
    await button('Check recordings').press('Enter')
    await runBStarted

    const staleConflict = page.waitForResponse(
      response => response.request().method() === 'POST' && response.status() === 409,
    )
    releaseStaleStop()
    await staleConflict
    assert(await page.locator('.benchmark-builder').getByText('Checking trials…').isVisible())
    assert.equal(await page.locator('.benchmark-builder').getByText(/Review conflict/u).count(), 0)
    releaseRunB()
    await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    await page.evaluate(target => {
      const original = window.fetch.bind(window)
      let intercept = true
      window.fetch = (input, init) => {
        if (intercept && typeof input === 'string' && input.endsWith(target) && init?.method === 'POST') {
          intercept = false
          return Promise.resolve(new Response(new ReadableStream({
            pull(controller) { controller.error(new TypeError('truncated')) },
          }), { status: 422, headers: { 'Content-Type': 'application/json' } }))
        }
        return original(input, init)
      }
    }, '/runs/' + run + '/review')
    await button('Check recordings').press('Enter')
    await page.locator('.benchmark-builder').getByText('Invalid review request. Check the case pins, rule, inputs and limits.').waitFor()
    assert.equal(await page.locator('.benchmark-builder').getByText(/Execution unconfirmed/u).count(), 0)
    assert.equal(await button('Retry benchmark with same key').count(), 0)

    await page.getByText('Evaluate this run or prepare a case').press('Enter')
    await page.locator('.process-review input[name="task"]').first().fill('ci-1')
    assessMode = 'invalid'
    await button('Evaluate').press('Enter')
    await page.locator('.process-review > p[role="status"]').filter({
      hasText: 'Invalid review request. Check the case pins, rule, inputs and limits.',
    }).waitFor()
    assessMode = 'lost'
    await button('Evaluate').press('Enter')
    await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
    assert.equal(assessKeys.length, 2)
    assert.notEqual(assessKeys[1], assessKeys[0])

    failGetSequence = ['500']
    await button('Refresh review').press('Enter')
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    failGetSequence = ['503']
    await button('Evaluate').press('Enter')
    await page.getByText('Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.').waitFor()
    assert.equal(assessKeys.length, 3)
    assert.equal(assessKeys[2], assessKeys[1])
    assert.equal(await page.locator('.process-review input[name="task"]').first().inputValue(), 'ci-1')
    assert(await page.locator('.process-review input[name="task"]').first().getAttribute('readonly') !== null)

    await page.evaluate(target => {
      const original = window.fetch.bind(window)
      let intercept = true
      window.fetch = (input, init) => {
        if (intercept && typeof input === 'string' && input.endsWith(target) && init?.method === 'POST') {
          intercept = false
          const payload = JSON.parse(typeof init.body === 'string' ? init.body : '{}') as { key: string }
          ;(window as Window & { __malformedKey?: string }).__malformedKey = payload.key
          return Promise.resolve(new Response('{"run_id":', {
            status: 200, headers: { 'Content-Type': 'application/json' },
          }))
        }
        return original(input, init)
      }
    }, '/runs/' + run + '/review')
    await button('Evaluate').press('Enter')
    await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
    const malformedKey = await page.evaluate(() => (window as Window & { __malformedKey?: string }).__malformedKey)
    assert.ok(malformedKey)
    await button('Evaluate').press('Enter')
    await page.getByText('Review saved. Release remains manual.').waitFor()
    assert.equal(assessKeys[3], malformedKey)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let bgRunArrived!: () => void
    const bgRunStarted = new Promise<void>(resolve => { bgRunArrived = resolve })
    let releaseBgRun!: () => void
    const bgRunGate = new Promise<void>(resolve => { releaseBgRun = resolve })
    holdMatrixRun = { arrived: bgRunArrived, release: bgRunGate }
    await button('Check recordings').press('Enter')
    await bgRunStarted

    const consent = page.getByLabel('Send sanitized evidence to the configured judge')
    await consent.check()
    assessMode = 'lost_saved'
    await button('Evaluate').press('Enter')
    await page.getByText(/Action outcome unknown.*Refresh review before retrying/u).waitFor()
    assert(await consent.isChecked())

    releaseBgRun()
    await page.getByText('Saved review entry confirmed. Release remains manual.').waitFor()
    assert.equal(await page.getByText(/Action outcome unknown/u).count(), 0)
    assert(!(await consent.isChecked()))

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let run2Arrived!: () => void
    const run2Started = new Promise<void>(resolve => { run2Arrived = resolve })
    let releaseRun2!: () => void
    const run2Gate = new Promise<void>(resolve => { releaseRun2 = resolve })
    holdMatrixRun = { arrived: run2Arrived, release: run2Gate }
    await button('Check recordings').press('Enter')
    await run2Started

    let draftArrived!: () => void
    const draftStarted = new Promise<void>(resolve => { draftArrived = resolve })
    let releaseDraft!: () => void
    const draftGate = new Promise<void>(resolve => { releaseDraft = resolve })
    holdDraftPost = { arrived: draftArrived, release: draftGate }
    await page.locator('.process-review input[name="task"]').nth(1).fill('ci-1')
    await page.locator('.process-review input[name="case"]').fill('case-draft')
    await page.locator('.process-review input[name="revision"]').fill('a'.repeat(40))
    await button('Prepare case draft').press('Enter')
    await draftStarted

    failGetSequence = ['ok', '503']
    releaseRun2()
    await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
    releaseDraft()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    await page.getByLabel('Review and sanitize before saving to Git').waitFor()
    assert.match(await page.getByLabel('Review and sanitize before saving to Git').inputValue(), /"case_id": "case-draft"/u)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let run3Arrived!: () => void
    const run3Started = new Promise<void>(resolve => { run3Arrived = resolve })
    let releaseRun3!: () => void
    const run3Gate = new Promise<void>(resolve => { releaseRun3 = resolve })
    holdMatrixRun = { arrived: run3Arrived, release: run3Gate }
    await button('Check recordings').press('Enter')
    await run3Started

    let previewArrived!: () => void
    const previewStarted = new Promise<void>(resolve => { previewArrived = resolve })
    let releasePreview!: () => void
    const previewGate = new Promise<void>(resolve => { releasePreview = resolve })
    holdPreviewPost = { arrived: previewArrived, release: previewGate }
    await page.getByText('Compare recorded variants').press('Enter')
    await page.locator('.process-review textarea[name="cases"]').fill('[{"example":"ex-1","candidate_run_id":"' + run + '"}]')
    await button('Preview comparison').press('Enter')
    await previewStarted

    failGetSequence = ['ok', '503']
    releaseRun3()
    await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
    releasePreview()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    await button('Compare recordings').waitFor()

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let run4Arrived!: () => void
    const run4Started = new Promise<void>(resolve => { run4Arrived = resolve })
    let releaseRun4!: () => void
    const run4Gate = new Promise<void>(resolve => { releaseRun4 = resolve })
    holdMatrixRun = { arrived: run4Arrived, release: run4Gate }
    await button('Check recordings').press('Enter')
    await run4Started

    let draft2Arrived!: () => void
    const draft2Started = new Promise<void>(resolve => { draft2Arrived = resolve })
    let releaseDraft2!: () => void
    const draft2Gate = new Promise<void>(resolve => { releaseDraft2 = resolve })
    holdDraftPost = { arrived: draft2Arrived, release: draft2Gate }
    await button('Prepare case draft').press('Enter')
    await draft2Started

    failGetSequence = ['ok', '403']
    releaseRun4()
    await page.getByText('Checking trials…').waitFor({ state: 'hidden' })
    releaseDraft2()
    await page.getByText('Check Operator and transcript access.').waitFor()
    assert.equal(await page.getByLabel('Review and sanitize before saving to Git').count(), 0)
    assert.equal(await page.locator('.process-review input[name="task"]').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route => route.fulfill({ json: {
      run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
      elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
      known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: [], causes: [],
      can_review: true, judge_enabled: true,
    } }))
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Evaluate this run or prepare a case').waitFor()

    await page.evaluate(target => {
      const original = window.fetch.bind(window)
      window.fetch = (input, init) => {
        if (typeof input === 'string' && input.endsWith(target)) {
          return new Promise<Response>(resolve => {
            const state = window as Window & { __releaseStalled403?: () => void }
            state.__releaseStalled403 = () => {
              resolve(new Response(new ReadableStream({ start() { return undefined } }), {
                status: 403, headers: { 'Content-Type': 'application/json' },
              }))
            }
          })
        }
        return original(input, init)
      }
    }, '/runs/' + run + '/review')

    await button('Refresh review').press('Enter')
    await page.waitForFunction(() => '__releaseStalled403' in window)
    await page.context().addCookies([{ url: origin, name: '__Host-kora_csrf', value: '9'.repeat(64), secure: true, sameSite: 'Strict' }])
    await page.evaluate(() => {
      const state = window as Window & { __releaseStalled403?: () => void }
      state.__releaseStalled403?.()
    })

    await page.getByText('Evaluate this run or prepare a case').waitFor({ state: 'detached' })
    assert.equal(await page.getByText('Check Operator and transcript access.').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const recorded = '2026-12-29T10:00:00.000000Z'
    const scores = ['code', 'baseline'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
      pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
      defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
      human_minutes: null, tokens: index ? 10 : 0, latency_ms: 10,
    }))
    const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
      state: 'running', completed: 0, trials: 2, scores, rows: [] }
    const progressedCancel = { ...runningMatrix, state: 'cancelled', completed: 1 }
    const causeId = 'a'.repeat(64)
    let causeStatus: 'hypothesis' | 'confirmed' | 'rejected' = 'hypothesis'
    let entries: { key: string; [name: string]: unknown }[] = []
    let holdGet: { arrived: () => void; release: Promise<void>; snapshot: { key: string; [name: string]: unknown }[] } | null = null
    let failGetSequence: ('ok' | '503')[] = []
    let holdRun: { arrived: () => void; release: Promise<void> } | null = null
    let failNextConfirm = false
    const decisionKeys: string[] = []
    const decisionActions: string[] = []
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (holdGet) {
          const gate = holdGet
          holdGet = null
          gate.arrived()
          await gate.release
          await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
            elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
            known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: gate.snapshot,
            causes: [{ cause_id: causeId, runs: [run], attempts: 1, tasks: 1, step: 'triage',
              status: causeStatus, reason: 'wrong_action', proposed_change: null, allowed_changes: [], follow_up: null }],
            can_review: true, judge_enabled: false } })
          return
        }
        const next = failGetSequence.shift() ?? 'ok'
        if (next === '503') {
          await route.fulfill({ status: 503, json: { error: { code: 'API011', message: 'busy', retryable: true } } })
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries,
          causes: [{ cause_id: causeId, runs: [run], attempts: 1, tasks: 1, step: 'triage',
            status: causeStatus, reason: 'wrong_action', proposed_change: null, allowed_changes: [], follow_up: null }],
          can_review: true, judge_enabled: false } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'matrix_preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_preview', key, matrix: {
            mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
            checker: 'ci_decision.v1', state: 'preview', plan_digest: 'b'.repeat(64),
            publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
            trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
            limits: operation.limits, variants: [{ variant_id: 'baseline' }],
            preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
              { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
          } } } })
        return
      }
      if (operation.action === 'matrix_run') {
        entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key, matrix: runningMatrix }]
        if (holdRun) {
          const gate = holdRun
          holdRun = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'cancelled', retryable: false } } })
        return
      }
      if (operation.action === 'stop') {
        const targetKey = String(operation.benchmark_key)
        entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key: targetKey, matrix: progressedCancel }]
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: '2026-12-29T10:01:00.000000Z', action: 'stop', key, benchmark_key: targetKey, matrix: progressedCancel } } })
        return
      }
      decisionKeys.push(key)
      decisionActions.push(String(operation.action))
      if (operation.action === 'confirm' && failNextConfirm) {
        failNextConfirm = false
        causeStatus = 'confirmed'
        await route.abort('failed')
        return
      }
      causeStatus = operation.action === 'confirm' ? 'confirmed' : 'rejected'
      const minute = String(2 + decisionKeys.length).padStart(2, '0')
      await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
        at: '2026-12-29T10:' + minute + ':00.000000Z', action: operation.action, key, cause_id: causeId } } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let runArrived!: () => void
    const runStarted = new Promise<void>(resolve => { runArrived = resolve })
    let releaseRun!: () => void
    const runGate = new Promise<void>(resolve => { releaseRun = resolve })
    holdRun = { arrived: runArrived, release: runGate }
    await button('Check recordings').press('Enter')
    await runStarted

    let oldGetArrived!: () => void
    const oldGetStarted = new Promise<void>(resolve => { oldGetArrived = resolve })
    let releaseOldGet!: () => void
    const oldGetGate = new Promise<void>(resolve => { releaseOldGet = resolve })
    holdGet = { arrived: oldGetArrived, release: oldGetGate, snapshot: [...entries] }
    await button('Refresh review').press('Enter')
    await oldGetStarted

    failGetSequence = ['503']
    await button('Stop benchmark').press('Enter')
    await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()
    assert.equal(await button('Stop benchmark').count(), 0)
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

    releaseOldGet()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
    assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())

    releaseRun()
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()

    const decisionSelect = page.locator('.process-review select[name="action"]')
    const decisionReason = page.locator('.process-review input[name="reason"]')
    await decisionSelect.selectOption('confirm')
    await decisionReason.fill('r1')
    failNextConfirm = true
    await button('Record decision').press('Enter')
    await page.getByText(/Action outcome unknown/u).waitFor()

    await decisionSelect.selectOption('reject')
    await decisionReason.fill('r2')
    failGetSequence = ['503']
    await button('Record decision').press('Enter')
    await page.getByText('Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.').waitFor()
    await page.locator('.process-review').getByText('Rejected hypothesis', { exact: true }).waitFor()

    await decisionSelect.selectOption('confirm')
    await decisionReason.fill('r1')
    failGetSequence = ['503']
    await button('Record decision').press('Enter')
    await page.getByText('Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.').waitFor()
    await page.locator('.process-review').getByText('Confirmed cause', { exact: true }).waitFor()
    assert.deepEqual(decisionActions, ['confirm', 'reject', 'confirm'])
    assert.notEqual(decisionKeys[2], decisionKeys[0])
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const recorded = '2026-12-29T10:00:00.000000Z'
    const scores = ['code', 'baseline'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
      pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
      defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
      human_minutes: null, tokens: index ? 10 : 0, latency_ms: 10,
    }))
    const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
      state: 'running', completed: 0, trials: 2, scores, rows: [] }
    const progressedCancel = { ...runningMatrix, state: 'cancelled', completed: 1 }
    const causeId = 'b'.repeat(64)
    let causeStatus: 'confirmed' | 'rejected' = 'confirmed'
    let entries: { key: string; [name: string]: unknown }[] = [
      { run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'confirm', key: 'init-confirm', cause_id: causeId },
    ]
    let holdGet: { arrived: () => void; release: Promise<void>; snapshot: { key: string; [name: string]: unknown }[] } | null = null
    let failGetSequence: ('ok' | '503')[] = []
    let onGetSettled: (() => void) | null = null
    let holdRun: { arrived: () => void; release: Promise<void> } | null = null
    let stopTimestamp = '2026-12-29T10:01:00.000000Z'
    let failNextReject = false
    let savedRejectKey: string | null = null
    const rejectKeys: string[] = []
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (holdGet) {
          const gate = holdGet
          holdGet = null
          gate.arrived()
          await gate.release
          await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
            elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
            known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: gate.snapshot,
            causes: [{ cause_id: causeId, runs: [run], attempts: 1, tasks: 1, step: 'triage',
              status: causeStatus, reason: 'wrong_action', proposed_change: null, allowed_changes: [], follow_up: null }],
            can_review: true, judge_enabled: false } })
          onGetSettled?.()
          return
        }
        const next = failGetSequence.shift() ?? 'ok'
        if (next === '503') {
          await route.fulfill({ status: 503, json: { error: { code: 'API011', message: 'busy', retryable: true } } })
          onGetSettled?.()
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries,
          causes: [{ cause_id: causeId, runs: [run], attempts: 1, tasks: 1, step: 'triage',
            status: causeStatus, reason: 'wrong_action', proposed_change: null, allowed_changes: [], follow_up: null }],
          can_review: true, judge_enabled: false } })
        onGetSettled?.()
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'matrix_preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_preview', key, matrix: {
            mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
            checker: 'ci_decision.v1', state: 'preview', plan_digest: 'c'.repeat(64),
            publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
            trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
            limits: operation.limits, variants: [{ variant_id: 'baseline' }],
            preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
              { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
          } } } })
        return
      }
      if (operation.action === 'matrix_run') {
        entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key, matrix: runningMatrix }, ...entries]
        if (holdRun) {
          const gate = holdRun
          holdRun = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'cancelled', retryable: false } } })
        return
      }
      if (operation.action === 'stop') {
        const targetKey = String(operation.benchmark_key)
        entries = entries.map(item => item.key === targetKey ? { ...item, matrix: progressedCancel } : item)
        const payload: Record<string, unknown> = { run_id: run, version_id: pin.graph_version_id,
          at: stopTimestamp, action: 'stop', key, benchmark_key: targetKey, matrix: progressedCancel }
        await route.fulfill({ json: { run_id: run, key, entry: payload } })
        return
      }
      rejectKeys.push(key)
      if (operation.action === 'reject' && failNextReject) {
        failNextReject = false
        savedRejectKey = key
        causeStatus = 'rejected'
        await route.abort('failed')
        return
      }
      const replayAt = savedRejectKey === key ? '2026-12-29T10:02:00.000000Z' : '2026-12-29T10:06:00.000000Z'
      await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
        at: replayAt, action: operation.action, key, cause_id: causeId } } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')
    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()

    let emptyGetArrived!: () => void
    const emptyGetStarted = new Promise<void>(resolve => { emptyGetArrived = resolve })
    let releaseEmptyGet!: () => void
    const emptyGetGate = new Promise<void>(resolve => { releaseEmptyGet = resolve })
    holdGet = { arrived: emptyGetArrived, release: emptyGetGate, snapshot: [...entries] }
    await button('Refresh review').press('Enter')
    await emptyGetStarted

    let runArrived!: () => void
    const runStarted = new Promise<void>(resolve => { runArrived = resolve })
    let releaseRun!: () => void
    const runGate = new Promise<void>(resolve => { releaseRun = resolve })
    holdRun = { arrived: runArrived, release: runGate }
    await button('Check recordings').press('Enter')
    await runStarted

    failGetSequence = ['503']
    await button('Stop benchmark').press('Enter')
    await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()

    releaseEmptyGet()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())
    assert.equal(await button('Stop benchmark').count(), 0)
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

    releaseRun()
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    assert(await button('Preview benchmark').isEnabled())
    assert.equal(await page.locator('.benchmark-builder').getByText(/Review conflict|Execution unconfirmed/u).count(), 0)
    assert.equal(await button('Retry benchmark with same key').count(), 0)

    const decisionSelect = page.locator('.process-review select[name="action"]')
    const decisionReason = page.locator('.process-review input[name="reason"]')
    await decisionSelect.selectOption('reject')
    await decisionReason.fill('r-recovered')
    failNextReject = true
    await button('Record decision').press('Enter')
    await page.getByText(/Action outcome unknown/u).waitFor()

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let run2Arrived!: () => void
    const run2Started = new Promise<void>(resolve => { run2Arrived = resolve })
    let releaseRun2!: () => void
    const run2Gate = new Promise<void>(resolve => { releaseRun2 = resolve })
    holdRun = { arrived: run2Arrived, release: run2Gate }
    await button('Check recordings').press('Enter')
    await run2Started
    stopTimestamp = '2026-12-29T10:05:00.000000Z'
    let settledGets = 0
    let firstBgDone!: () => void
    const firstBg = new Promise<void>(resolve => { firstBgDone = resolve })
    let secondBgDone!: () => void
    const secondBg = new Promise<void>(resolve => { secondBgDone = resolve })
    onGetSettled = () => {
      settledGets += 1
      if (settledGets === 1) firstBgDone()
      if (settledGets === 2) secondBgDone()
    }
    failGetSequence = ['503', '503']
    await button('Stop benchmark').press('Enter')
    await firstBg
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(await button('Refresh review').isEnabled())

    releaseRun2()
    await secondBg
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    assert(await button('Preview benchmark').isEnabled())
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(await button('Refresh review').isEnabled())
    onGetSettled = null
    assert.equal(failGetSequence.length, 0)
    assert(await page.locator('.process-review').getByText('Confirmed cause', { exact: true }).isVisible())

    failGetSequence = ['503']
    await button('Record decision').press('Enter')
    await page.getByText('Action saved, but refreshing the review failed. Choose Refresh review to inspect the saved entry.').waitFor()
    await page.locator('.process-review').getByText('Rejected hypothesis', { exact: true }).waitFor()
    assert.equal(rejectKeys.length, 2)
    assert.equal(rejectKeys[1], rejectKeys[0])
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const recorded = '2026-12-29T10:00:00.000000Z'
    const scores = ['code', 'baseline'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
      pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
      defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
      human_minutes: null, tokens: index ? 10 : 0, latency_ms: 10,
    }))
    const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
      state: 'running', completed: 0, trials: 2, scores, rows: [] }
    const progressedCancel = { ...runningMatrix, state: 'cancelled', completed: 1 }
    let previewExpiresAt = '2026-12-29T10:11:00.000000Z'
    let previewDigest = '1'.repeat(64)
    let failGetSequence: ('ok' | '503')[] = []
    let onGetSettled: (() => void) | null = null
    let holdRun: { arrived: () => void; release: Promise<void> } | null = null
    await page.clock.install({ time: new Date('2026-12-29T10:10:00.000Z') })
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        const next = failGetSequence.shift() ?? 'ok'
        if (next === '503') {
          await route.fulfill({ status: 503, json: { error: { code: 'API011', message: 'busy', retryable: true } } })
          onGetSettled?.()
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: [], causes: [],
          can_review: true, judge_enabled: false } })
        onGetSettled?.()
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'preview', key, expires_at: previewExpiresAt, comparison: {
            checker: 'ci_decision.v1', plan_digest: previewDigest, trials: 1, without_model: 1, live_calls: 0,
            mode: 'recorded', usd_estimate: '0', budget: 'within', state: 'preview', scores: [], cases: [],
          } } } })
        return
      }
      if (operation.action === 'matrix_preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_preview', key, matrix: {
            mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
            checker: 'ci_decision.v1', state: 'preview', plan_digest: 'c'.repeat(64),
            publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
            trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
            limits: operation.limits, variants: [{ variant_id: 'baseline' }],
            preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
              { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
          } } } })
        return
      }
      if (operation.action === 'matrix_run') {
        if (holdRun) {
          const gate = holdRun
          holdRun = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'cancelled', retryable: false } } })
        return
      }
      if (operation.action === 'stop') {
        const targetKey = String(operation.benchmark_key)
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: '2026-12-29T10:11:45.000000Z', action: 'stop', key, benchmark_key: targetKey,
          expires_at: '2026-12-29T10:13:00.000000Z', matrix: progressedCancel } } })
        return
      }
      await route.fulfill({ status: 400, json: { error: { code: 'API003', message: 'unexpected', retryable: false } } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Compare recorded variants').press('Enter')
    await page.locator('.process-review textarea[name="cases"]').fill('[{"example":"ex-1","candidate_run_id":"' + run + '"}]')

    await button('Preview comparison').press('Enter')
    await button('Compare recordings').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(await button('Refresh review').isEnabled())
    assert(await button('Compare recordings').isVisible())

    await page.clock.runFor(60_000)
    await button('Compare recordings').waitFor({ state: 'detached' })
    await page.getByText('Comparison preview expired. Refresh review and preview again.').waitFor()

    previewExpiresAt = '2026-12-29T10:11:30.000000Z'
    previewDigest = '2'.repeat(64)
    await button('Preview comparison').press('Enter')
    await button('Compare recordings').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    previewExpiresAt = '2026-12-29T10:15:00.000000Z'
    previewDigest = '3'.repeat(64)
    await button('Preview comparison').press('Enter')
    await button('Compare recordings').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await page.clock.runFor(45_000)
    assert(await button('Compare recordings').isVisible())

    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')
    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let runArrived!: () => void
    const runStarted = new Promise<void>(resolve => { runArrived = resolve })
    let releaseRun!: () => void
    const runGate = new Promise<void>(resolve => { releaseRun = resolve })
    holdRun = { arrived: runArrived, release: runGate }
    await button('Check recordings').press('Enter')
    await runStarted

    let settledGets = 0
    let firstBgDone!: () => void
    const firstBg = new Promise<void>(resolve => { firstBgDone = resolve })
    let secondBgDone!: () => void
    const secondBg = new Promise<void>(resolve => { secondBgDone = resolve })
    onGetSettled = () => {
      settledGets += 1
      if (settledGets === 1) firstBgDone()
      if (settledGets === 2) secondBgDone()
    }
    failGetSequence = ['503', '503']
    await button('Stop benchmark').press('Enter')
    await firstBg
    await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(await button('Refresh review').isEnabled())

    releaseRun()
    await secondBg
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    assert(await button('Preview benchmark').isEnabled())
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(await button('Refresh review').isEnabled())
    onGetSettled = null
    assert.equal(failGetSequence.length, 0)
    assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())

    await page.clock.runFor(75_000)
    await page.getByText('Evidence expired. Refresh to check what remains available.').waitFor()
    assert.equal(await page.getByText(/cancelled · 1 of 2 trials/u).count(), 0)
    assert.equal(await button('Compare recordings').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const recorded = '2026-12-29T10:00:00.000000Z'
    const scores = ['code', 'baseline'].map((variant_id, index) => ({
      variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
      pass_rate: 1, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
      defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
      human_minutes: null, tokens: index ? 10 : 0, latency_ms: 10,
    }))
    const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
      state: 'running', completed: 0, trials: 2, scores, rows: [] }
    const finishedMatrix = { ...runningMatrix, state: 'finished', completed: 2 }
    const cancelledMatrix = { ...runningMatrix, state: 'cancelled', completed: 1 }
    let entries: { key: string; [name: string]: unknown }[] = []
    let getMode: 'ok' | '503' | '403' = 'ok'
    let holdGet: { arrived: () => void; release: Promise<void>; snapshot: { key: string; [name: string]: unknown }[] } | null = null
    let holdRun: { arrived: () => void; release: Promise<void> } | null = null
    let holdStop: { arrived: () => void; release: Promise<void> } | null = null
    let holdPreview: { arrived: () => void; release: Promise<void> } | null = null
    let stopFault: 'none' | 'wrong_target' | 'wrong_key' | 'missing_report' = 'none'
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (holdGet) {
          const gate = holdGet
          holdGet = null
          gate.arrived()
          await gate.release
          await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
            elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
            known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: gate.snapshot, causes: [],
            can_review: true, judge_enabled: false } })
          return
        }
        const mode = getMode
        if (mode === '503') {
          getMode = 'ok'
          await route.fulfill({ status: 503, json: { error: { code: 'API011', message: 'busy', retryable: true } } })
          return
        }
        if (mode === '403') {
          await route.fulfill({ status: 403, json: { error: { code: 'API001', message: 'revoked', retryable: false } } })
          return
        }
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries, causes: [],
          can_review: true, judge_enabled: false } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'preview') {
        if (holdPreview) {
          const gate = holdPreview
          holdPreview = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'preview', key, comparison: {
            checker: 'ci_decision.v1', plan_digest: '4'.repeat(64), trials: 1, without_model: 1, live_calls: 0,
            mode: 'recorded', usd_estimate: '0', budget: 'within', state: 'preview', scores: [], cases: [],
          } } } })
        return
      }
      if (operation.action === 'matrix_preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_preview', key, matrix: {
            mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
            checker: 'ci_decision.v1', state: 'preview', plan_digest: 'c'.repeat(64),
            publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
            trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
            limits: operation.limits, variants: [{ variant_id: 'baseline' }],
            preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
              { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
          } } } })
        return
      }
      if (operation.action === 'matrix_run') {
        entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key, matrix: runningMatrix }]
        if (holdRun) {
          const gate = holdRun
          holdRun = null
          gate.arrived()
          await gate.release
        }
        entries = [{ run_id: run, version_id: pin.graph_version_id, at: recorded, action: 'matrix_run', key, matrix: finishedMatrix }]
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: recorded, action: 'matrix_run', key, matrix: finishedMatrix } } })
        return
      }
      if (operation.action === 'stop') {
        const fault = stopFault
        stopFault = 'none'
        const targetKey = fault === 'wrong_target' ? 'other-benchmark' : String(operation.benchmark_key)
        const entryKey = fault === 'wrong_key' ? 'other-request-key' : key
        if (holdStop) {
          const gate = holdStop
          holdStop = null
          gate.arrived()
          await gate.release
        }
        const entryBody: Record<string, unknown> = { run_id: run, version_id: pin.graph_version_id,
          at: '2026-12-29T10:01:00.000000Z', action: 'stop', key: entryKey, benchmark_key: targetKey }
        if (fault !== 'missing_report') entryBody.matrix = cancelledMatrix
        await route.fulfill({ json: { run_id: run, key, entry: entryBody } })
        return
      }
      await route.fulfill({ status: 400, json: { error: { code: 'API003', message: 'unexpected', retryable: false } } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')

    await page.getByText('Compare recorded variants').press('Enter')
    await page.locator('.process-review textarea[name="cases"]').fill('[{"example":"ex-1","candidate_run_id":"' + run + '"}]')
    const usdInput = page.locator('.process-review input[name="soft_usd"]')
    await usdInput.fill('2.50')
    let previewArrived!: () => void
    const previewStarted = new Promise<void>(resolve => { previewArrived = resolve })
    let releasePreview!: () => void
    const previewGate = new Promise<void>(resolve => { releasePreview = resolve })
    holdPreview = { arrived: previewArrived, release: previewGate }
    await button('Preview comparison').press('Enter')
    await previewStarted
    assert(await usdInput.isDisabled())
    releasePreview()
    await button('Compare recordings').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert(await usdInput.isEnabled())

    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')
    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let run1Arrived!: () => void
    const run1Started = new Promise<void>(resolve => { run1Arrived = resolve })
    let releaseRun1!: () => void
    const run1Gate = new Promise<void>(resolve => { releaseRun1 = resolve })
    holdRun = { arrived: run1Arrived, release: run1Gate }
    await button('Check recordings').press('Enter')
    await run1Started

    await button('Refresh review').press('Enter')
    await page.getByRole('button', { name: /Stop comparison/u }).waitFor()

    for (const fault of ['wrong_target', 'wrong_key', 'missing_report'] as const) {
      stopFault = fault
      await button('Stop benchmark').press('Enter')
      await page.locator('.benchmark-builder').getByText('Stop unconfirmed. Refresh review to check progress.').waitFor()
      assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 1)
    }

    let staleRunGetArrived!: () => void
    const staleRunGetStarted = new Promise<void>(resolve => { staleRunGetArrived = resolve })
    let releaseStaleRunGet!: () => void
    const staleRunGetGate = new Promise<void>(resolve => { releaseStaleRunGet = resolve })
    holdGet = { arrived: staleRunGetArrived, release: staleRunGetGate, snapshot: [...entries] }
    await button('Refresh review').press('Enter')
    await staleRunGetStarted

    getMode = '503'
    releaseRun1()
    await page.getByText(/finished · 2 of 2 trials/u).waitFor()
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    releaseStaleRunGet()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    assert(await page.getByText(/finished · 2 of 2 trials/u).isVisible())
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let emptyGetArrived!: () => void
    const emptyGetStarted = new Promise<void>(resolve => { emptyGetArrived = resolve })
    let releaseEmptyGet!: () => void
    const emptyGetGate = new Promise<void>(resolve => { releaseEmptyGet = resolve })
    holdGet = { arrived: emptyGetArrived, release: emptyGetGate, snapshot: [] }
    await button('Refresh review').press('Enter')
    await emptyGetStarted

    getMode = '503'
    await button('Check recordings').press('Enter')
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    releaseEmptyGet()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    assert(await page.getByText(/finished · 2 of 2 trials/u).isVisible())
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let run2Arrived!: () => void
    const run2Started = new Promise<void>(resolve => { run2Arrived = resolve })
    let releaseRun2!: () => void
    const run2Gate = new Promise<void>(resolve => { releaseRun2 = resolve })
    holdRun = { arrived: run2Arrived, release: run2Gate }
    await button('Check recordings').press('Enter')
    await run2Started

    let stopArrived!: () => void
    const stopStarted = new Promise<void>(resolve => { stopArrived = resolve })
    let releaseStop!: () => void
    const stopGate = new Promise<void>(resolve => { releaseStop = resolve })
    holdStop = { arrived: stopArrived, release: stopGate }
    const stopSettled = new Promise<string>(resolve => {
      const done = (req: { method: () => string; postDataJSON: () => unknown }, kind: string) => {
        if (req.method() !== 'POST') return
        const body = req.postDataJSON() as { operation?: { action?: string } } | null
        if (body?.operation?.action !== 'stop') return
        page.off('requestfailed', onFailed)
        page.off('requestfinished', onFinished)
        resolve(kind)
      }
      const onFailed = (req: { method: () => string; postDataJSON: () => unknown }) => { done(req, 'aborted') }
      const onFinished = (req: { method: () => string; postDataJSON: () => unknown }) => { done(req, 'finished') }
      page.on('requestfailed', onFailed)
      page.on('requestfinished', onFinished)
    })
    await button('Stop benchmark').press('Enter')
    await stopStarted

    releaseRun2()
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()

    getMode = '403'
    await button('Refresh review').press('Enter')
    await page.getByText('Check Operator and transcript access.').waitFor()
    assert.equal(await page.locator('section.benchmark').count(), 0)

    releaseStop()
    assert.equal(await stopSettled, 'aborted')
    assert.equal(await page.locator('section.benchmark').count(), 0)
    assert(await page.getByText('Check Operator and transcript access.').isVisible())
  }, false, true)
}

async function checkBenchmarkEvidenceLifecycle() {
  const origAt = '2026-12-29T10:00:00.000000Z'
  const stopAt = '2026-12-29T10:05:00.000000Z'
  const matrixScores = ['code', 'baseline'].map((variant_id, index) => ({
    variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
    pass_rate: index ? 1 : 0.5, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
    defect_masked: false, pareto: !index, usd_estimate: '0', known_usd: '0',
    human_minutes: null, tokens: index ? 10 : 0, latency_ms: 10,
  }))
  const runningMatrix = { mode: 'recorded', checker: 'ci_decision.v1', baseline: 'baseline',
    state: 'running', completed: 0, trials: 2, scores: matrixScores, rows: [] }
  const cancelledMatrix = { ...runningMatrix, state: 'cancelled', completed: 1 }
  const pairScores = ['code', 'graph', 'candidate'].map(variant => ({
    variant, version: variant === 'code' ? 'plain.v1' : pin.graph_version_id,
    passed: 1, human_minutes: '0', usd_estimate: '0', known_usd: '0',
  }))
  const runningScored = { checker: 'ci_decision.v1', plan_digest: 'b'.repeat(64), trials: 2,
    scores: pairScores,
    cases: [{ case_id: 'c1', repeat: 1, code: 'pass', graph: 'pass', candidate: 'pass', change: 'still_passing' }],
    state: 'running', reason: 'partial' }
  const cancelledScored = { ...runningScored, state: 'cancelled', reason: 'stopped' }
  const runningUnscored = { checker: 'ci_decision.v1', trials: 2, scores: [], cases: [], state: 'running', reason: 'partial' }
  const cancelledUnscored = { ...runningUnscored, state: 'cancelled', reason: 'stopped' }
  const reviewEnvelope = (entries: Record<string, unknown>[], expiresAt: string | null = null) => ({
    run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
    elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
    known_usd: null, evidence_expires_at: expiresAt, steps: [], pending: [], intervals: [],
    entries, causes: [], can_review: true, judge_enabled: false,
  })

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const runKeys: string[] = []
    const stopKeys: string[] = []
    let runCall = 0
    let stopCall = 0
    let get503 = false
    let holdRetry: { arrived: () => void; release: Promise<void> } | null = null

    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (get503) {
          await route.fulfill({ status: 503, json: { error: { code: 'API001', message: 'busy', retryable: true } } })
          return
        }
        await route.fulfill({ json: reviewEnvelope([]) })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'matrix_preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: origAt, action: 'matrix_preview', key, matrix: {
            mode: 'recorded', state: 'preview', plan_digest: '1'.repeat(64), baseline: 'baseline', checker: 'ci_decision.v1',
            repeats: 1, soft_usd: null, publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
            trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
            limits: operation.limits, variants: [{ variant_id: 'baseline' }],
            preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
              { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
          } } } })
        return
      }
      if (operation.action === 'matrix_run') {
        runKeys.push(key)
        runCall += 1
        if (runCall === 1) {
          await route.fulfill({ status: 503, json: { error: { code: 'API001', message: 'busy', retryable: true } } })
          return
        }
        if (holdRetry) {
          const gate = holdRetry
          holdRetry = null
          gate.arrived()
          await gate.release
        }
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: origAt, action: 'matrix_run', key, matrix: runningMatrix } } })
        return
      }
      if (operation.action === 'stop') {
        stopKeys.push(key)
        stopCall += 1
        const target = String(operation.benchmark_key)
        if (stopCall === 1) {
          await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
            at: stopAt, action: 'stop', key, benchmark_key: target, comparison: cancelledScored } } })
          return
        }
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: stopAt, action: 'stop', key, benchmark_key: target, matrix: cancelledMatrix } } })
        return
      }
      await route.fulfill({ status: 400, json: { error: { code: 'API003', message: 'unexpected', retryable: false } } })
    })

    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')
    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    await button('Check recordings').press('Enter')
    await button('Retry benchmark with same key').waitFor()

    let retryArrived!: () => void
    const retryStarted = new Promise<void>(resolve => { retryArrived = resolve })
    let releaseRetry!: () => void
    const retryGate = new Promise<void>(resolve => { releaseRetry = resolve })
    holdRetry = { arrived: retryArrived, release: retryGate }
    await button('Retry benchmark with same key').press('Enter')
    await retryStarted

    await button('Stop benchmark').press('Enter')
    await page.locator('.benchmark-builder').getByText('Stop unconfirmed. Refresh review to check progress.').waitFor()
    assert(await button('Stop benchmark').isVisible())

    get503 = true
    await button('Stop benchmark').press('Enter')
    await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()
    await page.getByText('Service unavailable. Refresh review and retry.').waitFor()
    assert.equal(await button('Stop benchmark').count(), 0)

    const refresh503 = page.waitForResponse(res => res.request().method() === 'GET' && res.url().endsWith('/review') && res.status() === 503)
    releaseRetry()
    await refresh503
    await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()

    assert.equal(runKeys.length, 2)
    assert.equal(runKeys[0], runKeys[1])
    assert.equal(stopKeys.length, 2)
    assert.equal(stopKeys[0], stopKeys[1])
    assert(await page.getByText(/cancelled · 1 of 2 trials/u).isVisible())
    assert.equal(await page.getByRole('button', { name: /Stop /u }).count(), 0)
    assert.equal(await button('Retry benchmark with same key').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const filler = Array.from({ length: 13 }, (_, index) => ({
      run_id: run, version_id: pin.graph_version_id, at: origAt, action: 'remark', key: 'rem-' + String(index),
      remark: { task_id: 'task-1', attempt_id: 'att_' + '1'.repeat(26), reason: 'manual', step: 'route' },
    }))
    let entries: Record<string, unknown>[] = [
      ...filler,
      { run_id: run, version_id: pin.graph_version_id, at: origAt, action: 'benchmark', key: 'p-scored', comparison: runningScored },
      { run_id: run, version_id: pin.graph_version_id, at: origAt, action: 'benchmark', key: 'p-unscored', comparison: runningUnscored },
      { run_id: run, version_id: pin.graph_version_id, at: origAt, action: 'matrix_run', key: 'm-oldest', matrix: runningMatrix },
    ]
    let expiresAt: string | null = null
    let status: 200 | 403 = 200
    let wrongKindOnce = true

    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (status !== 200) {
          await route.fulfill({ status, json: { error: { code: 'API005', message: 'denied', retryable: false } } })
          return
        }
        await route.fulfill({ json: reviewEnvelope(entries, expiresAt) })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'stop') {
        const target = String(operation.benchmark_key)
        if (target === 'm-oldest' && wrongKindOnce) {
          wrongKindOnce = false
          await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
            at: stopAt, action: 'stop', key, benchmark_key: target, comparison: cancelledScored } } })
          return
        }
        if (target === 'm-oldest') {
          const stopEntry = { run_id: run, version_id: pin.graph_version_id, at: stopAt, action: 'stop',
            key, benchmark_key: target, matrix: cancelledMatrix }
          entries = [stopEntry, ...entries.filter(item => item.key !== 'm-oldest')]
          await route.fulfill({ json: { run_id: run, key, entry: stopEntry } })
          return
        }
        if (target === 'p-unscored') {
          const stopEntry = { run_id: run, version_id: pin.graph_version_id, at: stopAt, action: 'stop',
            key, benchmark_key: target, comparison: cancelledUnscored }
          entries = [stopEntry, ...entries.filter(item => item.key !== 'p-unscored')]
          await route.fulfill({ json: { run_id: run, key, entry: stopEntry } })
          return
        }
        if (target === 'p-scored') {
          const stopEntry = { run_id: run, version_id: pin.graph_version_id, at: stopAt, action: 'stop',
            key, benchmark_key: target, comparison: cancelledScored }
          entries = [stopEntry, ...entries.filter(item => item.key !== 'p-scored')]
          await route.fulfill({ json: { run_id: run, key, entry: stopEntry } })
          return
        }
      }
      await route.fulfill({ status: 400, json: { error: { code: 'API003', message: 'unexpected', retryable: false } } })
    })

    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await button('Stop comparison m-oldest').waitFor()

    await button('Stop comparison m-oldest').press('Enter')
    await page.getByText('Stop unconfirmed. Refresh review to check progress.').waitFor()
    assert(await button('Stop comparison m-oldest').isVisible())

    await button('Stop comparison m-oldest').press('Enter')
    await page.getByText(/cancelled · 1 of 2 trials/u).waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · m-oldest' }).count(), 1)
    assert.equal(await button('Stop comparison m-oldest').count(), 0)

    entries = [
      { run_id: run, version_id: pin.graph_version_id, at: stopAt, action: 'stop', key: 'stop-dup',
        benchmark_key: 'm-oldest', matrix: cancelledMatrix },
      ...entries,
      { run_id: run, version_id: pin.graph_version_id, at: origAt, action: 'matrix_run', key: 'm-oldest',
        matrix: cancelledMatrix },
    ]
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · m-oldest' }).count(), 1)
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · m-oldest' }).locator('time').getAttribute('datetime'), origAt)

    await button('Stop comparison p-unscored').press('Enter')
    await page.getByText('Stopped before the first pair was complete.').waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.getByRole('region', { name: 'Paired comparison · p-unscored' }).count(), 1)
    assert.equal(await button('Stop comparison p-unscored').count(), 0)

    await button('Stop comparison p-scored').press('Enter')
    await page.getByText(/Manual release · cancelled · stopped/u).waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.getByText(/Recorded outputs · Model unverified · p-scored/u).count(), 1)
    assert.equal(await button('Stop comparison p-scored').count(), 0)

    entries = filler
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.locator('[data-benchmark-key]').count(), 0)
    assert.equal(await page.getByText(/Recorded outputs · Model unverified · p-scored/u).count(), 0)

    entries = [{ run_id: run, version_id: pin.graph_version_id, at: stopAt, action: 'stop',
      key: 'stop-final', benchmark_key: 'm-after', matrix: cancelledMatrix }]
    await button('Refresh review').press('Enter')
    await page.getByRole('region', { name: 'Quality vs Cost · m-after' }).waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    expiresAt = '2001-02-01T00:00:00.000000Z'
    await button('Refresh review').press('Enter')
    await page.getByText('Review unavailable. Check your access and retry.').waitFor()
    assert.equal(await page.locator('[data-benchmark-key]').count(), 0)

    expiresAt = null
    await button('Refresh review').press('Enter')
    await page.getByRole('region', { name: 'Quality vs Cost · m-after' }).waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })

    status = 403
    await button('Refresh review').press('Enter')
    await page.getByText('Check Operator and transcript access.').waitFor()
    assert.equal(await page.locator('[data-benchmark-key]').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const finishedMatrix = { ...runningMatrix, state: 'finished', completed: 2 }
    const timeoutMatrix = { ...runningMatrix, state: 'timeout', completed: 1 }
    const failedMatrix = { ...runningMatrix, state: 'failed', completed: 1 }
    let getEntries: Record<string, unknown>[] = []
    let get503 = false
    let holdPost: { arrived: () => void; release: Promise<void>; outcome: '503' | '409' | 'running' } | null = null
    let activeKey = ''

    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        if (get503) {
          await route.fulfill({ status: 503, json: { error: { code: 'API001', message: 'busy', retryable: true } } })
          return
        }
        await route.fulfill({ json: reviewEnvelope(getEntries) })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'matrix_preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: origAt, action: 'matrix_preview', key, matrix: {
            mode: 'recorded', state: 'preview', plan_digest: '1'.repeat(64), baseline: 'baseline', checker: 'ci_decision.v1',
            repeats: 1, soft_usd: null, publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
            trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
            limits: operation.limits, variants: [{ variant_id: 'baseline' }],
            preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
              { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
          } } } })
        return
      }
      if (operation.action === 'matrix_run') {
        activeKey = key
        const gate = holdPost
        holdPost = null
        if (gate) {
          gate.arrived()
          await gate.release
          if (gate.outcome === '503') {
            await route.fulfill({ status: 503, json: { error: { code: 'API001', message: 'busy', retryable: true } } })
            return
          }
          if (gate.outcome === '409') {
            await route.fulfill({ status: 409, json: { error: { code: 'API002', message: 'conflict', retryable: false } } })
            return
          }
          await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
            at: origAt, action: 'matrix_run', key, matrix: runningMatrix } } })
          return
        }
      }
      await route.fulfill({ status: 400, json: { error: { code: 'API003', message: 'unexpected', retryable: false } } })
    })

    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')

    for (const [terminalState, matrixPayload, expectedText, postOutcome] of [
      ['finished', finishedMatrix, /finished · 2 of 2 trials/u, '503'],
      ['timeout', timeoutMatrix, /timeout · 1 of 2 trials/u, 'running'],
      ['failed', failedMatrix, /failed · 1 of 2 trials/u, '409'],
    ] as const) {
      get503 = false
      await button('Preview benchmark').press('Enter')
      await button('Check recordings').waitFor()
      let arrived!: () => void
      const started = new Promise<void>(resolve => { arrived = resolve })
      let release!: () => void
      const gate = new Promise<void>(resolve => { release = resolve })
      holdPost = { arrived, release: gate, outcome: postOutcome }
      await button('Check recordings').press('Enter')
      await started

      getEntries = [{ run_id: run, version_id: pin.graph_version_id, at: origAt, action: 'matrix_run', key: activeKey, matrix: runningMatrix }]
      await button('Refresh review').press('Enter')
      await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
      assert(await page.locator('.benchmark-builder').getByText('Checking trials…').isVisible())
      assert(await button('Stop benchmark').isVisible())

      getEntries = [{ run_id: run, version_id: pin.graph_version_id, at: origAt, action: 'matrix_run', key: activeKey, matrix: matrixPayload }]
      await button('Refresh review').press('Enter')
      await page.getByText(expectedText).waitFor()
      await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
      assert.equal(await page.locator('.benchmark-builder').getByText('Checking trials…').count(), 0)
      assert.equal(await button('Stop benchmark').count(), 0)

      get503 = true
      const refresh503 = page.waitForResponse(res => res.request().method() === 'GET' && res.url().endsWith('/review') && res.status() === 503)
      release()
      await refresh503
      await page.locator('.benchmark-builder fieldset:not([disabled])').first().waitFor()
      assert(await page.getByText(expectedText).isVisible(), terminalState)
      assert.equal(await page.locator('.benchmark-builder').getByText('Checking trials…').count(), 0)
      assert.equal(await button('Stop benchmark').count(), 0)
      assert.equal(await button('Retry benchmark with same key').count(), 0)
      assert.equal(await page.locator('.benchmark-builder [role="status"]').count(), 0)
    }
  }, false, true)
}

export async function checkBenchmarkHistory() {
  const clockA = '2026-12-29T10:00:00.000000Z'
  const clockB = '2026-12-29T09:30:00.000000Z'
  const clockC = '2026-12-29T10:15:00.000000Z'
  const makeScores = (variants: string[]) => ['code', ...variants].map((variant_id, index) => ({
    variant_id, version_id: index ? pin.graph_version_id : null, profile: null,
    pass_rate: index ? 1 : 0.5, first_round_pass: 1, all_round_stability: 1, incomplete: 0,
    defect_masked: false, pareto: !index, usd_estimate: index ? null : '0', known_usd: index ? null : '0',
    human_minutes: null, tokens: index ? 120 : null, latency_ms: index ? 250 : 10,
  }))
  const matrixEntry = (
    key: string, state: 'finished' | 'running' | 'failed', completed = 2,
    at = clockA, variants: string[] = ['baseline'],
  ) => ({
    run_id: run, version_id: pin.graph_version_id, at, action: 'matrix_run', key,
    matrix: { mode: 'recorded', checker: 'ci_decision.v1', baseline: variants[0] ?? 'baseline',
      state, completed, trials: 2, scores: makeScores(variants), rows: [] },
  })

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route => route.fulfill({ json: {
      run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
      elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
      known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [],
      entries: [matrixEntry('bench-only', 'finished')], causes: [], can_review: true, judge_enabled: false,
    } }))
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')

    await page.getByRole('region', { name: 'Quality vs Cost · bench-only' }).waitFor()
    assert.equal(await page.locator('.benchmark-history').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    let entries = [
      matrixEntry('bench-running', 'running', 0, clockA),
      matrixEntry('bench-8', 'finished', 2, clockA, ['codex-base', 'claude']),
      matrixEntry('bench-failed', 'failed', 1, clockA),
      matrixEntry('bench-7', 'finished', 2, clockA, ['baseline']),
      matrixEntry('bench-6', 'finished', 2, clockA, ['baseline', 'pi']),
      matrixEntry('bench-5', 'finished', 2, clockB, ['codex', 'claude', 'pi', 'gemini']),
      matrixEntry('bench-4', 'finished', 2, clockB, ['codex', 'claude', 'pi', 'gemini']),
      matrixEntry('bench-3', 'finished', 2, clockB),
      matrixEntry('bench-2', 'finished', 2, clockB),
      matrixEntry('bench-1', 'finished', 2, clockB),
    ]
    let status: 200 | 403 | 401 = 200
    let canReview = true
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', route => {
      if (status !== 200) {
        return route.fulfill({ status, json: { error: { code: 'API005', message: 'denied', retryable: false } } })
      }
      return route.fulfill({ json: {
        run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
        elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
        known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [],
        entries, causes: [], can_review: canReview, judge_enabled: false,
      } })
    })
    await page.setViewportSize({ width: 375, height: 812 })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')

    await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).waitFor()
    await page.getByRole('region', { name: 'Quality vs Cost · bench-running' }).waitFor()
    await page.getByRole('region', { name: 'Quality vs Cost · bench-failed' }).waitFor()
    await button('Stop comparison bench-running').waitFor()
    assert.equal(await page.locator('section.benchmark').count(), 2)
    assert.equal(await page.locator('.benchmark-history-list').count(), 0)
    const summary = page.locator('.benchmark-history > summary')
    assert.equal(await summary.innerText(), 'Older completed Quality vs Cost results (7)')
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth))

    await summary.focus()
    await page.keyboard.press('Enter')
    const toggles = page.locator('.benchmark-history-list > li > button')
    await toggles.first().waitFor()
    assert.equal(await toggles.count(), 7)
    assert.equal(await page.locator('section.benchmark').count(), 2)
    const row5 = await toggles.nth(2).innerText()
    const row4 = await toggles.nth(3).innerText()
    assert.match(row5, /GMT|UTC/u)
    assert.match(row5, /codex vs claude, pi \+1/u)
    assert.match(row5, /Recorded · finished · 2\/2 trials · 5 variants/u)
    assert.match(row5, /bench-5.*Show plot/su)
    assert.match(row4, /bench-4.*Show plot/su)
    assert.notEqual(row5, row4)
    assert.equal(await toggles.nth(2).locator('time').getAttribute('datetime'), clockB)

    const toggle5 = toggles.filter({ hasText: 'bench-5' })
    const toggle2 = toggles.filter({ hasText: 'bench-2' })
    await toggle5.focus()
    await page.keyboard.press('Enter')
    assert.equal(await toggle5.getAttribute('aria-expanded'), 'true')
    assert(await toggle5.evaluate(element => document.activeElement === element))
    await page.getByRole('region', { name: 'Quality vs Cost · bench-5' }).waitFor()

    await toggle2.focus()
    await page.keyboard.press('Enter')
    assert.equal(await toggle2.getAttribute('aria-expanded'), 'true')
    await page.getByRole('region', { name: 'Quality vs Cost · bench-2' }).waitFor()
    assert.equal(await page.locator('section.benchmark').count(), 4)
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth))

    await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis').selectOption('cost')
    await page.getByRole('region', { name: 'Quality vs Cost · bench-2' }).getByLabel('Horizontal axis').selectOption('latency')
    await toggle5.focus()
    await page.keyboard.press('Enter')
    assert.equal(await toggle5.getAttribute('aria-expanded'), 'false')
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-5' }).count(), 0)
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-2' }).count(), 1)

    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis').inputValue(), 'cost')
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-2' }).getByLabel('Horizontal axis').inputValue(), 'latency')
    assert.equal(await toggle2.getAttribute('aria-expanded'), 'true')

    await summary.focus()
    await page.keyboard.press('Enter')
    await page.locator('.benchmark-history-list').waitFor({ state: 'detached' })
    const axis8 = page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis')
    await axis8.focus()
    entries = [matrixEntry('bench-9', 'finished', 2, clockC, ['new-base']), ...entries]
    await page.evaluate(() => {
      const refresh = Array.from(document.querySelectorAll('button')).find(item => item.textContent === 'Refresh review')
      refresh?.click()
    })
    await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
    const toggle8 = page.locator('button[data-history-key="bench-8"]')
    await toggle8.waitFor()
    assert.equal(await toggle8.getAttribute('aria-expanded'), 'true')
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis').inputValue(), 'cost')
    assert(await toggle8.evaluate(element => document.activeElement === element))

    for (const width of [1792, 1440, 800, 768, 540, 320]) {
      await page.setViewportSize({ width, height: 812 })
      const metrics = await page.evaluate(() => {
        const overflow = document.documentElement.scrollWidth > document.documentElement.clientWidth
        const context = document.querySelector('.process-review > .workflow-context')
        const contextCode = context?.querySelector('code')
        const contextDisplay = contextCode ? getComputedStyle(contextCode).display : ''
        const contextLine = context ? parseFloat(getComputedStyle(context).lineHeight) : 0
        const contextLines = context && contextLine > 0 ? Math.round(context.getBoundingClientRect().height / contextLine) : 0
        const idLines = Array.from(document.querySelectorAll('.benchmark-key button code')).map(code => {
          const line = parseFloat(getComputedStyle(code).lineHeight)
          return line > 0 ? Math.round(code.getBoundingClientRect().height / line) : 0
        })
        return { overflow, contextDisplay, contextLines, idLines }
      })
      assert.equal(metrics.overflow, false)
      assert.equal(metrics.contextDisplay, 'inline')
      if (width >= 768) assert.equal(metrics.contextLines, 1)
      assert(metrics.idLines.length > 0 && metrics.idLines.every(lines => lines === 1))
    }

    await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).getByLabel('Horizontal axis').selectOption('cost')

    canReview = false
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
    assert.equal(await page.locator('.benchmark-builder').count(), 0)
    assert.equal(await page.getByRole('button', { name: /Stop comparison/u }).count(), 0)
    assert.equal(await page.locator('.benchmark-history-list').count(), 0)
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).getByLabel('Horizontal axis').inputValue(), 'tokens')
    await summary.focus()
    await page.keyboard.press('Enter')
    await toggle8.waitFor()
    assert.equal(await toggle8.getAttribute('aria-expanded'), 'false')
    await toggle8.focus()
    await page.keyboard.press('Enter')
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis').inputValue(), 'tokens')

    await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).getByLabel('Horizontal axis').selectOption('cost')
    await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis').selectOption('latency')
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await toggle8.getAttribute('aria-expanded'), 'true')
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).getByLabel('Horizontal axis').inputValue(), 'cost')
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis').inputValue(), 'latency')

    canReview = true
    await button('Refresh review').press('Enter')
    await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await page.locator('.benchmark-builder').count(), 1)
    assert.equal(await toggle8.getAttribute('aria-expanded'), 'true')
    assert.equal(await page.getByRole('region', { name: 'Quality vs Cost · bench-8' }).getByLabel('Horizontal axis').inputValue(), 'latency')

    status = 403
    await button('Refresh review').press('Enter')
    await page.getByText('Check Operator and transcript access.').waitFor()
    assert.equal(await page.locator('section.benchmark').count(), 0)
    assert.equal(await page.locator('.benchmark-history').count(), 0)

    status = 200
    await button('Refresh review').press('Enter')
    await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor()
    assert.equal(await page.locator('.benchmark-history-list').count(), 0)
    assert.equal(await page.locator('section.benchmark').count(), 2)

    status = 401
    await button('Refresh review').press('Enter')
    await page.getByRole('region', { name: 'Quality vs Cost · bench-9' }).waitFor({ state: 'detached' })
    assert.equal(await page.locator('.benchmark-history').count(), 0)
  }, false, true)

  await journey('disabled', async page => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    let entries = [matrixEntry('bench-a', 'finished', 2, clockB, ['alpha'])]
    let runMode: 'budget_saved' | 'hold' = 'budget_saved'
    let holdRun: { arrived: () => void; release: Promise<void> } | null = null
    let lastRunKey = ''
    const budgetBody = { error: { code: 'API002', message: 'limit', retryable: false, details: { reason: 'read_budget_exceeded' } } }
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ json: {
          run_id: run, version_id: pin.graph_version_id, graph: 'ci_decision', sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [],
          entries, causes: [], can_review: true, judge_enabled: false,
        } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: Record<string, unknown> }
      if (operation.action === 'matrix_preview') {
        await route.fulfill({ json: { run_id: run, key, entry: { run_id: run, version_id: pin.graph_version_id,
          at: clockA, action: 'matrix_preview', key, matrix: {
            mode: 'recorded', repeats: 1, plain: true, soft_usd: null, baseline: 'baseline',
            checker: 'ci_decision.v1', state: 'preview', plan_digest: 'b'.repeat(64),
            publication: false, external_writes: false, production_triggers: false, inbox_waits: 0,
            trials: 2, with_model: 1, without_model: 1, usd_estimate: '0', known_usd: '0', budget: 'within',
            limits: operation.limits, variants: [{ variant_id: 'baseline' }],
            preflight: [{ case_id: 'case-1', repeat: 1, variant_id: 'code', issue: null },
              { case_id: 'case-1', repeat: 1, variant_id: 'baseline', issue: null }],
          } } } })
        return
      }
      lastRunKey = key
      if (runMode === 'budget_saved') {
        entries = [matrixEntry(key, 'finished', 2, clockA, ['saved-retry']), ...entries]
        await route.fulfill({ status: 409, json: budgetBody })
        return
      }
      if (holdRun) {
        const gate = holdRun
        holdRun = null
        gate.arrived()
        await gate.release
      }
      const savedMatrix = matrixEntry(key, 'finished', 2, clockC, ['bench-c'])
      entries = [savedMatrix, ...entries]
      await route.fulfill({ json: { run_id: run, key, entry: savedMatrix } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
    await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
    await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
      name: 'case.json',
      mimeType: 'application/json',
      buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
    })
    await page.locator('.benchmark-builder select').nth(1).selectOption('1')

    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    await button('Check recordings').press('Enter')
    await button('Retry benchmark with same key').waitFor()

    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await button('Retry benchmark with same key').count(), 0)
    assert.equal(await page.locator('.benchmark-builder').getByText(/timed out|unconfirmed/u).count(), 0)

    entries = Array.from({ length: 16 }, (_, index) =>
      matrixEntry('rotated-' + String(index), 'finished', 2, clockA, ['rot-' + String(index)]))
    await button('Refresh review').press('Enter')
    await page.getByText('Checking run evidence…').waitFor({ state: 'hidden' })
    assert.equal(await button('Retry benchmark with same key').count(), 0)
    assert.equal(await page.locator('.benchmark-builder').getByText(/timed out|unconfirmed/u).count(), 0)

    runMode = 'hold'
    await button('Preview benchmark').press('Enter')
    await button('Check recordings').waitFor()
    let runArrived!: () => void
    const runStarted = new Promise<void>(resolve => { runArrived = resolve })
    let releaseRun!: () => void
    const runGate = new Promise<void>(resolve => { releaseRun = resolve })
    holdRun = { arrived: runArrived, release: runGate }
    await button('Check recordings').press('Enter')
    await runStarted

    entries = [matrixEntry('bench-b', 'finished', 2, clockA, ['beta']), ...entries]
    await button('Refresh review').press('Enter')
    await page.getByRole('region', { name: 'Quality vs Cost · bench-b' }).waitFor()
    await page.getByRole('region', { name: 'Quality vs Cost · bench-b' }).getByLabel('Horizontal axis').focus()

    releaseRun()
    await page.getByRole('region', { name: 'Quality vs Cost · ' + lastRunKey }).waitFor()
    const toggleB = page.locator('button[data-history-key="bench-b"]')
    await toggleB.waitFor()
    assert.equal(await toggleB.getAttribute('aria-expanded'), 'true')
    assert(await toggleB.evaluate(element => document.activeElement === element))
  }, false, true)
}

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

export async function checkStepPaging() {
  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
    const title = page.locator('#step-title')
    const overview = page.locator('.step-overview')
    const records = page.getByRole('list', { name: 'Run events' }).locator('li')
    const links = page.getByRole('combobox', { name: 'Graph links' })
    const extended = {
      ...topology,
      root: {
        nodes: [...rootBody.nodes, { id: 'done', kind: 'command', body: null }],
        edges: [
          ...rootBody.edges,
          { source: 'manual', target: 'done', kinds: ['input'] },
          { source: 'match', target: 'done', kinds: ['control'] },
        ],
      },
    }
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
    const assertUniquePagingNames = async () => {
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

    await page.setViewportSize({ width: 1440, height: 900 })
    await withPatchListing(page, () => page.goto(url))
    await page.locator('#map-manual').waitFor()

    assert.equal(await records.count(), 100)
    assert.deepEqual(cursors, [null])
    assert.equal(await button('Earlier event page').count(), 0)
    assert.equal(await button('Latest event page').count(), 0)

    await page.locator('#map-link').click()
    assert.match(await overview.innerText(), /Check individual instances in Events\./u)
    assert.equal(await button('Earlier event page').count(), 0)
    assert.equal(await button('Latest event page').count(), 0)

    await page.locator('#map-route').click()
    assert.match(await overview.innerText(), /No node state was recorded on this page\./u)
    assert.equal(await button('Earlier event page').count(), 1)
    assert.equal(await button('Latest event page').count(), 0)

    await page.locator('#map-match').click()
    assert.match(await overview.innerText(), /No update for this step on this page\./u)
    assert.equal(await button('Earlier event page').count(), 1)
    assert.equal(await button('Latest event page').count(), 0)
    assert.equal(await button('Earlier events').count(), 1)
    await assertUniquePagingNames()

    await links.selectOption('main')
    await button('Zoom in').click()
    await button('Zoom in').click()
    await page.getByRole('region', { name: 'Graph canvas' }).press('ArrowRight')
    const beforeState = await page.evaluate(() => ({
      zoom: document.querySelector('.zoom-level')?.textContent,
      transform: document.querySelector<HTMLElement>('.map-plane')?.style.transform,
    }))

    await withPatchListing(page, () => button('Earlier event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('20 on this page').waitFor()

    assert.deepEqual(cursors, [null, 'page-2'])
    assert.equal(topologyReads, 1)
    assert.equal(await title.innerText(), 'match')
    assert.equal(await button('Graph').getAttribute('aria-pressed'), 'true')
    assert.equal(await links.inputValue(), 'main')
    assert.deepEqual(await page.evaluate(() => ({
      zoom: document.querySelector('.zoom-level')?.textContent,
      transform: document.querySelector<HTMLElement>('.map-plane')?.style.transform,
    })), beforeState)
    await checkKeyboardFocus(title)
    assert(await title.evaluate(element => {
      const rect = element.getBoundingClientRect()
      return rect.top >= 0 && rect.bottom <= innerHeight
    }))
    assert.equal(await button('Earlier event page').count(), 1)
    assert.equal(await button('Latest event page').count(), 1)
    assert.equal(await button('Earlier events').count(), 1)
    await assertUniquePagingNames()

    await withPatchListing(page, () => button('Earlier event page').press('Enter'))
    await page.locator('#map-match').getByText('Succeeded').waitFor()

    assert.deepEqual(cursors, [null, 'page-2', 'page-3'])
    assert.equal(topologyReads, 1)
    assert.equal(await title.innerText(), 'match')
    assert.equal(await button('Earlier event page').count(), 0)
    assert.equal(await button('Latest event page').count(), 1)
    assert.equal(await button('Inspect step and attempts').count(), 1)
    await checkKeyboardFocus(title)
    assert.deepEqual(await page.evaluate(() => ({
      zoom: document.querySelector('.zoom-level')?.textContent,
      transform: document.querySelector<HTMLElement>('.map-plane')?.style.transform,
    })), beforeState)

    await button('Inspect step and attempts').press('Enter')
    const inspector = page.locator('#event-inspector')
    await inspector.waitFor()
    assert.equal(await button('Earlier event page').count(), 0)
    assert.equal(await button('Latest event page').count(), 0)
    await page.keyboard.press('Escape')
    await inspector.waitFor({ state: 'detached' })
    assert.equal(await button('Latest event page').count(), 1)

    await withPatchListing(page, () => button('Latest event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()

    assert.deepEqual(cursors, [null, 'page-2', 'page-3', null])
    assert.equal(topologyReads, 1)
    assert.equal(await title.innerText(), 'match')
    assert.equal(await button('Earlier event page').count(), 1)
    assert.equal(await button('Latest event page').count(), 0)
    await checkKeyboardFocus(title)
    assert.deepEqual(await page.evaluate(() => ({
      zoom: document.querySelector('.zoom-level')?.textContent,
      transform: document.querySelector<HTMLElement>('.map-plane')?.style.transform,
    })), beforeState)

    for (const width of [375, 320]) {
      await page.setViewportSize({ width, height: 667 })
      await page.locator('.map-steps').waitFor()
      await page.locator('#map-match').press('Enter')
      await button('Earlier event page').waitFor()
      assert.equal(await button('Steps').getAttribute('aria-pressed'), 'true')
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      assert(await overview.evaluate(element => element.scrollWidth <= element.clientWidth))

      await withPatchListing(page, () => button('Earlier event page').press('Enter'))
      await page.locator('.timeline-observed').getByText('20 on this page').waitFor()
      assert.equal(await button('Steps').getAttribute('aria-pressed'), 'true')
      assert.equal(await title.innerText(), 'match')
      await checkKeyboardFocus(title)
      assert(await title.evaluate(element => {
        const rect = element.getBoundingClientRect()
        return rect.top >= 0 && rect.bottom <= innerHeight
      }))
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      assert(await overview.evaluate(element => element.scrollWidth <= element.clientWidth))

      await withPatchListing(page, () => button('Latest event page').press('Enter'))
      await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
      assert.equal(await button('Steps').getAttribute('aria-pressed'), 'true')
      assert.equal(await title.innerText(), 'match')
      await checkKeyboardFocus(title)
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    }
    diagnostics.check()
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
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
    let pending: { cursor: string | null; arrive: () => void; wait: Promise<void> } | undefined
    let failStatus: 503 | 403 | null = null
    let requests = 0
    await page.clock.install({ time: 1000 })
    await page.route(pagePath, async (route, request) => {
      const cursor = new URL(request.url()).searchParams.get('cursor')
      requests++
      if (pending?.cursor === cursor) {
        const current = pending
        pending = undefined
        current.arrive()
        await current.wait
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
      let arrive!: () => void
      let release!: () => void
      const started = new Promise<void>(resolve => { arrive = resolve })
      const wait = new Promise<void>(resolve => { release = resolve })
      pending = { cursor: name === 'Earlier event page' ? 'earlier-1' : null, arrive, wait }
      try {
        if (click) await button(name).click()
        else await button(name).press('Enter')
        await started
        assert.equal(requests, before + 1)
        await inspect()
        assert.equal(requests, before + 1)
      } finally {
        release()
      }
    })
    const returnFromStep = async () => {
      await during('Latest event page', async () => {
        for (const selector of ['.graph-tabs', '.graph-stage', '.step-overview']) {
          assert.equal(await page.locator(selector).getAttribute('inert'), '')
        }
        const latest = button('Latest event page')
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

    await button('Inspect step and attempts').press('Enter')
    await page.getByRole('button', { name: /Inspect attempt/u }).press('Enter')
    await button('Follow this attempt').press('Enter')
    await page.getByRole('heading', { name: 'Attempt history' }).waitFor()
    assert.equal(await button('Earlier event page').count(), 0)
    assert.equal(await button('Latest event page').count(), 0)
    await page.keyboard.press('Escape')
    await page.getByRole('heading', { name: 'Attempt history' }).waitFor({ state: 'detached' })

    await page.locator('#map-match').click()
    await button('Earlier event page').waitFor()

    await during('Earlier event page', async () => {
      assert.equal(await page.locator('.step-overview').getAttribute('inert'), '')
      assert.equal(await button('Earlier event page').getAttribute('aria-disabled'), 'true')
      await button('Earlier event page').evaluate(element => { if (element instanceof HTMLElement) element.click() })
    }, true)
    await page.locator('#map-match').getByText('Succeeded').waitFor()
    assert(await title.evaluate(element => {
      const rect = element.getBoundingClientRect()
      return element === document.activeElement && rect.top >= 4 && rect.bottom <= innerHeight - 4
    }))

    await returnFromStep()

    await page.setViewportSize({ width: 375, height: 667 })
    await page.locator('.map-steps').waitFor()
    await withPatchListing(page, () => button('Earlier event page').press('Enter'))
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
    await checkKeyboardFocus(button('Reload latest'))

    await during('Earlier event page', () => button('Reload latest').focus())
    await page.locator('#map-match').getByText('Succeeded').waitFor()
    await checkKeyboardFocus(button('Reload latest'))

    await during('Latest event page', () => button('Reload latest').focus())
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
    await checkKeyboardFocus(button('Reload latest'))

    await withPatchListing(page, () => button('Earlier events').press('Enter'))
    await page.locator('#map-match').getByText('Succeeded').waitFor()
    await checkKeyboardFocus(button('Reload latest'))

    await withPatchListing(page, () => button('Reload latest').press('Enter'))
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
    await checkKeyboardFocus(button('Reload latest'))

    const polled = page.waitForResponse(pagePath)
    await page.clock.runFor(2500)
    await polled
    await page.locator('.refreshing[data-visible="false"]').waitFor({ state: 'attached' })
    await checkKeyboardFocus(button('Reload latest'))

    failStatus = 503
    await button('Earlier event page').press('Enter')
    await button('Retry page').waitFor()
    await checkKeyboardFocus(button('Retry page'))
    assert.equal(await button('Earlier event page').count(), 0)
    await withPatchListing(page, () => button('Retry page').press('Enter'))
    await page.locator('#map-match').getByText('Succeeded').waitFor()
    await checkKeyboardFocus(page.getByRole('heading', { name: 'Events' }))

    await withPatchListing(page, () => button('Latest event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('100 on this page').waitFor()
    await checkKeyboardFocus(title)

    failStatus = 403
    await button('Earlier event page').press('Enter')
    await page.locator('.history-notice').getByText('API005').waitFor()
    assert.match(await page.locator('.history-notice').innerText(), /don’t have access.*events/u)
    assert.equal(await button('Earlier event page').count(), 0)
    assert.equal(await button('Latest event page').count(), 0)
    assert.equal(await page.locator('.step-overview').count(), 0)
    assert.deepEqual(diagnostics.events.map(event => event.kind), ['http', 'console', 'http', 'console'])
  }, false, true)

  await journey('disabled', async (page, diagnostics) => {
    const button = (name: string) => page.getByRole('button', { name, exact: true })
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
    assert.equal(await button('Earlier event page').count(), 1)

    await withPatchListing(page, () => button('Earlier event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('2 on this page').waitFor()

    assert.equal(await selector.inputValue(), 'loop@2')
    assert.deepEqual(await optionValues(), ['', 'retry', 'loop@1', 'loop@2'])
    assert.equal(await title.innerText(), 'review')
    await checkKeyboardFocus(title)
    assert.match(await page.locator('#map-draft').innerText(), /No event/u)
    assert.match(await page.locator('#map-review').innerText(), /No event/u)
    assert.equal(await button('Earlier event page').count(), 1)
    assert.equal(await button('Latest event page').count(), 1)

    const session = origin + '/api/v1/auth/current-session?limit=100'
    await Promise.all([
      page.waitForEvent('requestfinished', request => request.url() === session),
      button('New run on default').press('Enter'),
    ])
    await button('Start run').waitFor()
    await withPatchListing(page, () => page.goBack())
    await page.locator('.timeline-observed').getByText('2 on this page').waitFor()
    await selector.waitFor()

    assert.equal(await selector.inputValue(), 'loop@2')
    assert.equal(await title.innerText(), 'review')
    assert.match(await page.locator('#map-review').innerText(), /No event/u)
    assert.equal(await button('Inspect step and attempts').count(), 0)

    await withPatchListing(page, () => button('Earlier event page').press('Enter'))
    await page.locator('#map-review').getByText('Succeeded').waitFor()

    assert.equal(await selector.inputValue(), 'loop@2')
    assert.deepEqual(await optionValues(), ['', 'retry', 'loop@2'])
    assert.equal(await title.innerText(), 'review')
    await checkKeyboardFocus(title)
    assert.match(await page.locator('#map-draft').innerText(), /No event/u)
    assert.equal(await button('Inspect step and attempts').count(), 1)
    assert.equal(await button('Earlier event page').count(), 0)
    assert.equal(await button('Latest event page').count(), 1)

    await withPatchListing(page, () => button('Latest event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('3 on this page').waitFor()

    assert.equal(await selector.inputValue(), 'loop@2')
    assert.equal(await title.innerText(), 'review')
    await checkKeyboardFocus(title)
    assert.match(await page.locator('#map-draft').innerText(), /Succeeded/u)
    assert.match(await page.locator('#map-review').innerText(), /No event/u)
    assert.equal(await button('Earlier event page').count(), 1)
    assert.equal(await button('Latest event page').count(), 0)

    await withPatchListing(page, () => button('Earlier event page').press('Enter'))
    await page.locator('.timeline-observed').getByText('2 on this page').waitFor()
    await selector.selectOption('loop@1')

    assert.equal(await selector.inputValue(), 'loop@1')
    assert.deepEqual(await optionValues(), ['', 'retry', 'loop@1'])
    assert.match(await page.locator('#map-review').innerText(), /Failed/u)
    diagnostics.check()
  }, false, true)
}

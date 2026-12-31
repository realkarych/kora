import assert from 'node:assert/strict'
import { once } from 'node:events'
import { join } from 'node:path'
import { appearance, journey, origin, root } from './run-list.ts'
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
    let policy: unknown = settings
    const commands: unknown[] = []
    await page.route(pagePath, route => route.fulfill({ json: history }))
    await page.route(version, route => route.fulfill({ json: topology }))
    await page.route(origin + root + 'runs/' + run + '/review', async route => {
      if (route.request().method() === 'GET') {
        await route.fulfill({ json: { run_id: run, version_id: pin.graph_version_id, graph: pin.graph, sample: [run],
          elapsed_seconds: null, work_seconds: null, active_seconds: null, human_minutes: null, usd_estimate: null,
          known_usd: null, evidence_expires_at: null, steps: [], pending: [], intervals: [], entries: [], causes: [],
          can_review: true, outcomes: ['hold', 'process'], judge_settings: policy } })
        return
      }
      const { key, operation } = route.request().postDataJSON() as { key: string; operation: unknown }
      commands.push(operation)
      policy = updated
      await route.fulfill({ json: { run_id: run, key, ...(commands.length === 1 ? { judge_settings: policy }
        : { entry: { run_id: run, version_id: pin.graph_version_id } }) } })
    })
    await page.goto(url)
    await page.locator('#map-manual').waitFor()
    await button('More').press('Enter')
    await button('Task waits and process review').press('Enter')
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

    await page.locator('.process-review input[name="task"]').first().fill('routing')
    await button('Assess').press('Enter')
    await page.getByText('Review saved. Release remains manual.').waitFor()

    assert.deepEqual(commands[1], { action: 'assess', expected: 'hold', task_id: 'routing', judge_revision: updated.revision })

    policy = { ...settings, criterion_from_graph: true, criterion: question, allow_output: false }
    await button('Refresh review').press('Enter')
    await page.getByText('Evaluate this run or prepare a case').press('Enter')
    await toggle.press('Space')

    assert(await page.getByText(question).isVisible())
    assert.equal(await page.getByRole('textbox', { name: /Judge question/u }).count(), 0)
    assert(await page.getByLabel('Step output', { exact: true }).isDisabled())
    assert(!(await page.getByLabel('Step output', { exact: true }).isChecked()))
    assert(await button('Save AI judge').isDisabled())
    policy = { ...settings, allow_input: false, allow_output: false, destination: null }
    await button('Refresh review').press('Enter')
    await page.getByText('Evaluate this run or prepare a case').press('Enter')

    assert(await page.getByText(/Ask an administrator to configure a judge/u).isVisible())
    assert(await toggle.isDisabled())
    assert(await button('Assess').isEnabled())
    assert.deepEqual(diagnostics.events, [])
  }, false, true)
}

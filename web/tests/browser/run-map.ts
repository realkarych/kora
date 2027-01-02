import assert from 'node:assert/strict'
import { join } from 'node:path'
import { webRoot } from './build.ts'
import { Ownership, checkCleanup } from './ownership.ts'
import { checkKeyboardFocus, contextFor, Diagnostics } from './page.ts'
import { journey, origin, root } from './run-list.ts'
import { saved } from './run-result.ts'
import { chain, history, pagePath, pin, rootBody, row, run, topology, url, version } from './topology-fixture.ts'

export async function checkMapViewport(output: string) {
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

export async function checkUnchangedPlot() {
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

export async function checkMapNavigation(output: string) {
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

export async function checkMapLabelsAndJoins() {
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

export async function checkMobileBack(output: string, short = false) {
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

export async function checkLargeMap(output: string) {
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

export async function checkBindings(output: string) {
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

export async function checkLongJoin(output: string) {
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

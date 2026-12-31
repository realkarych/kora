import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { once } from 'node:events'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { buffer } from 'node:stream/consumers'
import { pipeline } from 'node:stream/promises'
import type { Page } from 'playwright'
import { holdDeniedTraceBody } from './attempt-trace.ts'
import { webRoot } from './build.ts'
import { checkKeyboardFocus } from './page.ts'
import { journey, origin, root } from './run-list.ts'
import { events, saved } from './run-result.ts'

const run = saved.run_id
const url = origin + '/console/runs/default/' + run
const path = origin + root + 'runs/' + run
const endpoint = path + '/patches'
const history = events(run, true)
const [end, step] = history.items
assert(end && step)
const failed = { ...end, kind: 'run.failed' }
const completed = { ...step, kind: 'attempt.succeeded', node_path: 'fix@2.edit' }
const stopped = { ...history, items: [failed, completed] }
const pageSize = 196608
const bytes = Buffer.alloc(pageSize + 2, 'private')
const hash = (data: Buffer) => createHash('sha256').update(data).digest('hex')
const patch = { attempt_id: saved.attempt_id, node_path: completed.node_path, base_rev: 'e'.repeat(40),
  size_bytes: bytes.length, sha256: hash(bytes), empty: false, availability: 'available' }
const unchanged = { ...patch, attempt_id: 'att_' + '1'.repeat(26), node_path: 'fix@3.edit',
  size_bytes: 0, sha256: hash(Buffer.alloc(0)), empty: true }
const envelope = { namespace: 'default', run_id: run, items: [patch], chunk: null }
const query = '?attempt_id=' + patch.attempt_id + '&offset='
const download = (page: Page) => page.getByRole('button', { name: 'Download patch', exact: true })
const reload = (page: Page) => page.evaluate(() => { window.dispatchEvent(new Event('focus')) })

function part(offset: number, data = bytes) {
  const end = offset + pageSize
  return { ...envelope, chunk: { offset, data_base64: data.subarray(offset, end).toString('base64'),
    next_offset: end < bytes.length ? end : null } }
}

async function checkDownload(output: string) {
  await journey('disabled', async (page, diagnostics) => {
    const items = [patch, unchanged, ...['worker_only', 'expired', 'restricted'].flatMap((availability, index) =>
      [patch, unchanged].map((item, variant) => {
        const number = 2 + index * 2 + variant
        return { ...item, availability, node_path: 'fix@' + String(number + 2) + '.edit', attempt_id: 'att_' + String(number).repeat(26) }
      }))]
    const calls: string[] = []
    const region = page.getByRole('region', { name: 'Git patches' })
    const rows = region.getByRole('listitem')
    const button = rows.first().getByRole('button', { name: 'Download patch' })
    const emptyQuery = '?attempt_id=' + unchanged.attempt_id + '&offset=0'
    let corrupt = false
    let downloads = 0
    page.on('download', () => { downloads++ })
    const html = await readFile(join(webRoot, '../src/kora/api/static/index.html'), 'utf8')
    await page.route(url, route => route.fulfill({
      contentType: 'text/html', body: html.replace('</head>', '<meta name="kora-auth-mode" content="oidc" /></head>'),
      headers: {
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
          + "connect-src 'self'; img-src data:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
      },
    }))
    await page.route(path + '/events?**', route => route.fulfill({ json: stopped }))
    await page.route(endpoint + '**', async (route, request) => {
      const search = new URL(request.url()).search
      assert.equal(request.method(), 'GET')
      assert.equal(await request.headerValue('authorization'), null)
      assert.equal(await request.headerValue('referer'), null)
      assert.equal(request.postData(), null)
      calls.push(search)
      if (search === emptyQuery) {
        await route.fulfill({ json: { ...envelope, items: [unchanged], chunk: { offset: 0, data_base64: '', next_offset: null } } })
        return
      }
      const offset = search === query + '0' ? 0 : pageSize
      await route.fulfill({ json: search ? part(offset, corrupt ? Buffer.alloc(bytes.length) : bytes) : { ...envelope, items } })
    })

    await page.goto(url)
    await button.waitFor()
    await page.evaluate(async () => { await document.fonts.ready })

    assert.equal(await download(page).count(), 2)
    assert(await page.getByText('No saved result.').isVisible())
    for (const [index, item] of items.entries()) {
      const row = rows.nth(index)
      const label = item.availability === 'available' ? 'Download patch' : item.availability === 'worker_only'
        ? 'Worker only' : item.availability === 'expired' ? 'Expired' : 'Transcript access required'
      assert(await row.getByText(item.empty ? 'No changes' : 'Changes', { exact: true }).isVisible())
      assert(await row.getByText(item.empty ? '0 bytes' : '196,610 bytes', { exact: true }).isVisible())
      assert(await row.getByText(label, { exact: true }).isVisible())
    }
    const details = region.locator('summary').first()
    await details.press('Enter')

    assert(await region.getByText(patch.sha256, { exact: true }).first().isVisible())
    assert(await region.getByText(patch.base_rev, { exact: true }).first().isVisible())
    for (const colorScheme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme })
      for (const width of [1280, 320]) {
        await page.setViewportSize({ width, height: 844 })

        assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
        await region.screenshot({ path: join(output, 'patches-' + colorScheme + '-' + String(width) + '.png') })
      }
    }

    await details.press('Enter')
    await page.keyboard.press('Tab')

    await checkKeyboardFocus(button)
    assert.deepEqual(calls, [''])

    const digest = createHash('sha256')

    const [file] = await Promise.all([page.waitForEvent('download'), page.keyboard.press('Enter')])
    await region.getByText(/SHA-256 verified/u).waitFor()
    await pipeline(await file.createReadStream(), digest)

    assert.equal(file.suggestedFilename(), 'kora-' + patch.attempt_id.slice(4) + '.patch')
    assert(file.url().startsWith('blob:' + origin + '/'))
    assert(await page.evaluate(() => localStorage.length === 0 && sessionStorage.length === 0))
    assert.equal(digest.digest('hex'), patch.sha256)
    assert.deepEqual(calls, ['', query + '0', query + String(pageSize)])
    assert(await button.evaluate(el => el === document.activeElement))
    assert(!(await page.locator('body').innerText()).includes('private'))
    await file.delete()
    corrupt = true

    await button.press('Enter')
    await region.getByText(/verification failed/u).waitFor()

    assert.equal(downloads, 1)
    assert.equal(await page.locator('a[download]').count(), 0)
    const emptyButton = rows.nth(1).getByRole('button', { name: 'Download patch' })

    const [emptyFile] = await Promise.all([page.waitForEvent('download'), emptyButton.press('Enter')])
    await rows.nth(1).getByText(/SHA-256 verified/u).waitFor()
    const content = await buffer(await emptyFile.createReadStream())

    assert.equal(downloads, 2)
    assert.equal(emptyFile.suggestedFilename(), 'kora-' + unchanged.attempt_id.slice(4) + '.patch')
    assert.equal(content.length, 0)
    assert.equal(hash(content), unchanged.sha256)
    assert.deepEqual(calls, ['', query + '0', query + String(pageSize), query + '0', query + String(pageSize), emptyQuery])
    assert(await emptyButton.evaluate(el => el === document.activeElement))
    await emptyFile.delete()
    diagnostics.check()
  })
}

async function checkAccess() {
  await journey('disabled', async (page, diagnostics) => {
    await page.route(path + '/events?**', route => route.fulfill({ json: stopped }))
    await page.route(endpoint, route => route.fulfill({ json: envelope }))
    const first = endpoint + query + '0'
    const button = download(page)
    const signIn = page.getByRole('link', { name: 'Sign in with OIDC' })
    let downloads = 0
    page.on('download', () => { downloads++ })
    await page.goto(url)
    await button.waitFor()
    await holdDeniedTraceBody(page, first)
    await page.route(first, route => route.fulfill({ status: 403, body: 'private' }), { times: 1 })

    await button.press('Enter')
    await page.getByText('Transcript access required').waitFor()

    assert.equal(await button.count(), 0)
    assert(await page.locator('.run-patches summary').evaluate(el => el === document.activeElement))
    assert(await page.getByText(patch.attempt_id, { exact: true }).first().isVisible())
    assert(!(await page.locator('body').innerText()).includes('private'))
    await reload(page)
    await button.waitFor()
    await page.route(first, route => route.fulfill({ status: 404, body: 'private' }), { times: 1 })

    await button.press('Enter')
    await page.getByText(/Patch unavailable/u).waitFor()

    assert.equal(downloads, 0)
    await page.route(first, route => route.fulfill({ status: 401, body: 'private' }), { times: 1 })

    await button.press('Enter')
    await signIn.waitFor()

    assert.equal(await page.locator('.run-patches, .history-list').count(), 0)
    assert.equal(downloads, 0)
    assert.deepEqual(diagnostics.events.filter(item => item.kind === 'http').map(item => item.detail), ['403', '404', '401'])
    assert(diagnostics.events.every(item => ['http', 'console'].includes(item.kind)
      || (item.kind === 'requestfailed' && item.detail === 'net::ERR_ABORTED')))
  })
  await journey('disabled', async (page, diagnostics) => {
    await page.route(path + '/events?**', route => route.fulfill({ json: stopped }))
    await page.route(endpoint, route => route.fulfill({ json: envelope }), { times: 1 })
    await page.goto(url)
    await download(page).waitFor()
    await holdDeniedTraceBody(page, endpoint)
    await page.route(endpoint, route => route.fulfill({ status: 403, body: 'private' }))

    await reload(page)
    await page.getByText(/Access to this run was denied/u).waitFor()

    assert.equal(await page.locator('body').getAttribute('data-trace-aborted'), '403')
    assert.equal(await page.locator('.run-patches, .history-list').count(), 0)
    assert.deepEqual(diagnostics.events.map(item => item.kind), ['http', 'console'])
  })
  await journey('disabled', async (page, diagnostics) => {
    const account = { owner: 'reader', approve: false, platform: false, observed_at: history.observed_at,
      next_cursor: null, items: [{ name: 'default', transcripts: false }] }
    await page.route(origin + '/api/v1/auth/current-session?**', route => route.fulfill({ json: account }))
    await page.route(path + '/events?**', route => route.fulfill({ json: history }))
    await page.route(endpoint, route => route.fulfill({ json: envelope }))

    await page.goto(url)
    await page.getByText('Transcript access required').waitFor()

    assert.equal(await download(page).count(), 0)
    assert(await page.locator('.run-patches').getByText(patch.attempt_id).isVisible())
    diagnostics.check()
  })
}

async function checkAttempt() {
  await journey('disabled', async (page, diagnostics) => {
    const panel = page.getByRole('dialog')
    const list = panel.getByRole('region', { name: 'Git patches' })
    let reads = 0
    await page.route(path + '/events?**', route => route.fulfill({ json: stopped }))
    await page.route(endpoint, route => {
      reads++
      return route.fulfill({ json: { ...envelope, items: [patch, unchanged] } })
    })
    await page.setViewportSize({ width: 390, height: 844 })

    await page.goto(url + '#' + patch.attempt_id)
    await list.getByRole('button', { name: 'Download patch' }).waitFor()

    assert(await list.getByText(patch.attempt_id).isVisible())
    assert.equal(await list.getByText(unchanged.attempt_id).count(), 0)
    assert(await panel.evaluate(el => el.scrollWidth <= el.clientWidth))
    await page.keyboard.press('Escape')
    await panel.waitFor({ state: 'detached' })

    assert.equal(reads, 1)
    assert(await page.getByText('No changes').isVisible())
    diagnostics.check()
  })
}

async function checkHistoryCancellation() {
  for (const action of ['Earlier events', 'Reload latest']) {
    await journey('disabled', async (page, diagnostics) => {
      const earlier = action === 'Earlier events'
      const latest = path + '/events?limit=20'
      const target = earlier ? latest + '&cursor=older' : latest
      const first = earlier ? { ...events(run, false), next_cursor: 'older' } : history
      const release = new AbortController()
      await page.route(latest, route => route.fulfill({ json: first }))
      await page.route(path + '/result', route => route.fulfill({ json: saved }))
      await page.route(endpoint, async route => {
        if (!release.signal.aborted) await once(release.signal, 'abort')
        await route.fulfill({ json: envelope })
      })
      await page.clock.install({ time: 1000 })
      await page.clock.pauseAt(5000)
      const requested = page.waitForRequest(endpoint)
      await page.goto(url)
      await page.clock.runFor(10)
      const listing = await requested
      if (earlier) {
        await Promise.all([page.waitForEvent('requestfinished', request => request.url() === latest),
          page.clock.runFor(2500)])
        await page.getByText('Refreshing…').waitFor({ state: 'hidden' })
      } else {
        await page.getByRole('table', { name: 'Feedback report' }).waitFor()
      }
      await page.route(target, route => route.abort('connectionfailed'))

      try {
        const [cancelled, failed] = await Promise.all([
          page.waitForEvent('requestfailed', request => request === listing),
          page.waitForEvent('requestfailed', request => request.url() === target),
          page.getByRole('button', { name: action }).press('Enter'),
        ])
        await page.getByRole('button', { name: 'Retry page' }).waitFor()

        assert.equal(cancelled.failure()?.errorText, 'net::ERR_ABORTED')
        assert.equal(failed.failure()?.errorText, 'net::ERR_CONNECTION_FAILED')
      } finally {
        release.abort()
      }
      assert.equal(await page.locator('.run-patches').count(), 0)
      assert.deepEqual(diagnostics.events.map(item => item.kind).sort(), ['console', 'requestfailed', 'requestfailed'])
    })
  }
}

async function checkCancellation() {
  await journey('disabled', async (page, diagnostics) => {
    const release = new AbortController()
    const first = endpoint + query + '0'
    const result = path + '/result'
    const held = page.waitForRequest(first)
    const aborted = page.waitForEvent('requestfailed', req => req.url() === first)
    let downloads = 0
    page.on('download', () => { downloads++ })
    await page.route(path + '/events?**', route => route.fulfill({ json: { ...history, items: [end, completed] } }))
    await page.route(endpoint, route => route.fulfill({ json: envelope }))
    await page.route(first, async route => {
      if (!release.signal.aborted) await once(release.signal, 'abort')
      await route.fulfill({ json: part(0) })
    })
    await page.route(result, async route => {
      await held
      await route.fulfill({ status: 403, contentType: 'application/json', body: 'private' })
    })
    await page.goto(url)

    try {
      await download(page).press('Enter')
      await page.getByText('Transcript access required').waitFor()
      await aborted
    } finally {
      release.abort()
    }

    assert.equal(downloads, 0)
    assert.equal(await download(page).count(), 0)
    assert.equal((await aborted).failure()?.errorText, 'net::ERR_ABORTED')
    assert.deepEqual(diagnostics.events.map(item => item.kind).sort(), ['console', 'http', 'requestfailed'])
  })
  await journey('disabled', async (page, diagnostics) => {
    const button = download(page)
    const first = endpoint + query + '0'
    const last = endpoint + query + String(pageSize)
    let downloads = 0
    page.on('download', () => { downloads++ })
    await page.route(path + '/events?**', route => route.fulfill({ json: stopped }))
    await page.route(endpoint, route => route.fulfill({ json: envelope }))
    await page.route(first, route => route.fulfill({ json: part(0) }))
    await page.goto(url)
    for (const action of ['recheck', 'navigate', 'token']) {
      await button.waitFor()
      const gate = new AbortController()
      await page.route(last, async route => {
        if (!gate.signal.aborted) await once(gate.signal, 'abort')
        await route.fulfill({ json: part(pageSize) })
      }, { times: 1 })
      const request = page.waitForRequest(last)
      await button.press('Enter')
      await request

      assert.equal(await button.getAttribute('aria-disabled'), 'true')
      try {
        if (action === 'token') {
          await page.evaluate(() => { document.cookie = '__Host-kora_csrf=' + 'c'.repeat(64) + '; Secure; Path=/' })
          gate.abort()
          await page.getByRole('link', { name: 'Sign in with OIDC' }).waitFor()
        } else {
          const aborted = page.waitForEvent('requestfailed', item => item.url() === last)
          if (action === 'recheck') await reload(page)
          else await page.getByRole('button', { name: 'Your session, default' }).click()
          await aborted
        }
      } finally {
        gate.abort()
      }

      assert.equal(downloads, 0)
      if (action === 'navigate') await page.goBack()
    }
    assert(diagnostics.events.every(item => item.kind === 'requestfailed'))
  })
}

async function checkUpdates() {
  await journey('disabled', async (page, diagnostics) => {
    const next = { ...completed, id: failed.id, attempt_id: unchanged.attempt_id, node_path: unchanged.node_path }
    let updated = false
    let reads = 0
    await page.route(path + '/events?**', route => route.fulfill({ json: {
      ...history, items: updated ? [next, completed] : [completed],
    } }))
    await page.route(endpoint, route => {
      reads++
      return route.fulfill({ json: updated ? { ...envelope, items: [patch, unchanged] } : envelope })
    })
    await page.clock.install({ time: 1000 })
    await page.clock.pauseAt(5000)
    await page.goto(url)
    await page.clock.runFor(10)
    await download(page).waitFor()
    const poll = async () => {
      await Promise.all([page.waitForEvent('requestfinished', req => req.url().startsWith(path + '/events?')),
        page.clock.runFor(2500)])
      await page.getByText('Refreshing…').waitFor({ state: 'hidden' })
    }

    await poll()

    assert.equal(reads, 1)
    updated = true

    await poll()
    await page.getByText('No changes').waitFor()

    assert.equal(reads, 2)
    assert.equal(await download(page).count(), 2)
    assert(await page.getByText('Changes', { exact: true }).isVisible())
    diagnostics.check()
  })
  for (const personal of [true, false]) {
    await journey('disabled', async (page, diagnostics) => {
      await page.route(path + '/events?**', route => route.fulfill({ json: history }))
      await page.route(path + '/result', route => route.fulfill({ json: saved }))
      const listing = !personal && page.waitForEvent('requestfinished', req => req.url() === endpoint)

      await page.goto(url)
      await page.getByRole('table', { name: 'Feedback report' }).waitFor()
      if (listing) await listing

      assert.equal(await page.locator('.run-patches').count(), 0)
      diagnostics.check()
    }, personal)
  }
}

export async function checkRunPatches(output: string) {
  await checkDownload(output)
  await checkAttempt()
  await checkAccess()
  await checkHistoryCancellation()
  await checkCancellation()
  await checkUpdates()
}

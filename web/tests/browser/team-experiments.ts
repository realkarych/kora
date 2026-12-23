import assert from 'node:assert/strict'
import { text } from 'node:stream/consumers'
import { checkCleanup, closeOwners, Ownership } from './ownership.ts'
import { contextFor, Diagnostics } from './page.ts'

process.once('SIGTERM', () => { void closeOwners() })
process.once('SIGINT', () => { void closeOwners() })
const { origin, sessions, source, reviewer } = JSON.parse(await text(process.stdin)) as {
  origin: string; sessions: [string, string][]; source: { message: string }; reviewer: string
}
assert.match(origin, /^https:\/\/127\.0\.0\.1:\d+$/u)
const owner = new Ownership()
owner.origin = origin
const diagnostics = new Diagnostics()
try {
  const browser = await owner.startBrowser()
  for (const [index, [session, csrf]] of sessions.entries()) {
    const context = await contextFor(browser, origin, diagnostics)
    await context.addCookies([
      { url: origin, name: '__Host-kora_session', value: session, httpOnly: true, secure: true, sameSite: 'Strict' },
      { url: origin, name: '__Host-kora_csrf', value: csrf, secure: true, sameSite: 'Strict' },
    ])
    await context.route(origin + '/**', async route => {
      const request = route.request()
      assert.equal(new URL(request.url()).origin, origin)
      const headers = await request.allHeaders()
      if (!request.isNavigationRequest()) {
        assert.equal(new URL(request.frame().url()).origin, origin)
        headers['sec-fetch-site'] ??= 'same-origin'
      }
      const response = await fetch(request.url(), {
        method: request.method(), headers, body: request.postData(), redirect: 'error',
      })
      await route.fulfill({ status: response.status, headers: Object.fromEntries(response.headers), body: Buffer.from(await response.arrayBuffer()) })
    })
    const page = await context.newPage()
    await page.goto(origin + '/console/session')
    await page.getByRole('button', { name: 'default', exact: true }).press('Enter')
    await page.getByRole('button', { name: 'support_topic Version 1' }).press('Enter')
    const dialog = page.getByRole('dialog')
    if (index === 0) {
      await page.getByText('Evaluations and decisions').press('Enter')
      await page.getByRole('button', { name: 'Plan experiment' }).press('Enter')
      await dialog.getByLabel('Hypothesis').fill('B improves topic accuracy.')
      await dialog.getByLabel('Designated Inbox reviewer ID').fill(reviewer)
      await dialog.getByLabel(/Ordered synthetic cohort/u).fill(JSON.stringify([source, source]))
      await dialog.getByRole('button', { name: 'Authorize series' }).press('Enter')
      await dialog.getByText('0 of 2 assigned').waitFor()
    } else if (index === 1) {
      await page.getByRole('button', { name: 'Experiments', exact: true }).press('Enter')
      await dialog.getByLabel(/Persistent ticket/u).fill('b'.repeat(32))
      await dialog.getByLabel('Idempotency key').fill('one')
      await dialog.getByLabel('First message').fill(source.message)
      await dialog.getByRole('button', { name: 'Deliver ticket' }).press('Enter')
      await dialog.getByText('1 of 2 assigned').waitFor()
      await dialog.getByRole('button', { name: 'Pause intake' }).press('Enter')
      await dialog.getByRole('button', { name: 'Resume intake' }).waitFor()
    } else {
      await page.getByRole('button', { name: 'Blind labels' }).press('Enter')
      await dialog.getByText(source.message).waitFor()
      assert.doesNotMatch(await dialog.innerText(), /candidate|assigned|recommend|price|baseline/iu)
      await dialog.getByLabel('Topic').selectOption('billing')
      await dialog.getByRole('button', { name: 'Save label' }).press('Enter')
      await dialog.getByRole('button', { name: 'Correct label' }).waitFor()
    }
    await context.close()
  }
  diagnostics.check()
} finally {
  checkCleanup(await owner.close())
}

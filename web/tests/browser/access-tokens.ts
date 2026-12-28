import assert from 'node:assert/strict'
import type { Page } from 'playwright'
import { checkKeyboardFocus } from './page.ts'

export async function accessTokenChecks(page: Page, origin: string) {
  const toggle = page.getByRole('button', { name: 'Access tokens', exact: true })
  const panel = page.getByRole('region', { name: 'Access tokens' })
  const url = origin + '/api/v1/auth/tokens'
  const empty = panel.getByText('No active tokens.', { exact: true })
  const list = panel.getByRole('list', { name: 'Active tokens' })
  const field = panel.getByRole('textbox')
  const viewport = page.viewportSize()
  assert(viewport)
  await page.context().grantPermissions(['clipboard-write'], { origin })
  await toggle.press('Enter')
  await empty.waitFor()

  for (const purpose of ['CLI', 'MCP']) {
    const create = panel.getByRole('button', { name: 'Create ' + purpose + ' token' })
    const secret = panel.getByRole('textbox', { name: 'New ' + purpose + ' token' })
    const [created] = await Promise.all([page.waitForResponse(url), create.press('Enter')])
    await secret.waitFor()

    assert.equal(created.status(), 201)
    assert.equal(created.request().method(), 'POST')
    assert.equal(await created.request().headerValue('origin'), origin)
    assert.equal(await created.request().headerValue('authorization'), null)
    assert(await created.request().headerValue('x-csrf-token'))
    assert.deepEqual(created.request().postDataJSON(), { purpose: purpose.toLowerCase() })
    assert.equal(created.headers()['cache-control'], 'no-store')
    assert(await secret.evaluate(node => node instanceof HTMLTextAreaElement && node.readOnly
      && /^[a-zA-Z0-9_-]{43}$/u.test(node.value) && node.selectionEnd - node.selectionStart === 43))
    await checkKeyboardFocus(secret)
    await panel.getByText(purpose === 'CLI' ? 'KORA_TOKEN' : 'KORA_MCP_TOKEN', { exact: true }).waitFor()
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length))
    assert.equal(page.url(), origin + '/console/session')
    await page.keyboard.press('Tab')
    await checkKeyboardFocus(panel.getByRole('button', { name: 'Copy token' }))
    await page.keyboard.press('Enter')
    await panel.getByText('Copied to clipboard.', { exact: true }).waitFor()

    const [listing] = await Promise.all([
      page.waitForResponse(url),
      purpose === 'CLI' ? panel.getByRole('button', { name: 'Done' }).press('Enter')
        : page.evaluate(() => { window.dispatchEvent(new Event('focus')) }),
    ])
    await list.waitFor()

    assert.equal(listing.status(), 200)
    assert.equal(listing.request().method(), 'GET')
    assert.equal(await listing.request().headerValue('authorization'), null)
    assert.equal(await listing.request().headerValue('referer'), null)
    assert.equal(await field.count(), 0)
    assert.equal(await list.getByRole('listitem').count(), 1)
    assert.equal(await list.locator('time').count(), 2)
    await list.getByText(purpose, { exact: true }).waitFor()
    const id = await list.locator('code').innerText()
    assert.match(id, /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/u)
    const revoke = list.getByRole('button', { name: 'Revoke', exact: true })
    await revoke.press('Enter')
    await checkKeyboardFocus(list.getByRole('button', { name: 'Cancel' }))
    assert.equal(await revoke.count(), 0)
    assert.equal(await list.getByRole('button', { name: 'Confirm revocation' }).count(), 1)
    await page.keyboard.press('Escape')
    await checkKeyboardFocus(revoke)

    for (const width of [1280, 768, 375, 320]) {
      await page.setViewportSize({ width, height: 840 })
      await page.emulateMedia({ colorScheme: purpose === 'CLI' ? 'light' : 'dark' })

      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
      assert(await revoke.evaluate(node => node.getBoundingClientRect().height >= 40))
    }
    await revoke.press('Enter')
    const [removed] = await Promise.all([
      page.waitForResponse(url + '/' + id),
      list.getByRole('button', { name: 'Confirm revocation' }).press('Enter'),
    ])
    await empty.waitFor()

    assert.equal(removed.status(), 204)
    assert.equal(removed.request().method(), 'DELETE')
    assert.equal(await removed.request().headerValue('origin'), origin)
    assert(await removed.request().headerValue('x-csrf-token'))
    assert.equal(await removed.request().headerValue('authorization'), null)
    assert.equal(await list.count(), 0)
    await page.setViewportSize(viewport)
  }

  await panel.getByRole('button', { name: 'Refresh tokens' }).press('Escape')

  await checkKeyboardFocus(toggle)
  assert.equal(await panel.count(), 0)
  await page.emulateMedia({ colorScheme: null })
}

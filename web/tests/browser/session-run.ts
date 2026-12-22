import assert from 'node:assert/strict'
import type { Locator, Page } from 'playwright'

const sample = 'run_00000000000000000000000001'
const grant = (page: Page, name: string) => page.getByRole('row')
  .filter({ has: page.getByRole('rowheader', { name, exact: true }) })
const choice = (page: Page, name: string) => grant(page, name).getByRole('button', { name: 'Open run by ID' })

export async function checkSessionReturn(page: Page, leave: () => Promise<void>) {
  const first = await page.evaluateHandle(() => {
    const state = { busy: false, actions: -1 }
    const observer = new MutationObserver(() => {
      const list = document.querySelector('.access-list')
      if (!list) return
      observer.disconnect()
      state.busy = list.getAttribute('aria-busy') === 'true'
      state.actions = list.querySelectorAll('button').length
    })
    observer.observe(document.body, { childList: true, subtree: true })
    return state
  })

  try {
    await leave()

    assert.deepEqual(await first.jsonValue(), { busy: true, actions: 0 })
  } finally {
    await first.dispose()
  }
}

export async function chooseRun(page: Page, name: string, id: string): Promise<Locator> {
  const button = choice(page, name)
  await button.press('Enter')
  const input = page.getByRole('textbox', { name: `Run ID in ${name}`, exact: true })

  assert.equal(await page.locator('textarea').count(), 1)
  assert.equal(await button.getAttribute('aria-expanded'), 'true')
  assert(await input.evaluate(el => el === document.activeElement))
  assert.equal(await input.inputValue(), '')
  await input.fill(id)
  return input
}

export async function checkSessionEditor(page: Page) {
  const button = choice(page, 'default')
  const input = await chooseRun(page, 'default', sample)
  const form = page.getByRole('form', { name: 'Open run by ID' })
  const alert = form.getByRole('alert')
  assert(await input.evaluate(el => el.matches(':focus-visible') && el.scrollWidth <= el.clientWidth))

  await input.fill(sample + ' ')
  await page.keyboard.press('Enter')

  await alert.getByText(/full run ID/u).waitFor()
  assert.equal(await input.getAttribute('aria-invalid'), 'true')
  assert.equal(await input.getAttribute('aria-describedby'), await alert.getAttribute('id'))
  assert(await form.evaluate(el => el.scrollWidth <= el.clientWidth && document.documentElement.scrollWidth <= innerWidth))
  await page.keyboard.press('Escape')
  assert(await button.evaluate(el => el === document.activeElement))
  assert.equal(await page.locator('textarea').count(), 0)
}

export async function checkChoices(page: Page) {
  const buttons = page.getByRole('button', { name: 'Open run by ID' })
  assert.equal(await buttons.count(), 100)
  assert.equal(await choice(page, 'unlisted').count(), 0)
  await chooseRun(page, 'account_101', sample)
  await chooseRun(page, 'account_100', sample)
  await page.getByRole('button', { name: 'Cancel' }).press('Enter')

  assert(await choice(page, 'account_100').evaluate(el => el === document.activeElement))
  assert.equal(await page.locator('textarea').count(), 0)
  await buttons.evaluateAll(elements => {
    for (const el of elements.slice(0, 12)) (el as HTMLButtonElement).click()
  })
  assert.equal(await page.locator('textarea').count(), 1)
  const last = page.getByRole('textbox', { name: 'Run ID in account_90', exact: true })
  assert.equal(await last.inputValue(), '')
  await last.fill(sample)
}

async function checkAction(button: Locator) {
  await button.scrollIntoViewIfNeeded()

  assert(await button.isEnabled())
  assert(await button.evaluate(el => {
    const box = el.getBoundingClientRect()
    return box.width >= 44 && box.height >= 44 && box.left >= 0 && box.right <= innerWidth
      && el.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2))
  }))
}

export async function checkSessionRow(page: Page) {
  const row = grant(page, 'default')
  const transcripts = row.getByRole('cell').filter({ hasText: 'Yes' })
  const actions = row.getByRole('cell').filter({ has: page.getByRole('button', { name: 'Runs' }) })
  const inbox = actions.getByRole('button', { name: 'Inbox' })
  await inbox.waitFor()
  await page.evaluate(async () => { await document.fonts.ready })

  for (const width of [375, 320]) {
    await page.setViewportSize({ width, height: 900 })

    assert(await page.getByRole('columnheader', { name: 'Transcripts' }).isVisible())
    assert(await transcripts.getByText('Yes', { exact: true }).isVisible())
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
    await checkAction(row.getByRole('button', { name: 'default' }))
    assert.equal(await transcripts.getByRole('button').count(), 0)
    await checkAction(actions.getByRole('button', { name: 'Graphs' }))
    await checkAction(actions.getByRole('button', { name: 'Runs' }))
    await checkAction(inbox)
    await checkAction(choice(page, 'default'))
  }
}

export async function checkShortName(page: Page) {
  const name = page.getByRole('button', { name: 'a', exact: true })

  assert.equal(page.viewportSize()?.width, 375)
  assert.equal(await page.locator('textarea').count(), 0)
  await checkAction(name)
  await checkAction(choice(page, 'a'))
  await chooseRun(page, 'a', sample)
}

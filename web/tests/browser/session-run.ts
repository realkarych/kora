import assert from 'node:assert/strict'
import type { Locator, Page } from 'playwright'

const sample = 'run_00000000000000000000000001'
const choice = (page: Page, name: string) => page.getByRole('row')
  .filter({ has: page.getByRole('rowheader', { name, exact: true }) })
  .getByRole('button', { name: 'Open run by ID' })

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

export async function checkShortName(page: Page) {
  const button = choice(page, 'a')
  const name = page.getByRole('button', { name: 'a', exact: true })
  const largeEnough = (item: Locator) => item.evaluate(el => {
    const box = el.getBoundingClientRect()
    return box.width >= 44 && box.height >= 44 && box.left >= 0 && box.right <= innerWidth
  })

  assert.equal(page.viewportSize()?.width, 375)
  assert.equal(await page.locator('textarea').count(), 0)
  assert(await largeEnough(name))
  assert(await largeEnough(button))
  await chooseRun(page, 'a', sample)
}

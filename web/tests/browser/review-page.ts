import type { Page, Route } from 'playwright'
import type { ReviewPosts } from './review-responses.ts'
import { origin, root } from './run-list.ts'
import { button, history, pagePath, pin, run, topology, url, version } from './topology-fixture.ts'

const reviewUrl = origin + root + 'runs/' + run + '/review'

export async function openReview(page: Page, reply: (route: Route) => Promise<void>) {
  await page.route(pagePath, route => route.fulfill({ json: history }))
  await page.route(version, route => route.fulfill({ json: topology }))
  await page.route(reviewUrl, reply)

  await page.goto(url)
  await page.locator('#map-manual').waitFor()
  await button(page, 'More').press('Enter')
  await button(page, 'Task waits and process review').press('Enter')
}

export async function loadBenchmarkCase(page: Page) {
  await page.getByText('Build a Quality vs Cost benchmark').press('Enter')
  await page.locator('.benchmark-builder input[type="file"]').setInputFiles({
    name: 'case.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify({ case_id: 'case-1', run_id: run, version_id: pin.graph_version_id, reproducible: true })),
  })
  await page.locator('.benchmark-builder select').nth(1).selectOption('1')
}

export async function fillComparison(page: Page) {
  await page.getByText('Compare recorded variants').press('Enter')
  await page.locator('.process-review textarea[name="cases"]').fill('[{"example":"ex-1","candidate_run_id":"' + run + '"}]')
}

export async function fillCaseDraft(page: Page) {
  await page.locator('.process-review input[name="task"]').nth(1).fill('ci-1')
  await page.locator('.process-review input[name="case"]').fill('case-draft')
  await page.locator('.process-review input[name="revision"]').fill('a'.repeat(40))
}

export async function previewBenchmark(page: Page) {
  await button(page, 'Preview benchmark').press('Enter')
  await button(page, 'Check recordings').waitFor()
}

export async function startHeldBenchmark(page: Page, posts: ReviewPosts) {
  await previewBenchmark(page)
  const response = posts.hold('matrix_run')

  await button(page, 'Check recordings').press('Enter')
  await response.started
  return response.release
}

import assert from 'node:assert/strict'
import type { Page } from 'playwright'
import { record, TeamDriver, text } from './team-driver.ts'

const driver = new TeamDriver()

async function decide(page: Page, data: Record<string, unknown>) {
  const queue = text(data.origin) + '/console/api/v1/namespaces/default/inbox/bound'
  const detail = queue + '/' + text(data.id)
  const sha = text(data.sha)
  driver.stage = 'queue'
  const [listing] = await Promise.all([
    page.waitForResponse(queue + '?status=pending'),
    page.getByRole('button', { name: 'Commit reviews' }).press('Enter'),
  ])
  assert.equal(listing.status(), 200)
  assert.equal(listing.headers()['cache-control'], 'no-store')
  driver.stage = 'evidence'
  const [review] = await Promise.all([
    page.waitForResponse(detail),
    page.getByRole('button', { name: /approve_release/u }).press('Enter'),
  ])
  const revision = text(record(await review.json()).revision)
  const commits = page.getByRole('article').locator('dl').filter({
    has: page.getByText('Last observed head', { exact: true }),
  })
  await commits.getByText(sha, { exact: true }).waitFor()
  assert.deepEqual(await commits.locator('dt:visible, dd:visible').allInnerTexts(),
    ['Bound commit', sha, 'Last observed head', 'No observation recorded.'])
  assert.equal(await page.getByRole('region', { name: 'Changed paths' }).innerText(), 'a.txt')
  await page.getByRole('textbox', { name: /Feedback/u }).fill('Checked a.txt')
  driver.stage = 'response'

  const [response] = await Promise.all([
    page.waitForResponse(detail + '/respond'),
    page.getByRole('button', { name: 'Approve commit' }).press('Enter'),
  ])

  assert.equal(response.request().method(), 'POST')
  assert(await response.request().headerValue('x-csrf-token'))
  assert.deepEqual(response.request().postDataJSON(), { revision, decision: 'approve', comments: 'Checked a.txt' })
  if (data.moved) {
    assert.equal(response.status(), 409)
    await page.getByText(/candidate head moved/u).waitFor()
    assert.deepEqual(await commits.locator('dt:visible, dd:visible').allInnerTexts(),
      ['Original bound commit', sha, 'Last observed head', text(data.moved)])
  } else {
    assert.equal(response.status(), 200)
    assert.deepEqual(await response.json(), { id: data.id, status: 'approved', decision: 'approve',
      node_status: 'succeeded', bound_commit_sha: sha, observed_head_sha: sha })
    await page.getByText(/Commit approved/u).waitFor()
  }
  assert.equal(await page.locator('textarea').count(), 0)
  return { revision }
}

await driver.runInbox('fixed', decide)

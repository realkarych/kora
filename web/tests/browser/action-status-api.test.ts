import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as Api from '../../src/api/actionStatus.ts'
import { personalDraft, personalIssue, teamDraft } from './publication-actions.ts'

const { module: { readActions } } = await runnerImport<typeof Api>('./src/api/actionStatus.ts')
const scope = { namespace: 'default', run: 'run_' + '1'.repeat(26), marker: 'a'.repeat(64), expire: () => assert.fail() }

function read(items: unknown[]) {
  const page = { run_id: scope.run, items, observed_at: teamDraft.observed_at, next_cursor: null }
  Object.assign(globalThis, {
    document: { cookie: '__Host-kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('https://127.0.0.1'), fetch: () => Promise.resolve(Response.json(page)) },
  })
  return readActions(scope, { limit: 100, cursors: [] })(new AbortController().signal)
}

await test('run actions retain Team and Personal publications on the same page', async () => {
  const items = [teamDraft, personalDraft, {
    ...personalIssue, notification_status: 'delivered', notification_detail: '📬'.repeat(256),
  }]

  const result = await read(items)

  assert.equal(result.kind, 'ready')
  assert.deepEqual(result.value.items, items)
})

await test('Personal publications allow reused drafts and refusals before a commit or issue exists', async () => {
  const refused = { status: 'refused', publication_status: 'failed', bound_commit_sha: null,
    observed_head_sha: null, confirmed_draft: null, external_id: null, number: null, url: null }
  const receipts = [
    { ...personalDraft, status: 'reconciled', observed_head_sha: 'f'.repeat(40), deduplicated: true,
      publication_status: 'reused', reason: 'already_exists', notification_status: null, notification_detail: null },
    { ...personalDraft, ...refused, reason: 'empty_patch' },
    { ...personalIssue, ...refused, reason: 'label_not_found' },
  ]

  for (const receipt of receipts) {
    const result = await read([receipt])

    assert.equal(result.kind, 'ready')
    assert.deepEqual(result.value.items, [receipt])
  }
})

await test('run actions reject unexpected fields, invalid Personal metadata and inconsistent evidence', async () => {
  const invalid = [
    { ...teamDraft, approval_id: null }, { ...teamDraft, personal_direct: true },
    { ...teamDraft, observed_head_sha: 'f'.repeat(40), deduplicated: true, dedup_key: 'existing', status: 'reconciled' },
    { ...personalDraft, observed_head_sha: 'f'.repeat(40) }, { ...personalDraft, reason: 'label_not_found' },
    ...[{ extra: true }, { action_kind: 'issue' }, { approval_id: undefined }, { personal_direct: 1 },
      { dedup_key: 'bad key' }, { dedup_key: 'a'.repeat(129) }, { deduplicated: true }, { deduplicated: null },
      { dry_run: true }, { dry_run: 0 }, { reason: 'other' }, { reason: 'label_not_found' },
      { publication_status: 'created' }, { notification_status: 'sent' }, { notification_detail: 1 },
      { notification_detail: 'x'.repeat(257) }, { confirmed_draft: true }, { external_id: null },
      { bound_commit_sha: 'a'.repeat(40) }, { number: 19 }, { url: null }, { url: personalDraft.url },
      ...['http://github.com/example/project/issues/18', 'https://github.com/example/project/pull/18',
        'https://github.com@example.org/example/project/issues/18', 'https://github.com/example/../issues/18',
        personalIssue.url + '?query', personalIssue.url + '\n'].map(url => ({ url }))]
      .map(change => ({ ...personalIssue, ...change })),
  ]

  for (const receipt of invalid) {
    const result = await read([receipt])

    assert.equal(result.kind, 'failed', JSON.stringify(receipt))
    assert.equal(result.code, 'CLT003')
  }
})

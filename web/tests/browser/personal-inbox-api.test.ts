import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as Inbox from '../../src/api/personalInbox.ts'

const { module: { externalLink, externalLinkLabel, requestPersonal } } = await runnerImport<typeof Inbox>('./src/api/personalInbox.ts')
const marker = 'b'.repeat(64)
const item: Inbox.PersonalItem = {
  item_id: '1'.repeat(26), run_id: 'run_' + '2'.repeat(26), node_instance_id: 'node_' + '3'.repeat(26),
  step: 'publish', kind: 'github_issue', title: 'Report', summary: 'Ready to review', destination: 'github_issue:project',
  external_url: null, external_id: null, publication_status: 'published', notification_status: 'none',
  notification_detail: null, status: 'unread', created_at: '2026-12-16T09:00:00.123456Z', acknowledged_at: null,
}
const read = { ...item, status: 'read', acknowledged_at: item.created_at } as const

function serve(data: unknown) {
  const requests: string[] = []
  Object.assign(globalThis, {
    document: { cookie: '__Host-kora_csrf=' + marker, querySelector: () => null },
    window: { location: new URL('https://127.0.0.1'), fetch: (url: string) => {
      requests.push(url)
      return Promise.resolve(Response.json(data))
    } },
  })
  return requests
}

await test('external links require an absolute HTTPS URL without embedded credentials', () => {
  const unsafe = [null, '', 'javascript:alert(1)', 'data:text/html,x', 'http://example.org', '//example.org',
    'https:example.org', 'https:///example.org', 'https://bad host', 'https://example.org:99999',
    'https://user:pass@example.org/', 'https://example.org\\other', 'https://example.org\n']
  const safe = 'https://github.com/example/project/issues/1?view=all#details'

  const rejected = unsafe.map(externalLink)
  const accepted = externalLink(safe)

  assert(rejected.every(url => url === null))
  assert.equal(accepted?.href, safe)
})

await test('external link labels include numbers only for canonical GitHub issue and pull URLs', () => {
  const cases = [
    ['https://github.com/example/project/issues/42', 'github_issue', '42', 'Issue #42 · github.com'],
    ['https://github.com/example/project/pull/17', 'github', '17', 'PR #17 · github.com'],
    ['https://github.com/example/project/issues/42', 'github_issue', '43', 'github.com'],
    ['https://github.com/example/.repo/issues/42', 'github_issue', '42', 'github.com'],
    ['https://github.com/example/project/issues/42', 'github', '42', 'github.com'],
    ['https://github.com/example/project/pull/17', 'github', null, 'github.com'],
    ['https://github.com/example/project/issues/42?view=all', 'github_issue', '42', 'github.com'],
    ['https://github.com/example/project/issues/42#issuecomment-5', 'github_issue', '42', 'github.com'],
    ['https://github.com/example/project/pull/17/files', 'github', '17', 'github.com'],
    ['https://github.com/example/project', 'github', '17', 'github.com'],
    ['https://github.com:8443/example/project/issues/42', 'github_issue', '42', 'github.com:8443'],
    ['https://github.com/example/other/../project/issues/42', 'github_issue', '42', 'github.com'],
    ['https://github.com/example/project/issues/0', 'github_issue', '0', 'github.com'],
    ['https://github.com/example/project/issues/2147483648', 'github_issue', '2147483648', 'github.com'],
    ['https://tracker.example/example/project/issues/42', 'github_issue', '42', 'tracker.example'],
    ['https://github.com.evil.test/example/project/pull/17', 'github', '17', 'github.com.evil.test'],
  ] as const

  for (const [external_url, kind, external_id, expected] of cases) {
    const parsed = externalLink(external_url)
    assert(parsed !== null)
    assert.equal(externalLinkLabel(parsed, { external_url, kind, external_id }), expected)
  }
})

await test('the list accepts all real publication and notification statuses', async () => {
  const items: Inbox.PersonalItem[] = [
    { ...item, item_id: '1'.repeat(26), publication_status: 'published', notification_status: 'pending' },
    { ...item, item_id: '2'.repeat(26), publication_status: 'reused', notification_status: 'none' },
    { ...item, item_id: '3'.repeat(26), publication_status: 'reconciled', notification_status: 'delivered' },
  ]
  serve({ items, next_cursor: null })

  const result = await requestPersonal('default', { kind: 'list', status: 'all', position: null }, marker, new AbortController().signal)

  assert.equal(result.kind, 'page')
  assert.deepEqual(result.items, items)
})

await test('the list rejects malformed fields, inconsistent status, duplicate items and invalid cursors', async () => {
  const action = { kind: 'list', status: 'unread', position: 'current' } as const
  const invalid = [
    { items: [item, item] }, { items: [read] }, { next_cursor: 'current' }, { next_cursor: '../other' },
    ...[{ title: '' }, { extra: true }, { item_id: '../other' }, { run_id: 'other' },
      { publication_status: 0 }, { publication_status: 'confirmed' }, { publication_status: 'skipped' },
      { publication_status: 'failed' }, { publication_status: '' },
      { summary: null }, { notification_status: 'sent' }, { external_url: 123 }, { notification_detail: {} },
      { acknowledged_at: item.created_at }, { created_at: 'bad' }, { status: 'other' }]
      .map(fields => ({ items: [{ ...item, ...fields }] })),
  ]

  for (const fields of invalid) {
    serve({ items: [item], next_cursor: null, ...fields })

    const result = await requestPersonal('default', action, marker, new AbortController().signal)

    assert.equal(result.kind, 'problem')
    assert.equal(result.code, 'CLT003')
  }
})

await test('acknowledgement requires the same item, run and node with a confirmed read time', async () => {
  const invalid = [item, { ...read, acknowledged_at: null }, { ...read, item_id: 'other' },
    { ...read, run_id: 'run_' + '4'.repeat(26) }, { ...read, node_instance_id: 'node_' + '5'.repeat(26) }]

  for (const response of invalid) {
    serve(response)

    const result = await requestPersonal('default', { kind: 'ack', item }, marker, new AbortController().signal)

    assert.equal(result.kind, 'problem')
    assert.equal(result.code, 'CLT003')
  }
})

await test('session changes and invalid item paths prevent acknowledgement before dispatch', async () => {
  const requests = serve(read)

  const expired = await requestPersonal('default', { kind: 'ack', item }, 'c'.repeat(64), new AbortController().signal)
  const unsafe = await requestPersonal('default', { kind: 'ack', item: { ...item, item_id: '..' } }, marker, new AbortController().signal)

  assert.equal(expired.kind, 'problem')
  assert.equal(unsafe.kind, 'problem')
  assert.deepEqual(requests, [])
})

import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as Patches from '../../src/api/runPatches.ts'

const { module: { readRunPatches, readPatchFile } } = await runnerImport<typeof Patches>('./src/api/runPatches.ts')
const scope = { namespace: 'default', run: 'run_' + '1'.repeat(26), marker: 'b'.repeat(64), expire: () => assert.fail() }
const path = '/console/api/v1/namespaces/default/runs/' + scope.run + '/patches'
const envelope = { namespace: scope.namespace, run_id: scope.run, chunk: null }
const pageSize = 196608
const attempt = (index: number) => 'att_' + String(index).padStart(26, '0')

function summary(bytes: Buffer): Patches.PatchSummary {
  return { attempt_id: attempt(1), node_path: 'repair@2.edit', size_bytes: bytes.length, empty: !bytes.length,
    availability: 'available', base_rev: 'a'.repeat(40), sha256: createHash('sha256').update(bytes).digest('hex') }
}

const small = summary(Buffer.from('a'))
const empty = summary(Buffer.alloc(0))
const chunk = { offset: 0, data_base64: 'YQ==', next_offset: null }
const file = { ...envelope, items: [small], chunk }

function serve(read: (index: number) => unknown, team = true) {
  const requests: { url: string; init: RequestInit }[] = []
  Object.assign(globalThis, {
    document: { cookie: '__Host-kora_csrf=' + scope.marker, querySelector: () => ({ getAttribute: () => team ? 'oidc' : 'local' }) },
    window: { location: new URL('https://team.example.invalid'), fetch: (url: string, init: RequestInit) => {
      requests.push({ url, init })
      return Promise.resolve(Response.json(read(requests.length - 1)))
    } },
  })
  return requests
}

await test('listing is one same-origin metadata request and accepts up to 512 attempts', async () => {
  const items = Array.from({ length: 512 }, (_, index) => ({ ...small, attempt_id: attempt(index), base_rev: 'b'.repeat(64) }))
  const requests = serve(() => ({ ...envelope, items }))

  const result = await readRunPatches(scope)(new AbortController().signal)

  assert.equal(result.kind, 'ready')
  assert.deepEqual(result.value, items)
  assert.equal(requests.length, 1)
  const [first] = requests
  assert(first)
  assert.equal(first.url, path)
  assert.equal(first.init.method, 'GET')
  assert.equal(first.init.mode, 'same-origin')
  assert.equal(first.init.credentials, 'same-origin')
  assert.equal(first.init.cache, 'no-store')
  assert.equal(first.init.redirect, 'error')
  assert.equal(new Headers(first.init.headers).has('Authorization'), false)
})

await test('invalid, unsorted or unsolicited metadata is discarded in full', async () => {
  const bad = [
    { namespace: 'other' }, { run_id: 'run_' + '2'.repeat(26) }, { chunk }, { extra: true },
    { items: [small, small] }, { items: [{ ...small, attempt_id: attempt(2) }, small] },
    { items: Array.from({ length: 513 }, (_, index) => ({ ...small, attempt_id: attempt(index) })) },
    ...[{ attempt_id: '../file' }, { node_path: '/tmp' }, { availability: 'other' }, { size_bytes: 8388609 },
      { size_bytes: 0 }, { empty: true }, { size_bytes: 0, empty: true }, { sha256: empty.sha256 },
      { base_rev: 'a'.repeat(41) }, { sha256: 'A'.repeat(64) }, { size_bytes: 1.5 }, { extra: 'private' }]
      .map(fields => ({ items: [{ ...small, ...fields }] })),
  ]

  for (const changes of bad) {
    serve(() => ({ ...envelope, items: [small], ...changes }))

    const result = await readRunPatches(scope)(new AbortController().signal)

    assert.equal(result.kind, 'failed')
    assert.equal(result.code, 'CLT003')
  }
})

for (const size of [0, pageSize, pageSize + 1, 8388608]) {
  await test('reads and verifies exactly ' + String(size) + ' bytes', async () => {
    const bytes = Buffer.alloc(size, 0xff)
    const patch = summary(bytes)
    const calls = serve(index => {
      const offset = index * pageSize
      const end = offset + pageSize
      return { ...envelope, items: [patch], chunk: {
        offset, data_base64: bytes.subarray(offset, end).toString('base64'), next_offset: end < size ? end : null,
      } }
    })

    const result = await readPatchFile(scope, patch)(new AbortController().signal)

    assert.equal(result.kind, 'ready')
    assert.equal(result.value.type, 'application/octet-stream')
    assert(bytes.equals(new Uint8Array(await result.value.arrayBuffer())))
    assert.equal(calls.length, Math.max(1, Math.ceil(size / pageSize)))
    calls.forEach(({ url }, index) => { assert.equal(url, path + '?attempt_id=' + patch.attempt_id + '&offset=' + String(index * pageSize)) })
  })
}

await test('refuses malformed encoding, invalid offsets and digest mismatch without returning bytes', async () => {
  const bad = [{ offset: 1 }, { next_offset: pageSize }, { extra: true },
    ...['', 'YQ', 'YQ= ', 'YR==', 'Yg==', 'YWI=', '!!!!', 'private'].map(data_base64 => ({ data_base64 }))]
  for (const changes of bad) {
    serve(() => ({ ...file, chunk: { ...chunk, ...changes } }))

    const result = await readPatchFile(scope, small)(new AbortController().signal)

    assert.equal(result.kind, 'failed')
    assert.equal(result.code, 'CLT003')
    assert(!('value' in result))
    assert(!JSON.stringify(result).includes('private'))
  }
})

await test('every page must match the original run, metadata and exact byte range', async () => {
  const bytes = Buffer.alloc(pageSize + 1, 97)
  const patch = summary(bytes)
  const first = { ...envelope, items: [patch], chunk: {
    offset: 0, data_base64: bytes.subarray(0, pageSize).toString('base64'), next_offset: pageSize,
  } }
  const last = { ...first, chunk: { ...chunk, offset: pageSize } }
  for (const changes of [
    { namespace: 'other' }, { run_id: 'run_' + '2'.repeat(26) }, { items: [] }, { items: [patch, { ...patch, attempt_id: attempt(2) }] },
    { chunk }, { chunk: { ...last.chunk, data_base64: 'Yg==' } },
    ...[{ attempt_id: attempt(2) }, { node_path: 'other' }, { sha256: small.sha256 }, { size_bytes: pageSize + 2 },
      { availability: 'expired' }, { base_rev: 'c'.repeat(40) }].map(change => ({ items: [{ ...patch, ...change }] })),
  ]) {
    const calls = serve(index => index ? { ...last, ...changes } : first)

    const result = await readPatchFile(scope, patch)(new AbortController().signal)

    assert.equal(result.kind, 'failed')
    assert.equal(calls.length, 2)
  }
  for (const changes of [{ data_base64: 'YQ==' }, { next_offset: null }, { next_offset: 0 }, { next_offset: pageSize * 2 }]) {
    const calls = serve(() => ({ ...first, chunk: { ...first.chunk, ...changes } }))

    const result = await readPatchFile(scope, patch)(new AbortController().signal)

    assert.equal(result.kind, 'failed')
    assert.equal(calls.length, 1)
  }
})

await test('personal sessions, unsafe names and unavailable patches cannot issue requests', async () => {
  const signal = new AbortController().signal
  const local = serve(() => file, false)

  await readRunPatches(scope)(signal)
  await readPatchFile(scope, small)(signal)

  assert.equal(local.length, 0)
  const calls = serve(() => file)

  for (const availability of ['restricted', 'expired', 'worker_only'] as const) {
    await readPatchFile(scope, { ...small, availability })(signal)
  }
  await readPatchFile(scope, { ...small, attempt_id: 'att_../../file' })(signal)

  assert.equal(calls.length, 0)
})

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as AttemptTrace from '../../src/api/attemptTrace.ts'

const { module: { readAttemptTrace } } = await runnerImport<typeof AttemptTrace>('./src/api/attemptTrace.ts')
const scope = { namespace: 'default', run: 'run_' + '1'.repeat(26), marker: 'b'.repeat(64), expire: () => assert.fail() }
const header = { namespace: scope.namespace, run_id: scope.run, attempt_id: 'att_' + '2'.repeat(26),
  node_kind: 'agent', node_path: 'triage', attempt_number: 1, subgraph_attempt: 0, status: 'failed',
  error_class: 'artifact_invalid', offset_bytes: 0, truncated: false, next_cursor: 'next' }

function serve(body: unknown) {
  Object.assign(globalThis, {
    document: { cookie: 'kora_csrf=' + scope.marker, querySelector: () => null },
    window: { location: new URL('http://127.0.0.1:8100'), fetch: () => Promise.resolve(Response.json(body)) },
  })
}

for (const content of ['🌲', '']) {
  await test('raw output can continue after a complete ' + (content ? 'nonempty' : 'empty') + ' candidate', async () => {
    const first = { ...header, view: 'raw_output', availability: 'present', candidate_index: 0,
      content_chunk: content, total_bytes: new TextEncoder().encode(content).length, masked: false }
    const next = { ...first, candidate_index: 1, content_chunk: '{}', total_bytes: 2, next_cursor: null }
    const signal = new AbortController().signal
    serve(first)

    const page = await readAttemptTrace(scope, header.attempt_id, { view: 'raw_output' })(signal)
    serve(next)
    const last = await readAttemptTrace(scope, header.attempt_id, { view: 'raw_output', cursor: first.next_cursor })(signal)

    assert.equal(page.kind, 'ready')
    assert.equal(last.kind, 'ready')
    assert.deepEqual(page.value, first)
    assert.deepEqual(last.value, next)
  })
}

await test('a completed prompt cannot continue', async () => {
  serve({ ...header, view: 'prompt', prompt_chunk: 'end', total_bytes: 3,
    request_state: 'prepared', render_profile: 'literal', instruction_digest: null, schema_digest: null,
    harness_wrapper_note: null, resolved_inputs: null, resolved_inputs_truncated: false })

  const result = await readAttemptTrace(scope, header.attempt_id, { view: 'prompt' })(new AbortController().signal)

  assert.equal(result.kind, 'failed')
  assert.equal(result.code, 'CLT003')
})

await test('empty bytes cannot advance within a nonempty candidate', async () => {
  serve({ ...header, view: 'raw_output', availability: 'present', candidate_index: 0,
    content_chunk: '', total_bytes: 3, masked: false })

  const result = await readAttemptTrace(scope, header.attempt_id, { view: 'raw_output' })(new AbortController().signal)

  assert.equal(result.kind, 'failed')
  assert.equal(result.code, 'CLT003')
})

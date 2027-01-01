import assert from 'node:assert/strict'
import { test } from 'node:test'
import { runnerImport } from 'vite'
import type * as Receipts from '../../src/publicationReceipts.ts'

const { module: { mentionOutcome, publicationBadge } } = await runnerImport<typeof Receipts>('./src/publicationReceipts.ts')
const deliveredNote = 'GitHub confirmed the mention comment. Recipient delivery is unknown.'
const failedConfirmedNote = 'GitHub did not confirm the comment. Publication remains confirmed.'

await test('publication badges confirm published, reused and reconciled and distinguish draft vs issue', () => {
  const generic = (['published', 'reused', 'reconciled'] as const).map(status => publicationBadge(status))
  const drafts = (['published', 'reused', 'reconciled', 'skipped', 'failed', 'uncertain'] as const)
    .map(status => publicationBadge(status, 'github'))
  const issues = (['published', 'reused', 'reconciled', 'skipped'] as const)
    .map(status => publicationBadge(status, 'github_issue'))

  assert.deepEqual(generic.map(badge => [badge.shape, badge.icon, badge.label]), [
    ['success', 'ok', 'Published'], ['success', 'ok', 'Reused existing'], ['success', 'ok', 'Reconciled'],
  ])
  assert.deepEqual(drafts.map(badge => [badge.shape, badge.label]), [
    ['success', 'Created draft PR'], ['success', 'Reused existing draft PR'],
    ['success', 'Reconciled draft PR'], ['inactive', 'Skipped existing draft PR'],
    ['failure', 'Publication failed'], ['unknown', 'Publication uncertain'],
  ])
  assert.deepEqual(issues.map(badge => [badge.shape, badge.label]), [
    ['success', 'Created GitHub issue'], ['success', 'Reused existing GitHub issue'],
    ['success', 'Reconciled GitHub issue'], ['inactive', 'Skipped existing GitHub issue'],
  ])
})

await test('mention outcomes keep status authoritative, deduplicate warnings and preserve supplementary detail', () => {
  const none = mentionOutcome('none', null)
  const pending = mentionOutcome('pending', null)
  const requested = mentionOutcome('requested', 'GitHub mention comment requested.')
  const deliveredStandard = mentionOutcome('delivered', deliveredNote)
  const deliveredBlank = mentionOutcome('delivered', '   ')
  const deliveredEmoji = mentionOutcome('delivered', '📬')
  const failedConfirmed = mentionOutcome('failed', failedConfirmedNote, true)
  const failedContradictory = mentionOutcome('failed', failedConfirmedNote, false)

  assert.equal(none, null)
  assert.deepEqual(pending, { shape: 'active', icon: 'queue', label: 'Comment pending', details: [] })
  assert.deepEqual(requested, {
    shape: 'active', icon: 'run', label: 'Comment requested', details: ['GitHub mention comment requested.'],
  })
  assert.deepEqual(deliveredStandard, {
    shape: 'success', icon: 'ok', label: 'Comment confirmed', details: [deliveredNote],
  })
  assert.deepEqual(deliveredBlank, deliveredStandard)
  assert.deepEqual(deliveredEmoji, {
    shape: 'success', icon: 'ok', label: 'Comment confirmed', details: [deliveredNote, '📬'],
  })
  assert.deepEqual(failedConfirmed, {
    shape: 'failure', icon: 'error', label: 'Comment unconfirmed', details: [failedConfirmedNote],
  })
  assert.deepEqual(failedContradictory, {
    shape: 'failure', icon: 'error', label: 'Comment unconfirmed',
    details: ['GitHub did not confirm the mention comment.'],
  })
  for (const outcome of [pending, requested, deliveredStandard, deliveredEmoji, failedConfirmed, failedContradictory]) {
    assert(!/notification delivered/iu.test(outcome.label))
    assert(outcome.details.every(line => !/notification delivered/iu.test(line)))
  }
})

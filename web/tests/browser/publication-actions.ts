import type { Action } from '../../src/api/actionStatus.ts'

export const teamDraft = {
  action_kind: 'github', destination: 'github:project', approval_id: '1'.repeat(26),
  node_instance_id: 'node_' + '1'.repeat(26), step: 'publish', bound_commit_sha: 'a'.repeat(40),
  observed_head_sha: 'a'.repeat(40), artifact_digest: 'b'.repeat(64), intent_digest: 'c'.repeat(64),
  status: 'created', confirmed_draft: true, external_id: '42', number: 17,
  url: 'https://github.com/example/project/pull/17', observed_at: '2026-12-16T09:00:00.123456Z',
} satisfies Action

export const personalDraft = {
  ...teamDraft, approval_id: null, node_instance_id: 'node_' + '2'.repeat(26), step: 'report@2.publish',
  personal_direct: true, dedup_key: 'project:report/2', deduplicated: false, dry_run: false,
  reason: 'draft_created', publication_status: 'published', notification_status: 'none',
} satisfies Action

export const personalIssue = {
  ...personalDraft, action_kind: 'github_issue', destination: 'github_issue:project',
  node_instance_id: 'node_' + '3'.repeat(26), step: 'open_issue', dedup_key: null,
  bound_commit_sha: null, observed_head_sha: null, confirmed_draft: null, reason: null,
  number: 18, url: 'https://github.com/example/project/issues/18',
  notification_status: 'failed',
  notification_detail: 'GitHub did not confirm the comment. Publication remains confirmed.',
} satisfies Action

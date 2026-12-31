import {
  count, identity, pageFields, query, requestInspection, type Page, type Position, type RunScope, type Task,
} from './artifacts'
import { exactMatch, hasExactKeys, instant, isRecord } from './runEvents'

type DraftAction = {
  approval_id: string
  node_instance_id: string
  step: string
  bound_commit_sha: string
  observed_head_sha: string | null
  action_kind: 'draft_change_request'
  status: 'pending_dispatch' | 'created' | 'observed' | 'refused' | 'unknown' | 'reconciled'
  confirmed_draft: boolean | null
  external_id: string | null
  number: number | null
  url: string | null
  reason: string | null
  error_class: string | null
  observed_at: string
}

type Publication = Omit<DraftAction, 'approval_id' | 'bound_commit_sha' | 'action_kind' | 'reason' | 'error_class' | 'status'> & {
  action_kind: 'github' | 'github_issue' | 'gitlab' | 'confluence' | 'telegram'
  status: 'created' | 'reconciled' | 'refused' | 'unknown'
  approval_id: string | null
  bound_commit_sha: string | null
  destination: string
  artifact_digest: string
  intent_digest: string
  dedup_key?: string | null
  deduplicated?: boolean
  dry_run?: false
  personal_direct?: boolean
  reason?: typeof publicationReasons[number] | null
  publication_status?: typeof publicationStatuses[number] | null
  notification_status?: typeof notificationStatuses[number] | null
  notification_detail?: string | null
}

const dryRunEmpty = ['approval_id', 'bound_commit_sha', 'confirmed_draft', 'external_id', 'number', 'url'] as const

type DryRun = Pick<Publication, 'node_instance_id' | 'step' | 'destination' | 'status' | 'intent_digest'>
  & Record<typeof dryRunEmpty[number], null> & {
    action_kind: 'dry_run'
    dry_run: true
    run_id: string
  }

export type Action = DraftAction | Publication | DryRun

export function actionKey(item: Action) {
  return item.action_kind === 'draft_change_request' ? item.approval_id : item.node_instance_id.slice(5)
}

const fields = ['approval_id', 'node_instance_id', 'step', 'bound_commit_sha', 'observed_head_sha', 'action_kind',
  'status', 'confirmed_draft', 'external_id', 'number', 'url', 'reason', 'error_class', 'observed_at']
const reasons = [
  'draft_created', 'draft_observed', 'preexisting_draft', 'reconciled_after_unknown', 'candidate_moved',
  'vcs_ref_missing', 'invalid_head_sha', 'invalid_bound_commit', 'identity_mismatch', 'change_request_not_open',
  'draft_not_confirmed', 'preexisting_not_draft', 'create_not_acknowledged', 'precreate_conflict',
  'create_conflict', 'reconcile_conflict', 'created_base_mismatch', 'created_repository_mismatch',
  'observed_base_mismatch', 'observed_repository_mismatch', 'preexisting_base_mismatch',
  'preexisting_repository_mismatch', 'reconciled_base_mismatch', 'reconciled_repository_mismatch',
  'precreate_unresolved', 'precreate_timeout', 'head_check_timeout', 'create_timeout', 'create_outcome_unknown',
  'vcs_error', 'vcs_remote_unreachable',
] as const
const publicationReasons = [...reasons, 'label_not_found', 'unsupported_live_provider', 'target_not_configured',
  'invalid_publication', 'empty_patch', 'verification_failed', 'already_exists', 'publication_uncertain', 'target_refused'] as const
const publicationStatuses = ['reserved', 'branch_published', 'published', 'reconciled', 'reused', 'skipped',
  'failed', 'uncertain'] as const
const notificationStatuses = ['none', 'pending', 'requested', 'delivered', 'failed'] as const
const publicationFields = [...fields.filter(key => key !== 'reason' && key !== 'error_class'),
  'destination', 'artifact_digest', 'intent_digest']
const optionalFields = ['dedup_key', 'deduplicated', 'dry_run', 'personal_direct', 'reason', 'publication_status',
  'notification_status', 'notification_detail'] satisfies (keyof Publication)[]
const errors = [
  'harness_error', 'command_failed', 'timeout', 'events_exhausted', 'budget_exhausted', 'artifact_invalid',
  'attempt_failed', 'approval_rejected', 'approval_expired', 'candidate_moved', 'wait_expired', 'stalled',
  'provider_limited', 'protected_path_modified', 'secret_leak', 'integrity_error', 'infrastructure',
  'cancelled', 'config_error',
]

function commit(value: unknown) {
  return typeof value === 'string' && exactMatch(/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/u, value)
}

function verifiedLink(url: unknown, number: unknown) {
  if (typeof url !== 'string' || url.length > 256) return false
  const match = /^https:\/\/github\.com\/[\w-]{1,100}\/([\w.-]{1,100})\/pull\/([1-9]\d{0,9})$/u.exec(url)
  return match?.[0] === url && match[1] !== '.' && match[1] !== '..' && Number(match[2]) === number
}

function actionTarget(row: Record<string, unknown>) {
  return identity(row.approval_id, '') && identity(row.node_instance_id, 'node_')
    && typeof row.step === 'string' && exactMatch(/^[!-~]{1,2048}$/u, row.step)
    && commit(row.bound_commit_sha) && (row.observed_head_sha === null || commit(row.observed_head_sha))
    && row.action_kind === 'draft_change_request' && instant(row.observed_at)
}

function actionDiagnostics(row: Record<string, unknown>) {
  return (row.reason === null || reasons.some(reason => reason === row.reason))
    && (row.error_class === null || (typeof row.error_class === 'string' && errors.includes(row.error_class)))
}

function validPublicationLink(row: Record<string, unknown>) {
  const { action_kind: kind, url, number } = row
  if (kind === 'telegram') return url === null
  if (kind === 'github') return verifiedLink(url, number)
  if (typeof url !== 'string' || url.length > 256) return false
  const pattern = kind === 'github_issue'
    ? /^https:\/\/github\.com\/[\w-]{1,100}\/[\w-][\w.-]{0,99}\/issues\/([1-9]\d{0,9})$/u
    : kind === 'gitlab'
      ? /^https:\/\/gitlab\.com\/[\w-]{1,100}\/[\w-][\w.-]{0,99}\/-\/merge_requests\/([1-9]\d{0,9})$/u
      : /^https:\/\/[a-z][a-z0-9-]{0,61}[a-z0-9]\.atlassian\.net\/wiki\/spaces\/[A-Z][A-Z0-9]{0,31}\/pages\/([1-9]\d{0,9})$/u
  const match = pattern.exec(url)
  return match?.[0] === url && Number(match[1]) === number
}

function destination(value: unknown) {
  return typeof value === 'string' && exactMatch(/^[a-z][a-z0-9_]{0,62}:[a-z][a-z0-9_]{0,62}$/u, value)
}

function digest(value: unknown) {
  return typeof value === 'string' && exactMatch(/^[a-f0-9]{64}$/u, value)
}

function validDryRun(row: Record<string, unknown>, run: string): row is DryRun {
  return hasExactKeys(row, ['action_kind', 'dry_run', 'run_id', 'node_instance_id', 'step', 'destination',
    'status', 'intent_digest', ...dryRunEmpty])
    && row.action_kind === 'dry_run' && row.dry_run === true && row.run_id === run
    && identity(row.node_instance_id, 'node_') && typeof row.step === 'string' && exactMatch(/^[!-~]{1,2048}$/u, row.step)
    && destination(row.destination) && digest(row.intent_digest)
    && (row.status === 'created' || row.status === 'reconciled' || row.status === 'unknown' || row.status === 'refused')
    && dryRunEmpty.every(key => row[key] === null)
}

function publicationDetails(row: Record<string, unknown>) {
  const { dedup_key: key, notification_detail: detail, reason } = row
  return (row.personal_direct === undefined || typeof row.personal_direct === 'boolean')
    && (row.dry_run === undefined || row.dry_run === false)
    && (key == null || (typeof key === 'string' && exactMatch(/^\w[\w.:/-]{0,127}$/u, key)))
    && (row.deduplicated === undefined || row.deduplicated === false
      || (row.deduplicated === true && key != null && (row.status === 'created' || row.status === 'reconciled')))
    && (reason == null || publicationReasons.some(value => value === reason))
    && (reason !== 'label_not_found' || (row.action_kind === 'github_issue' && row.status === 'refused'))
    && (row.publication_status == null || publicationStatuses.some(value => value === row.publication_status))
    && (row.notification_status == null || notificationStatuses.some(value => value === row.notification_status))
    && (detail == null || (typeof detail === 'string' && Array.from(detail).length <= 256))
}

function validPublication(row: Record<string, unknown>): row is Publication {
  const kind = row.action_kind
  if (!hasExactKeys(row, [...publicationFields, ...optionalFields.filter(key => Object.hasOwn(row, key))])
    || (kind !== 'github' && kind !== 'github_issue' && kind !== 'gitlab' && kind !== 'confluence' && kind !== 'telegram')
    || !publicationDetails(row)
    || !identity(row.node_instance_id, 'node_') || !instant(row.observed_at)
    || typeof row.step !== 'string' || !exactMatch(/^[!-~]{1,2048}$/u, row.step)
    || !destination(row.destination) || !digest(row.artifact_digest) || !digest(row.intent_digest)) return false
  const personal = row.personal_direct === true
  if (personal ? row.approval_id !== null
    : !(identity(row.approval_id, '') || (kind === 'telegram' && row.approval_id === null))) return false
  const vcs = kind === 'github' || kind === 'gitlab'
  const failedBeforeCommit = personal && row.status === 'refused' && row.publication_status === 'failed'
  if (row.bound_commit_sha === null ? vcs && !failedBeforeCommit : !vcs || !commit(row.bound_commit_sha)) return false
  if (row.status === 'unknown' || row.status === 'refused') {
    return [row.confirmed_draft, row.external_id, row.number, row.url, row.observed_head_sha].every(value => value === null)
  }
  const priorDraft = row.deduplicated === true && personal && kind === 'github' && row.status === 'reconciled'
  return (row.status === 'created' || (kind !== 'telegram' && row.status === 'reconciled'))
    && row.confirmed_draft === (vcs ? true : null)
    && (priorDraft ? commit(row.observed_head_sha) : row.observed_head_sha === row.bound_commit_sha)
    && (vcs || kind === 'github_issue'
      ? typeof row.external_id === 'string' && exactMatch(/^[1-9]\d{0,18}$/u, row.external_id) : row.external_id === null)
    && count(row.number) && row.number > 0 && row.number <= 2147483647 && validPublicationLink(row)
}

function validAction(row: unknown, run: string): row is Action {
  if (!isRecord(row)) return false
  if (row.action_kind === 'dry_run') return validDryRun(row, run)
  if (row.action_kind !== 'draft_change_request') return validPublication(row)
  if (!hasExactKeys(row, fields) || !actionTarget(row) || !actionDiagnostics(row)) return false
  if (row.external_id !== null && (typeof row.external_id !== 'string' || !exactMatch(/^[1-9]\d{0,18}$/u, row.external_id))) return false
  if (row.number !== null && (!count(row.number) || !row.number || row.number > 2147483647)) return false
  switch (row.status) {
    case 'created':
    case 'observed':
    case 'reconciled':
      return row.confirmed_draft === true && row.bound_commit_sha === row.observed_head_sha
        && row.external_id !== null && row.number !== null && row.error_class === null
        && (row.url === null || verifiedLink(row.url, row.number))
    case 'refused':
      return row.confirmed_draft === false && row.reason !== null && row.url === null
    case 'pending_dispatch':
      return [row.confirmed_draft, row.external_id, row.number, row.reason, row.error_class, row.url].every(v => v === null)
    case 'unknown':
      return row.confirmed_draft === null && row.url === null
    default:
      return false
  }
}

export function readActions(scope: RunScope, position: Position, after = ''): Task<Page<Action>> {
  return requestInspection(scope, 'runs/' + scope.run + '/actions?' + query(position), row => {
    if (!isRecord(row) || !hasExactKeys(row, ['run_id', 'items', 'observed_at', 'next_cursor'])
      || row.run_id !== scope.run || !pageFields(row, position)) return null
    const items: Action[] = []
    let previous = after
    for (const item of row.items) {
      if (!validAction(item, scope.run) || actionKey(item) <= previous) return null
      previous = actionKey(item)
      items.push(item)
    }
    return { ...row, items }
  })
}

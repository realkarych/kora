export const inboxPublicationStatuses = ['published', 'reconciled', 'reused'] as const
export type InboxPublicationStatus = typeof inboxPublicationStatuses[number]

export const actionPublicationStatuses = [
  'reserved', 'branch_published', ...inboxPublicationStatuses, 'skipped', 'failed', 'uncertain',
] as const
export type ActionPublicationStatus = typeof actionPublicationStatuses[number]

export const notificationStatuses = ['none', 'pending', 'requested', 'delivered', 'failed'] as const
export type NotificationStatus = typeof notificationStatuses[number]

export type ReceiptShape = 'inactive' | 'active' | 'success' | 'failure' | 'unknown'
export type ReceiptIcon = 'skip' | 'queue' | 'run' | 'ok' | 'error' | 'unknown'
export type ReceiptBadge = { shape: ReceiptShape; icon: ReceiptIcon; label: string }
export type MentionOutcome = ReceiptBadge & { details: string[] }

const confirmedPublications = new Set<ActionPublicationStatus>(inboxPublicationStatuses)

const genericPublicationLabels: Record<ActionPublicationStatus, ReceiptBadge> = {
  reserved: { shape: 'active', icon: 'queue', label: 'Reserved' },
  branch_published: { shape: 'active', icon: 'run', label: 'Branch published' },
  published: { shape: 'success', icon: 'ok', label: 'Published' },
  reconciled: { shape: 'success', icon: 'ok', label: 'Reconciled' },
  reused: { shape: 'success', icon: 'ok', label: 'Reused existing' },
  skipped: { shape: 'inactive', icon: 'skip', label: 'Skipped existing' },
  failed: { shape: 'failure', icon: 'error', label: 'Publication failed' },
  uncertain: { shape: 'unknown', icon: 'unknown', label: 'Publication uncertain' },
}

const mentionBadges: Record<Exclude<NotificationStatus, 'none'>, ReceiptBadge> = {
  pending: { shape: 'active', icon: 'queue', label: 'Comment pending' },
  requested: { shape: 'active', icon: 'run', label: 'Comment requested' },
  delivered: { shape: 'success', icon: 'ok', label: 'Comment confirmed' },
  failed: { shape: 'failure', icon: 'error', label: 'Comment unconfirmed' },
}

const deliveredNote = 'GitHub confirmed the mention comment. Recipient delivery is unknown.'
const failedUnconfirmedNote = 'GitHub did not confirm the mention comment.'
const failedConfirmedNote = 'GitHub did not confirm the comment. Publication remains confirmed.'

export function isConfirmedPublication(status: ActionPublicationStatus | null | undefined): boolean {
  return status != null && confirmedPublications.has(status)
}

export function publicationBadge(status: ActionPublicationStatus, kind?: string): ReceiptBadge {
  const base = genericPublicationLabels[status]
  const noun = kind === 'github' ? 'draft PR' : kind === 'github_issue' ? 'GitHub issue' : null
  if (!noun) return base
  if (status === 'published') return { ...base, label: `Created ${noun}` }
  if (status === 'reused') return { ...base, label: `Reused existing ${noun}` }
  if (status === 'reconciled') return { ...base, label: `Reconciled ${noun}` }
  if (status === 'skipped') return { ...base, label: `Skipped existing ${noun}` }
  return base
}

export function mentionOutcome(
  status: NotificationStatus | null | undefined,
  detail: string | null | undefined,
  confirmedPublication = true,
): MentionOutcome | null {
  if (!status || status === 'none') return null
  const trimmed = confirmedPublication && detail?.trim() ? detail.trim() : null
  if (status === 'delivered') {
    const details = trimmed && trimmed !== deliveredNote ? [deliveredNote, trimmed] : [deliveredNote]
    return { ...mentionBadges.delivered, details }
  }
  if (status === 'failed') {
    if (!confirmedPublication) return { ...mentionBadges.failed, details: [failedUnconfirmedNote] }
    const details = trimmed && trimmed !== failedConfirmedNote && trimmed !== failedUnconfirmedNote
      ? [failedConfirmedNote, trimmed] : [trimmed ?? failedConfirmedNote]
    return { ...mentionBadges.failed, details }
  }
  return { ...mentionBadges[status], details: trimmed ? [trimmed] : [] }
}

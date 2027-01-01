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
export type MentionOutcome = ReceiptBadge & { detail: string | null }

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

const mentionFallbacks: Partial<Record<Exclude<NotificationStatus, 'none'>, string>> = {
  delivered: 'GitHub confirmed the mention comment. Recipient delivery is unknown.',
  failed: 'GitHub did not confirm the mention comment.',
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
): MentionOutcome | null {
  if (!status || status === 'none') return null
  const trimmed = detail?.trim() ? detail : null
  return { ...mentionBadges[status], detail: trimmed ?? mentionFallbacks[status] ?? null }
}

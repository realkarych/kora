import { inboxPublicationStatuses, notificationStatuses, type InboxPublicationStatus, type NotificationStatus } from '../publicationReceipts'
import { cursor, exactMatch, hasExactKeys, instant, isRecord, validRunEventsScope } from './runEvents'
import { RunEventsFailure } from './runEventsBody'
import { consoleRequest } from './runList'

export type Filter = 'all' | 'unread' | 'read'
export type PersonalItem = {
  item_id: string; run_id: string; node_instance_id: string; step: string; kind: string
  title: string; summary: string; destination: string | null; external_url: string | null; external_id: string | null
  publication_status: InboxPublicationStatus; notification_status: NotificationStatus; notification_detail: string | null
  status: 'unread' | 'read'; created_at: string; acknowledged_at: string | null
}
export type Action = { kind: 'list'; status: Filter; position: string | null } | { kind: 'ack'; item: PersonalItem }
export type Page = { kind: 'page'; items: PersonalItem[]; next: string | null }
type Receipt = { kind: 'ack'; item: PersonalItem }

const fields = ['item_id', 'run_id', 'node_instance_id', 'step', 'kind', 'title', 'summary', 'destination',
  'external_url', 'external_id', 'publication_status', 'notification_status', 'notification_detail',
  'status', 'created_at', 'acknowledged_at'] satisfies (keyof PersonalItem)[]

function itemId(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(/^[A-Za-z0-9_-]{1,256}$/u, value)
}

function populated(value: unknown): value is string {
  return typeof value === 'string' && value.trim() !== ''
}

function nullable(value: unknown): value is string | null {
  return value === null || typeof value === 'string'
}

function validItem(ns: string, value: unknown): value is PersonalItem {
  return isRecord(value) && hasExactKeys(value, fields) && itemId(value.item_id)
    && typeof value.run_id === 'string' && validRunEventsScope(ns, value.run_id)
    && populated(value.node_instance_id) && populated(value.step) && populated(value.kind)
    && populated(value.title) && typeof value.summary === 'string' && nullable(value.destination)
    && nullable(value.external_url) && nullable(value.external_id)
    && inboxPublicationStatuses.some(status => status === value.publication_status)
    && notificationStatuses.some(status => status === value.notification_status) && nullable(value.notification_detail)
    && instant(value.created_at) && ((value.status === 'unread' && value.acknowledged_at === null)
      || (value.status === 'read' && instant(value.acknowledged_at)))
}

export function externalLink(value: string | null): URL | null {
  if (!value || !/^https:\/\/[^/\\\s]/iu.test(value) || /[\\\s\p{Cc}]/u.test(value)) return null
  const url = URL.parse(value)
  return url?.protocol === 'https:' && url.hostname && !url.username && !url.password ? url : null
}

export function externalLinkLabel(url: URL, item: Pick<PersonalItem, 'external_id' | 'external_url' | 'kind'>): string {
  if (url.href !== item.external_url) return url.host
  const match = /^https:\/\/github\.com\/[\w-]{1,100}\/[\w-][\w.-]{0,99}\/(issues|pull)\/([1-9]\d{0,9})$/u.exec(url.href)
  if (!match || match[2] !== item.external_id || Number(match[2]) > 2147483647) return url.host
  if (match[1] === 'issues' && item.kind === 'github_issue') return 'Issue #' + item.external_id + ' · ' + url.host
  if (match[1] === 'pull' && item.kind === 'github') return 'PR #' + item.external_id + ' · ' + url.host
  return url.host
}

export function requestPersonal(ns: string, action: Action, marker: string, signal: AbortSignal) {
  return consoleRequest<Page | Receipt>(ns, marker, signal, () => {
    if (action.kind === 'ack') {
      if (!itemId(action.item.item_id) || action.item.status !== 'unread') throw new RunEventsFailure('destination_policy')
      return { path: 'personal-inbox/' + action.item.item_id + '/ack', body: '{}' }
    }
    const { position, status } = action
    if ((position !== null && !cursor(position)) || !['all', 'unread', 'read'].includes(status)) {
      throw new RunEventsFailure('destination_policy')
    }
    const params = new URLSearchParams({ status, limit: '50' })
    if (position) params.set('cursor', position)
    return { path: 'personal-inbox?' + params.toString() }
  }, data => {
    if (action.kind === 'ack') {
      if (!validItem(ns, data) || data.status !== 'read' || data.item_id !== action.item.item_id
        || data.run_id !== action.item.run_id || data.node_instance_id !== action.item.node_instance_id) {
        throw new RunEventsFailure('schema')
      }
      return { kind: 'ack', item: data }
    }
    if (!isRecord(data) || !hasExactKeys(data, ['items', 'next_cursor']) || !Array.isArray(data.items)
      || data.items.length > 50 || !data.items.every((item: unknown): item is PersonalItem =>
        validItem(ns, item) && (action.status === 'all' || item.status === action.status))
      || new Set(data.items.map(item => item.item_id)).size !== data.items.length
      || !(data.next_cursor === null || (cursor(data.next_cursor) && data.next_cursor !== action.position && data.items.length))) {
      throw new RunEventsFailure('schema')
    }
    return { kind: 'page', items: data.items, next: data.next_cursor }
  })
}

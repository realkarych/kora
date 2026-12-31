import { readCurrentSession, type CurrentSessionPage } from './generated/run-events'
import {
  apiFailure, allowedBrowserOrigin, cursor, exactMatch, hasExactKeys, instant, isRecord,
  localFailure, namespacePattern, readResponse, runBudget, type BrowserSession, type Exchange, type ReadFailure,
} from './runEvents'
import { RunEventsFailure } from './runEventsBody'

export type SessionResult =
  | { kind: 'ready'; page: CurrentSessionPage; inbox: string | null; personalInbox: string | null
    continued: boolean; requestId: string | null }
  | ReadFailure

export type InboxKind = 'team' | 'personal' | null

export function inboxFor(access: Extract<SessionResult, { kind: 'ready' }>, namespace: string, transcripts: boolean): InboxKind {
  if (access.inbox === namespace) return transcripts ? 'team' : null
  return access.personalInbox === namespace ? 'personal' : null
}

export function readAuthMode(): 'local' | 'oidc' {
  return document.querySelector('meta[name="kora-auth-mode"]')?.getAttribute('content') === 'oidc'
    ? 'oidc' : 'local'
}

const fields = ['owner', 'approve', 'platform', 'items', 'next_cursor', 'observed_at'] satisfies (keyof CurrentSessionPage)[]

function validSession(value: unknown): value is CurrentSessionPage {
  if (!isRecord(value) || !hasExactKeys(value, fields)) return false
  const { owner, approve, platform, items, next_cursor, observed_at } = value
  return typeof owner === 'string' && exactMatch(/^[!-~]{1,256}$/u, owner)
    && typeof approve === 'boolean' && typeof platform === 'boolean' && instant(observed_at)
    && (next_cursor === null || cursor(next_cursor))
    && Array.isArray(items) && items.length <= 100 && (items.length > 0 || next_cursor === null)
    && items.every((item: unknown) => isRecord(item) && hasExactKeys(item, ['name', 'transcripts'])
      && typeof item.name === 'string' && exactMatch(namespacePattern, item.name)
      && typeof item.transcripts === 'boolean')
}

export async function sessionPage(position: string | null, signal: AbortSignal, session: BrowserSession): Promise<SessionResult> {
  const origin = window.location.origin
  if (!allowedBrowserOrigin(origin) || (position !== null && !cursor(position))) {
    return localFailure(new RunEventsFailure('destination_policy'), null)
  }
  const url = new URL('/api/v1/auth/current-session', origin)
  url.searchParams.set('limit', '100')
  if (position !== null) url.searchParams.set('cursor', position)

  const budget = runBudget(signal)
  const exchange: Exchange = { requestId: null, errorText: null, session: { ...session, signal } }
  try {
    let inbox: string | null = null
    let personalInbox: string | null = null
    const result = await readCurrentSession({
      baseUrl: origin, query: { limit: 100, cursor: position ?? undefined },
      headers: { Accept: 'application/json' },
      credentials: 'same-origin', mode: 'same-origin', redirect: 'error', cache: 'no-store',
      signal: budget.signal, parseAs: 'json', responseStyle: 'fields', throwOnError: false,
      fetch: async (request, init) => {
        if (!(request instanceof Request) || init !== undefined || request.url !== url.href
          || request.method !== 'GET' || request.body !== null || request.headers.has('authorization')
          || request.credentials !== 'same-origin' || request.redirect !== 'error') {
          throw new RunEventsFailure('destination_policy')
        }
        budget.check()
        return readResponse(async () => {
          const wire = await window.fetch(request)
          inbox = wire.headers.get('X-Kora-Inbox')
          personalInbox = wire.headers.get('X-Kora-Personal-Inbox')
          return wire
        }, budget.check, exchange)
      },
    })
    budget.check()
    const status = result.response?.status
    if (status === undefined) return localFailure(result.error, exchange.requestId)
    if (status !== 200) {
      const failure = apiFailure(status, result.error, exchange)
      budget.check()
      return failure
    }
    if (result.error !== undefined) throw new RunEventsFailure('json')
    if (!validSession(result.data)) throw new RunEventsFailure('schema')
    budget.check()
    return { kind: 'ready', page: result.data, inbox, personalInbox, continued: position !== null, requestId: exchange.requestId }
  } catch (error) {
    try {
      budget.check()
    } catch (expired) {
      return localFailure(expired, exchange.requestId)
    }
    return localFailure(error, exchange.requestId)
  } finally {
    budget.release()
  }
}

export function csrfToken(): string | undefined {
  const secure = window.location.protocol === 'https:'
  if (!secure && !allowedBrowserOrigin(window.location.origin)) return undefined
  const prefix = secure ? '__Host-kora_csrf=' : 'kora_csrf='
  const tokens = document.cookie.split(';').map(cookie => cookie.trim())
    .filter(cookie => cookie.startsWith(prefix))
  const token = tokens[0]?.slice(prefix.length)
  return tokens.length === 1 && token?.length === 64 ? token : undefined
}

export function sessionRequest(method: 'GET' | 'POST' | 'DELETE'): RequestInit {
  const mutation = method !== 'GET' && allowedBrowserOrigin(window.location.origin)
  return {
    method, credentials: 'same-origin', mode: 'same-origin', redirect: 'error', cache: 'no-store',
    ...(mutation && { referrerPolicy: 'strict-origin' }),
  }
}

export async function endSession(controller: AbortController, marker: string): Promise<boolean> {
  const token = csrfToken()
  if (!allowedBrowserOrigin(window.location.origin) || token !== marker) return false
  const timer = window.setTimeout(() => { controller.abort() }, 15_000)
  try {
    const response = await window.fetch('/api/v1/auth/session', {
      ...sessionRequest('DELETE'),
      headers: { 'X-CSRF-Token': token },
      signal: controller.signal,
    })
    await response.body?.cancel()
    return response.status === 204 || response.status === 401
  } catch {
    return false
  } finally {
    window.clearTimeout(timer)
  }
}

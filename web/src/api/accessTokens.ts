import { csrfToken, sessionRequest } from './currentSession'
import { allowedBrowserOrigin, exactMatch, hasExactKeys, instant, isRecord, prefixedId, runBudget } from './runEvents'
import { detachRunEventsBody } from './runEventsBody'

type Purpose = 'cli' | 'mcp'
type Token = { token_id: string; purpose: Purpose; expires_at: string }
export type TokenReceipt = Token & { token: string }
export type TokenPage = { items: (Token & { created_at: string })[]; next_cursor: string | null }

export type TokenAction =
  | { method: 'GET'; cursor: string | null }
  | { method: 'POST'; purpose: Purpose }
  | { method: 'DELETE'; id: string }

type Result =
  | { kind: 'list'; page: TokenPage }
  | { kind: 'created'; receipt: TokenReceipt }
  | { kind: 'revoked' | 'expired' | 'denied' | 'conflict' | 'failed' }

function validPage(value: unknown, cursor: string | null): value is TokenPage {
  if (!isRecord(value) || !hasExactKeys(value, ['items', 'next_cursor'])) return false
  const { items, next_cursor } = value
  if (!Array.isArray(items) || items.length > 100) return false
  let previous = cursor
  for (const item of items as unknown[]) {
    if (!isRecord(item) || !hasExactKeys(item, ['token_id', 'purpose', 'created_at', 'expires_at'])
      || !prefixedId(item.token_id) || (previous !== null && item.token_id >= previous)
      || (item.purpose !== 'cli' && item.purpose !== 'mcp')
      || !instant(item.created_at) || !instant(item.expires_at) || item.created_at >= item.expires_at) return false
    previous = item.token_id
  }
  return next_cursor === null || (items.length === 100 && next_cursor === previous)
}

function validReceipt(value: unknown, purpose: Purpose): value is TokenReceipt {
  return isRecord(value) && hasExactKeys(value, ['token_id', 'purpose', 'expires_at', 'token'])
    && prefixedId(value.token_id) && value.purpose === purpose && instant(value.expires_at)
    && typeof value.token === 'string' && exactMatch(/^[A-Za-z0-9_-]{43}$/u, value.token)
}

export async function tokenRequest(action: TokenAction, marker: string, signal: AbortSignal): Promise<Result> {
  const origin = window.location.origin
  if (!allowedBrowserOrigin(origin) || document.querySelector('meta[name="kora-auth-mode"]')?.getAttribute('content') !== 'oidc'
    || (action.method === 'GET' && action.cursor !== null && !prefixedId(action.cursor))
    || (action.method === 'POST' && !['cli', 'mcp'].includes(action.purpose))
    || (action.method === 'DELETE' && !prefixedId(action.id))) return { kind: 'failed' }
  if (marker !== csrfToken()) return { kind: 'expired' }
  const budget = runBudget(signal)
  try {
    const url = new URL('/api/v1/auth/tokens', origin)
    const headers = new Headers({ Accept: 'application/json' })
    if (action.method === 'GET') {
      if (action.cursor !== null) url.searchParams.set('cursor', action.cursor)
    } else {
      headers.set('X-CSRF-Token', marker)
      if (action.method === 'DELETE') url.pathname += '/' + action.id
      else headers.set('Content-Type', 'application/json')
    }
    budget.check()
    const wire = await window.fetch(url, {
      ...sessionRequest(action.method), headers, signal: budget.signal,
      body: action.method === 'POST' ? JSON.stringify({ purpose: action.purpose }) : undefined,
    })
    if (wire.status !== (action.method === 'GET' ? 200 : action.method === 'POST' ? 201 : 204)) {
      void wire.body?.cancel().catch(() => undefined)
      if (wire.status === 401) return { kind: 'expired' }
      if (wire.status === 403) return { kind: 'denied' }
      if (wire.status === 409) return { kind: 'conflict' }
      return { kind: 'failed' }
    }
    if (action.method === 'DELETE') return { kind: 'revoked' }
    const { response } = await detachRunEventsBody(wire, budget.check, action.method === 'POST', 32768)
    const value: unknown = await response.json()
    budget.check()
    if (action.method === 'GET' && validPage(value, action.cursor)) return { kind: 'list', page: value }
    if (action.method === 'POST' && validReceipt(value, action.purpose)) return { kind: 'created', receipt: value }
    return { kind: 'failed' }
  } catch {
    return { kind: 'failed' }
  } finally {
    budget.release()
  }
}

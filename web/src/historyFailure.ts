import type { ReadFailure } from './api/runEvents'

type LocalFailure = Extract<ReadFailure, { kind: 'client-error' }>
type ApiFailure = Extract<ReadFailure, { kind: 'api-error' }>

export const localMessages = {
  CLT001: 'The API connection could not be established.',
  CLT002: 'The API request deadline expired.',
  CLT003: 'The API response was invalid.',
  CLT004: 'The API response stream ended unexpectedly.',
}

function refusal(code: string): string {
  switch (code) {
    case 'API001': return 'Run not found.'
    case 'API003': return 'The event selection is invalid. Reload the latest events.'
    case 'API005': return 'You don’t have access to this run’s events.'
    case 'API011': return 'Required service is unavailable.'
    default: return 'The API refused this event page.'
  }
}

export function historyFailure(failure: LocalFailure | ApiFailure | { kind: 'denied'; requestId: string | null }, cursor: string | null = null) {
  const { requestId } = failure
  if (failure.kind === 'denied') {
    return { kind: 'failed' as const, code: 'HTTP 403', message: refusal('API005'), outcome: null,
      requestId, errorRequestId: null, retry: false, reload: false }
  }
  if (failure.kind === 'client-error') {
    const retry = failure.reason === 'connection' || failure.reason === 'deadline' || failure.reason === 'stream'
    return {
      kind: 'failed' as const,
      code: failure.code,
      message: retry ? null : localMessages[failure.code],
      latest: cursor === null,
      outcome: failure.reason === 'destination_policy' ? 'Request not sent.' : null,
      requestId,
      errorRequestId: null,
      retry,
      reload: true,
    }
  }

  const { code, retryable } = failure.error.error
  const reload = code !== 'API001' && code !== 'API005'
  return {
    kind: 'failed' as const,
    code,
    message: refusal(code),
    outcome: null,
    requestId,
    errorRequestId: failure.errorRequestId !== requestId ? failure.errorRequestId : null,
    retry: reload && code !== 'API003' && retryable,
    reload,
  }
}

import type { ReadFailure } from './api/runEvents'

type LocalFailure = Extract<ReadFailure, { kind: 'client-error' }>
type ApiFailure = Extract<ReadFailure, { kind: 'api-error' }>

export const localMessages = {
  CLT001: 'The API connection could not be established.',
  CLT002: 'The API request deadline expired.',
  CLT003: 'The API response was invalid.',
  CLT004: 'The API response stream ended unexpectedly.',
}

export function delivery(failure: LocalFailure): string {
  return failure.reason === 'destination_policy' ? 'Request not sent.' : 'Delivery unknown.'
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

export function historyFailure(failure: LocalFailure | ApiFailure) {
  const { requestId } = failure
  if (failure.kind === 'client-error') {
    return {
      kind: 'failed' as const,
      code: failure.code,
      message: localMessages[failure.code],
      outcome: delivery(failure),
      requestId,
      errorRequestId: null,
      retry: failure.reason === 'connection' || failure.reason === 'deadline' || failure.reason === 'stream',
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

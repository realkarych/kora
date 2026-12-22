import { answer, facts, proof, type Answer, type Proof, type QuoteFacts } from './quoteEvidence'
import { csrfToken, sessionRequest } from './currentSession'
import { apiFailure, allowedBrowserOrigin, exactMatch, hasExactKeys, instant, isRecord, localFailure, namespacePattern,
  readResponse, runBudget, validJsonUnicode, validRunEventsScope, type ReadFailure } from './runEvents'
import { RunEventsFailure } from './runEventsBody'
import { localMessages } from '../historyFailure'
import { validResult, type RunResult } from './runResult'

const digests = ['result_digest', 'session_digest', 'schema_digest', 'graph_digest', 'source_digest', 'cost_digest'] as const
const ids = ['id', 'attempt_id', 'result_id', 'session_id'] as const
const names = ['agent', 'graph', 'step'] as const
type Item = Record<typeof digests[number] | typeof ids[number] | typeof names[number], string> & {
  run_id: string; graph_version_id: string; question: string; deadline: string
} & ({ version: 1; proof?: never } | { version: 3; proof: Proof })
type Cost = { usd_estimate: string | null; pricing_status: string; completeness: string }
export type Review = { kind: 'review'; item: Item; revision: string; result: RunResult; cost: Cost; json: string
  checked?: { output: Answer; evidence: QuoteFacts } }
export type View = Review | { kind: 'page'; items: Item[]; next: string | null }
  | { kind: 'finished'; status: 'succeeded' | 'failed' }
  | { kind: 'error'; message: string; code?: string; requestId?: string | null; errorRequestId?: string | null; run?: string }
  | { kind: 'expired' }
export type Action = { kind: 'list'; cursor?: string } | { kind: 'read'; id: string }
  | { kind: 'submit'; id: string; run: string; revision: string; decision: 'approve' | 'reject'; comments: string }

function key(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(/^[0-7][0-9A-HJKMNP-TV-Z]{25}$/u, value)
}

function digest(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(/^[0-9a-f]{64}$/u, value)
}

function item(ns: string, value: unknown): value is Item {
  return isRecord(value) && (value.version === 1 || (value.version === 3 && proof(value.proof)
    && value.graph === 'support_topic' && value.agent === 'classify' && value.step === 'review')) && hasExactKeys(value,
    ['version', 'question', 'deadline', 'run_id', 'graph_version_id', ...digests, ...ids, ...names, ...(value.version === 3 ? ['proof'] : [])])
    && ids.every(id => key(value[id])) && digests.every(field => digest(value[field]))
    && names.every(field => typeof value[field] === 'string' && exactMatch(namespacePattern, value[field]))
    && typeof value.question === 'string' && value.question.trim() !== '' && Array.from(value.question).length <= 512
    && typeof value.run_id === 'string' && validRunEventsScope(ns, value.run_id)
    && typeof value.graph_version_id === 'string' && value.graph_version_id.startsWith('gv_') && key(value.graph_version_id.slice(3))
    && instant(value.deadline)
}

function cost(value: unknown): value is Cost {
  return isRecord(value) && value.version === 1 && typeof value.pricing_status === 'string'
    && ['estimated', 'partially_priced', 'not_billable', 'unpriced'].includes(value.pricing_status)
    && typeof value.completeness === 'string' && ['complete', 'partial', 'unavailable'].includes(value.completeness)
    && (value.usd_estimate === null || (typeof value.usd_estimate === 'string' && exactMatch(/^\d+(?:\.\d+)?$/u, value.usd_estimate)))
    && (value.pricing_status === 'estimated') === (value.usd_estimate !== null)
}

function decode(ns: string, action: Action, text: string): View {
  let raw = text.length > 65536
  const data: unknown = JSON.parse(text, (_, value: unknown): unknown => {
    if (typeof value === 'number' && !Number.isSafeInteger(value)) raw = true
    return value
  })
  if (isRecord(data) && validJsonUnicode(data)) {
    if (action.kind === 'list' && Array.isArray(data.items) && data.items.length <= 25
      && data.items.every((entry: unknown): entry is Item => item(ns, entry))
      && (data.next_cursor === null || (key(data.next_cursor) && data.next_cursor !== action.cursor))) {
      return { kind: 'page', items: data.items, next: data.next_cursor }
    }
    if (action.kind === 'read' && item(ns, data.item) && data.item.id === action.id && digest(data.revision)
      && validResult(data.result, data.item.run_id, data.item.graph_version_id)
      && data.result.attempt_id === 'att_' + data.item.attempt_id && data.result.node_path === data.item.agent && cost(data.cost)) {
      let checked: Review['checked']
      if (data.item.version === 3) {
        if (!answer(data.result.output) || !facts(data.evidence, data.result.output, data.item.proof)) throw new Error('Invalid quote evidence')
        checked = { output: data.result.output, evidence: data.evidence }
      } else if ('evidence' in data) throw new Error('Unexpected quote evidence')
      return { kind: 'review', checked, item: data.item, revision: data.revision, result: data.result, cost: data.cost,
        json: raw ? text : JSON.stringify(data.result.output, null, 2) }
    }
    if (action.kind === 'submit' && data.id === action.id && data.decision === action.decision) {
      const status = action.decision === 'approve' ? 'succeeded' : 'failed'
      if (data.run_status === status) return { kind: 'finished', status }
    }
  }
  throw new Error('Invalid Inbox response')
}

function problem(action: Action, status: number | undefined, failure: ReadFailure): View {
  if (status === 401 || failure.kind === 'cancelled') return { kind: 'expired' }
  const code = failure.kind === 'api-error' ? failure.error.error.code : failure.code
  const { requestId } = failure
  const errorRequestId = failure.kind === 'api-error' ? failure.errorRequestId : null
  const unknown = 'Could not confirm the decision. Check the run before trying again.'
  let message: string
  if (status === 403) {
    message = 'Inbox requires Viewer, transcript and approval access in this namespace.'
    if (action.kind === 'submit') message += ' ' + unknown
  } else if (code === 'API006') {
    message = 'This question has changed, expired or already been answered. Reopen the Inbox to check the evidence.'
  } else if (code === 'API003') {
    message = 'The Inbox request was invalid. Reopen the question and check your input.'
  } else if (action.kind === 'submit') {
    return { kind: 'error', message: unknown, code, requestId, errorRequestId, run: action.run }
  } else if (code === 'API001') {
    message = 'The question or its evidence is missing. Reopen the Inbox to check pending questions.'
  } else if (code === 'API002') {
    message = 'The Inbox response exceeded the read limit. Ask an operator to check the evidence.'
  } else if (code === 'API011') {
    message = 'The Inbox service is unavailable. Try again later.'
  } else {
    message = failure.kind === 'client-error' ? localMessages[failure.code] + ' Try again.' : 'Could not load the Inbox. Try again.'
  }
  return { kind: 'error', message, code, requestId, errorRequestId }
}

export async function request(ns: string, action: Action, marker: string, signal: AbortSignal): Promise<View> {
  const budget = runBudget(signal, 15000)
  const origin = window.location.origin
  const exchange: Parameters<typeof readResponse>[2] = { requestId: null, errorText: null }
  let status: number | undefined
  try {
    if (csrfToken() !== marker) return { kind: 'expired' }
    if (!allowedBrowserOrigin(origin) || !exactMatch(namespacePattern, ns)
      || (action.kind === 'list' ? action.cursor !== undefined && !key(action.cursor) : !key(action.id))) {
      throw new RunEventsFailure('destination_policy')
    }
    const path = action.kind === 'list' ? (action.cursor ? '?cursor=' + action.cursor : '')
      : '/' + action.id + (action.kind === 'submit' ? '/respond' : '')
    const headers = new Headers({ Accept: 'application/json' })
    const submit = action.kind === 'submit'
    if (submit) {
      headers.set('Content-Type', 'application/json')
      headers.set('X-CSRF-Token', marker)
    }
    const response = await readResponse(() => window.fetch(`/console/api/v1/namespaces/${ns}/inbox${path}`, {
      ...sessionRequest(submit ? 'POST' : 'GET'), headers, signal: budget.signal,
      body: submit ? JSON.stringify({ revision: action.revision, decision: action.decision, comments: action.comments }) : undefined,
    }).then(wire => {
      status = wire.status
      return wire
    }), budget.check, exchange, marker, false, 2 * 1024 * 1024)
    const text = await response.text()
    budget.check()
    if (response.ok) return decode(ns, action, text)
    return problem(action, status, apiFailure(response.status, JSON.parse(text), exchange, marker))
  } catch (error) {
    let cause = error
    try {
      budget.check()
    } catch (expired) {
      cause = expired
    }
    return problem(action, status, localFailure(cause, exchange.requestId))
  } finally {
    budget.release()
  }
}

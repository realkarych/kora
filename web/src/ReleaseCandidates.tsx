import { useLayoutEffect, useRef, useState } from 'react'
import { csrfToken, sessionRequest } from './api/currentSession'
import { allowedBrowserOrigin, exactMatch, hasExactKeys, instant, isRecord, namespacePattern, readResponse, runBudget } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'

type Props = { namespace: string; graph: string; version: string; marker: string; expire: () => void; unconfirmed: () => void }
type Trial = { candidate_id: string; author_id: string; created_at: string; number: number; registered_revision: number; deployment_digest: string }
type Status = {
  graph_id: string; namespace_id: string
  mode: 'unprotected' | 'locked' | 'protected'; can_stage: boolean; decision_maker: boolean; revision: number; default_version: string
  suite_digest: string | null; rules_digest: string | null; candidates: Trial[]
}

const id = /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/u
const digest = /^[a-f0-9]{64}$/u

const trialKeys = ['candidate_id', 'graph', 'number', 'registered_revision', 'author_id', 'created_at', 'ir_digest',
  'execution_contract_digest', 'deployment_digest', 'source_digest']
const statusKeys = ['namespace_id', 'graph_id', 'graph', 'default_version', 'revision', 'mode', 'suite_digest',
  'rules_digest', 'can_stage', 'decision_maker', 'candidates']

function integer(value: unknown, minimum = 1): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= minimum && value <= 2147483647
}

function hash(value: unknown): value is string {
  return typeof value === 'string' && exactMatch(digest, value)
}

function trial(value: unknown, graph: string, revision: number): value is Trial {
  return isRecord(value) && hasExactKeys(value, trialKeys) && value.graph === graph
    && typeof value.candidate_id === 'string' && value.candidate_id.startsWith('rc_') && exactMatch(id, value.candidate_id.slice(3))
    && typeof value.author_id === 'string' && exactMatch(id, value.author_id)
    && integer(value.number) && integer(value.registered_revision) && value.registered_revision <= revision
    && instant(value.created_at) && hash(value.deployment_digest) && hash(value.ir_digest)
    && hash(value.execution_contract_digest) && (value.source_digest === null || hash(value.source_digest))
}

function valid(value: unknown, graph: string): value is Status {
  if (!isRecord(value) || !hasExactKeys(value, statusKeys) || value.graph !== graph
    || typeof value.can_stage !== 'boolean' || typeof value.decision_maker !== 'boolean'
    || typeof value.graph_id !== 'string' || !exactMatch(id, value.graph_id)
    || typeof value.namespace_id !== 'string' || !exactMatch(id, value.namespace_id)
    || typeof value.default_version !== 'string' || !value.default_version.startsWith('gv_') || !exactMatch(id, value.default_version.slice(3))
    || !integer(value.revision, value.mode === 'unprotected' ? 0 : 1)
    || (value.mode !== 'protected' && value.mode !== 'unprotected' && value.mode !== 'locked')
    || (value.can_stage && value.mode !== 'protected') || (value.decision_maker && !value.can_stage)
    || ![value.suite_digest, value.rules_digest].every(item => value.mode === 'unprotected' ? item === null : hash(item))
    || !Array.isArray(value.candidates) || value.candidates.length > 32) return false
  const seen = new Set<string>()
  let previous = Infinity
  for (const row of value.candidates) {
    if (!trial(row, graph, value.revision) || row.number >= previous || seen.has(row.candidate_id)) return false
    seen.add(row.candidate_id)
    previous = row.number
  }
  return true
}

export default function ReleaseCandidates({ namespace, graph, version, marker, expire, unconfirmed }: Props) {
  const [status, setStatus] = useState<Status>()
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const request = useRef<AbortController | null>(null)
  const draft = useRef<HTMLTextAreaElement>(null)
  const submitting = useRef(false)
  useLayoutEffect(() => () => {
    if (submitting.current) unconfirmed()
    request.current?.abort()
  }, [unconfirmed])

  async function load(ir?: string) {
    if (request.current) return
    if (csrfToken() !== marker) { expire(); return }
    if (draft.current) draft.current.value = ''
    const owner = new AbortController()
    request.current = owner
    const budget = runBudget(owner.signal, 15000)
    setBusy(true)
    setMessage('')
    let receipt = ''
    try {
      if (!allowedBrowserOrigin(location.origin) || !exactMatch(namespacePattern, namespace) || !exactMatch(namespacePattern, graph)) {
        throw new Error()
      }
      const path = `/console/api/v1/namespaces/${namespace}/graphs/${graph}/candidates`
      async function exchange(body?: string) {
        budget.check()
        if (csrfToken() !== marker) throw new Error()
        const headers = new Headers({ Accept: 'application/json' })
        if (body) {
          headers.set('Content-Type', 'application/json')
          headers.set('X-CSRF-Token', marker)
        }
        const response = await readResponse(() => window.fetch(path, {
          ...sessionRequest(body ? 'POST' : 'GET'), headers, signal: budget.signal, body,
        }), budget.check, { requestId: null, errorText: null, session: { marker, expire, signal: owner.signal } }, marker, false, 65536)
        const value: unknown = await response.json()
        budget.check()
        if (csrfToken() !== marker) throw new Error()
        return { response, value }
      }

      async function readStatus() {
        const current = await exchange()
        if (!current.response.ok || !valid(current.value, graph)
          || current.value.suite_digest === marker || current.value.rules_digest === marker
          || current.value.candidates.some(item => item.deployment_digest === marker)) throw new Error()
        return current.value
      }

      if (ir !== undefined && status?.can_stage) {
        const body = `{"graph":"${graph}","expected_revision":${String(status.revision)},"resources":[],"ir":${ir}}`
        if (new TextEncoder().encode(body).length > 131072) {
          setMessage('The complete request must fit in 128 KiB.')
          return
        }
        if (!boundedJsonStructure(ir) || !isRecord(JSON.parse(ir))) {
          setMessage('Paste a compiled JSON object.')
          return
        }
        const current = await readStatus()
        if (!current.can_stage || current.mode !== 'protected' || current.default_version !== version
          || current.revision !== status.revision || current.graph_id !== status.graph_id || current.namespace_id !== status.namespace_id) {
          setStatus(current)
          setMessage('Access or protection changed. Check the current release before staging.')
          return
        }
        submitting.current = true
        const { response, value } = await exchange(body)
        if (response.status >= 500) throw new Error()
        if (!response.ok) {
          submitting.current = false
          setStatus(undefined)
          setMessage(response.status === 422 ? 'Check the compiled graph. Only a prompt change is allowed.'
            : 'Could not stage the candidate. Refresh to check protection and access.')
          return
        }
        if (!trial(value, graph, status.revision)) throw new Error()
        submitting.current = false
        receipt = 'Registered for trial only · ' + value.candidate_id
      }
      setStatus(await readStatus())
      setMessage(receipt)
    } catch {
      if (!owner.signal.aborted) {
        setStatus(undefined)
        if (submitting.current) unconfirmed()
        else setMessage(receipt || 'Check the compiled JSON and access, then refresh candidates.')
      }
    } finally {
      submitting.current = false
      budget.release()
      request.current = null
      setBusy(false)
    }
  }

  return <details data-disclosure="candidates" className="release-trials" onToggle={event => {
    if (event.currentTarget.open) void load()
    else {
      if (submitting.current) unconfirmed()
      request.current?.abort()
      setStatus(undefined)
    }
  }}>
    <summary>Release candidates</summary>
    <div aria-live="polite">{busy ? 'Checking candidates…' : message}</div>
    {status && <>
      <strong>{status.mode === 'unprotected' ? 'Unprotected' : status.mode === 'locked' ? 'Protection locked' : 'Protected'}
        {' · Revision '}{status.revision}</strong>
      <dl><dt>Namespace ID</dt><dd><code>{status.namespace_id}</code></dd>
        <dt>Graph ID</dt><dd><code>{status.graph_id}</code></dd></dl>
      {status.decision_maker && <p>You are a named decision maker. Registration is for trial only.</p>}
      {status.mode === 'locked' && <p>Ask the installation owner to check the protection settings.</p>}
      {status.default_version !== version && <p>Viewing a different release. Open the default to stage a candidate.</p>}
      {status.suite_digest && <dl><dt>Suite</dt><dd><code>{status.suite_digest}</code></dd>
        <dt>Rules</dt><dd><code>{status.rules_digest}</code></dd></dl>}
      {status.mode === 'protected' && status.can_stage && status.default_version === version && <div>
        <label>Compiled graph JSON<textarea ref={draft} rows={5} required autoComplete="off" spellCheck={false}
          maxLength={131072} disabled={busy} onPaste={event => {
            const field = event.currentTarget
            if (event.clipboardData.getData('text').length + field.value.length - field.selectionEnd + field.selectionStart > field.maxLength) {
              event.preventDefault()
              field.value = ''
              setMessage('The complete request must fit in 128 KiB.')
            }
          }} /></label>
        <small>Paste the compiled graph here. Rechecking access clears the draft.</small>
        <button type="button" disabled={busy} onClick={() => {
          if (draft.current?.reportValidity()) void load(draft.current.value)
        }}>Stage for trial</button>
      </div>}
      {status.candidates.length > 0 && <p>Recent trials stay separate from published versions.</p>}
      {status.candidates.map(row => <div key={row.candidate_id}>
        <strong>Trial {row.number}</strong> · Revision {row.registered_revision} · <time dateTime={row.created_at}>{new Date(row.created_at).toLocaleString()}</time>
        <code>{row.candidate_id}</code>
        Author <code>{row.author_id}</code>
        Deployment digest <code>{row.deployment_digest}</code>
      </div>)}
    </>}
    <button type="button" disabled={busy} onClick={() => { void load() }}>Refresh candidates</button>
  </details>
}

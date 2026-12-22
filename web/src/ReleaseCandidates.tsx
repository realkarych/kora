import { useLayoutEffect, useRef, useState } from 'react'
import { csrfToken, sessionRequest } from './api/currentSession'
import { allowedBrowserOrigin, exactMatch, instant, isRecord, namespacePattern, readResponse, runBudget } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'

type Props = { namespace: string; graph: string; version: string; marker: string; expire: () => void }
type Trial = { candidate_id: string; author_id: string; created_at: string; number: number; registered_revision: number; deployment_digest: string }
type Status = {
  graph_id: string; namespace_id: string
  mode: 'unprotected' | 'locked' | 'protected'; can_stage: boolean; decision_maker: boolean; revision: number; default_version: string
  suite_digest: string | null; rules_digest: string | null; candidates: Trial[]
}

const id = /^[0-7][0-9A-HJKMNP-TV-Z]{25}$/u
const digest = /^[a-f0-9]{64}$/u

function trial(value: unknown, graph: string): value is Trial {
  return isRecord(value) && value.graph === graph && typeof value.candidate_id === 'string'
    && value.candidate_id.startsWith('rc_') && exactMatch(id, value.candidate_id.slice(3))
    && typeof value.author_id === 'string' && exactMatch(id, value.author_id)
    && typeof value.number === 'number' && Number.isSafeInteger(value.number) && value.number > 0
    && typeof value.registered_revision === 'number' && Number.isSafeInteger(value.registered_revision) && value.registered_revision > 0
    && instant(value.created_at) && typeof value.deployment_digest === 'string' && exactMatch(digest, value.deployment_digest)
}

function valid(value: unknown, graph: string): value is Status {
  return isRecord(value) && value.graph === graph && typeof value.can_stage === 'boolean' && typeof value.decision_maker === 'boolean'
    && typeof value.graph_id === 'string' && exactMatch(id, value.graph_id)
    && typeof value.namespace_id === 'string' && exactMatch(id, value.namespace_id)
    && typeof value.default_version === 'string' && value.default_version.startsWith('gv_') && exactMatch(id, value.default_version.slice(3))
    && typeof value.revision === 'number' && Number.isSafeInteger(value.revision) && value.revision >= 0
    && (value.mode === 'protected' || value.mode === 'unprotected' || value.mode === 'locked')
    && [value.suite_digest, value.rules_digest].every(item => value.mode === 'unprotected'
      ? item === null : typeof item === 'string' && exactMatch(digest, item))
    && Array.isArray(value.candidates) && value.candidates.length <= 32
    && value.candidates.every((item: unknown) => trial(item, graph))
}

export default function ReleaseCandidates({ namespace, graph, version, marker, expire }: Props) {
  const [status, setStatus] = useState<Status>()
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const request = useRef<AbortController | null>(null)
  const draft = useRef<HTMLTextAreaElement>(null)
  useLayoutEffect(() => () => { request.current?.abort() }, [])

  async function load(ir?: string) {
    if (request.current) return
    if (csrfToken() !== marker) { expire(); return }
    if (draft.current) draft.current.value = ''
    const owner = new AbortController()
    request.current = owner
    const budget = runBudget(owner.signal, 15000)
    setBusy(true)
    setMessage('')
    let submitted = false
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

      let receipt = ''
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
        submitted = true
        const { response, value } = await exchange(body)
        if (!response.ok) {
          setStatus(undefined)
          setMessage(response.status === 422 ? 'Check the compiled graph. Only a prompt change is allowed.'
            : 'Could not stage the candidate. Refresh to check protection and access.')
          return
        }
        if (!trial(value, graph)) throw new Error()
        receipt = 'Registered for trial only · ' + value.candidate_id
      }
      setStatus(await readStatus())
      setMessage(receipt)
    } catch {
      if (!owner.signal.aborted) {
        setStatus(undefined)
        setMessage(submitted ? 'Registration unconfirmed. Refresh to check the history.'
          : 'Check the compiled JSON and access, then refresh candidates.')
      }
    } finally {
      budget.release()
      request.current = null
      setBusy(false)
    }
  }

  return <details data-disclosure="candidates" className="release-trials" onToggle={event => {
    if (event.currentTarget.open) void load()
    else {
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

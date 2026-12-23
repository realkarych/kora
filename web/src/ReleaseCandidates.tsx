import { useLayoutEffect, useRef, useState } from 'react'
import { csrfToken, sessionRequest } from './api/currentSession'
import { valid, trial, type Status } from './api/candidates'
import { allowedBrowserOrigin, exactMatch, isRecord, namespacePattern, readResponse, runBudget } from './api/runEvents'
import { boundedJsonStructure } from './api/runEventsBody'

type Props = { namespace: string; graph: string; version: string; marker: string; expire: () => void; unconfirmed: () => void }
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
    if (event.currentTarget !== event.target) return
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
      <details><summary>Protection details</summary><dl><dt>Namespace ID</dt><dd><code>{status.namespace_id}</code></dd>
        <dt>Graph ID</dt><dd><code>{status.graph_id}</code></dd></dl></details>
      {status.decision_maker && <p>You are a named decision maker. Registration is for trial only.</p>}
      {status.mode === 'locked' && <p>Ask the installation owner to check the protection settings.</p>}
      {status.default_version !== version && <p>Viewing a different release. Open the default to stage a candidate.</p>}
      {status.suite_digest && <details><summary>Suite and rule digests</summary><dl><dt>Suite</dt><dd><code>{status.suite_digest}</code></dd>
        <dt>Rules</dt><dd><code>{status.rules_digest}</code></dd></dl></details>}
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
        <details><summary>Trial details</summary><code>{row.candidate_id}</code>
        Author <code>{row.author_id}</code>
        Deployment digest <code>{row.deployment_digest}</code></details>
      </div>)}
    </>}
    <button type="button" disabled={busy} onClick={() => { void load() }}>Refresh candidates</button>
  </details>
}

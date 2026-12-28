import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { tokenRequest, type TokenAction, type TokenPage, type TokenReceipt } from './api/accessTokens'
import { csrfToken } from './api/currentSession'
import { HistoryTime } from './EventInspector'
import Icon from './Icon'
import { restoreFocus } from './runNavigation'

type Props = {
  marker: string
  expire: () => void
  close: () => void
  interrupted: boolean
  changing: (pending: boolean) => void
}

function OneTimeToken({ receipt, dismiss, marker, expire }: {
  receipt: TokenReceipt; dismiss: () => void; marker: string; expire: () => void
}) {
  const field = useRef<HTMLTextAreaElement>(null)
  const [message, setMessage] = useState('')
  const name = receipt.purpose === 'cli' ? 'KORA_TOKEN' : 'KORA_MCP_TOKEN'
  useLayoutEffect(() => { restoreFocus(field.current) }, [])

  async function copy() {
    if (marker !== csrfToken()) { expire(); return }
    try {
      await navigator.clipboard.writeText(receipt.token)
      setMessage('Copied to clipboard.')
    } catch {
      field.current?.select()
      setMessage('Copy the selected token manually.')
    }
  }

  return <div className="token-receipt">
    <label htmlFor="new-token">New {receipt.purpose.toUpperCase()} token</label>
    <p id="token-warning">Copy this token now. You can’t see it again. Anyone with it can act as you.</p>
    <textarea id="new-token" aria-describedby="token-warning" ref={field} readOnly autoComplete="off"
      data-personal="" spellCheck={false} rows={2} value={receipt.token} onFocus={event => { event.currentTarget.select() }} />
    <div className="token-actions">
      <button className="primary" type="button" onClick={() => { void copy() }}><Icon name="copy" />Copy token</button>
      <button type="button" onClick={dismiss}>Done</button>
      <span role="status">{message}</span>
    </div>
    <p>Use <code>{name}</code> for {receipt.purpose.toUpperCase()}. Expires <HistoryTime timestamp={receipt.expires_at} />.</p>
    <p>Token ID <code data-personal="">{receipt.token_id}</code></p>
  </div>
}

export default function AccessTokens({ marker, expire, close, interrupted, changing }: Props) {
  const request = useRef<AbortController | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const [continued, setContinued] = useState(false)
  const [page, setPage] = useState<TokenPage>()
  const [receipt, setReceipt] = useState<TokenReceipt>()
  const [pending, setPending] = useState<TokenAction['method'] | null>('GET')
  const [message, setMessage] = useState(interrupted ? 'Change unconfirmed. Check your active tokens before trying again.' : '')
  const [denied, setDenied] = useState(false)
  const [confirm, setConfirm] = useState<{ id: string; button: HTMLButtonElement }>()
  const cancel = useRef<HTMLButtonElement>(null)
  const writing = pending === 'POST' || pending === 'DELETE'

  const run = useCallback(async (action: TokenAction) => {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setConfirm(undefined)
    setReceipt(undefined)
    setPage(undefined)
    setContinued(action.method === 'GET' && action.cursor !== null)
    setPending(action.method)
    if (action.method !== 'GET') changing(true)
    const result = await tokenRequest(action, marker, controller.signal)
    if (controller.signal.aborted) return
    if (result.kind === 'expired' || marker !== csrfToken()) { expire(); return }
    changing(false)
    if (result.kind === 'revoked') {
      setMessage('Token revoked.')
      setPending('GET')
    }
    const current = result.kind === 'revoked'
      ? await tokenRequest({ method: 'GET', cursor: null }, marker, controller.signal) : result
    if (request.current !== controller) return
    request.current = null
    setPending(null)
    if (current.kind === 'expired' || marker !== csrfToken()) { expire(); return }
    if (current.kind === 'created') setReceipt(current.receipt)
    else if (current.kind === 'list') setPage(current.page)
    else if (current.kind === 'denied') {
      setDenied(true)
      setMessage('Sign in directly with OIDC to manage tokens.')
    } else if (current.kind === 'conflict') setMessage('Access changed. Refresh tokens before trying again.')
    else if (result.kind === 'revoked') setMessage('Token revoked. Refresh to check the remaining tokens.')
    else setMessage(action.method === 'GET' ? 'Could not load tokens. Refresh to try again.'
      : 'Change unconfirmed. Refresh tokens before trying again.')
  }, [changing, expire, marker])

  useLayoutEffect(() => {
    const timer = window.setTimeout(() => { void run({ method: 'GET', cursor: null }) }, 0)
    return () => {
      window.clearTimeout(timer)
      request.current?.abort()
      request.current = null
    }
  }, [run])
  useLayoutEffect(() => { if (confirm) restoreFocus(cancel.current) }, [confirm])

  function start(action: TokenAction) {
    setMessage('')
    restoreFocus(heading.current)
    void run(action)
  }
  function dismiss() { start({ method: 'GET', cursor: null }) }
  function cancelRevoke() {
    if (!confirm) return
    setConfirm(undefined)
    queueMicrotask(() => { restoreFocus(confirm.button) })
  }

  return <section className="access-tokens" aria-labelledby="tokens-heading" onKeyDown={event => {
    if (event.key === 'Escape' && !writing) {
      if (confirm) cancelRevoke()
      else if (receipt) dismiss()
      else close()
    }
  }}>
    <div className="token-actions">
      <h2 ref={heading} id="tokens-heading" tabIndex={-1} className="focus-heading">Access tokens</h2>
      {!receipt && !denied && <button type="button" onClick={dismiss} disabled={!!pending}>
        <Icon name="refresh" />Refresh tokens
      </button>}
    </div>
    <div role="status">{pending === 'POST' ? 'Creating token…' : pending === 'DELETE' ? 'Revoking token…'
      : pending ? 'Checking tokens…' : message}</div>
    {denied && <a className="sign-in-link" href="/api/v1/auth/oidc/login">Sign in with OIDC</a>}
    {receipt && <OneTimeToken receipt={receipt} dismiss={dismiss} marker={marker} expire={expire} />}
    {page && <>
      <div className="token-actions">
        <button className="primary" type="button" onClick={() => { start({ method: 'POST', purpose: 'cli' }) }}>
          <Icon name="command" />Create CLI token</button>
        <button type="button" onClick={() => { start({ method: 'POST', purpose: 'mcp' }) }}>
          <Icon name="plus" />Create MCP token</button>
        <span>Tokens expire after 8 hours.</span>
      </div>
      {!page.items.length ? <p>{continued ? 'No older active tokens.' : 'No active tokens.'}</p> : <ul aria-label="Active tokens">
        {page.items.map(item => <li key={item.token_id}>
          <div id={'token-' + item.token_id}>
            <strong>{item.purpose.toUpperCase()}</strong> <code data-personal="">{item.token_id}</code>
          </div>
          <div>Created <HistoryTime timestamp={item.created_at} /></div>
          <div>Expires <HistoryTime timestamp={item.expires_at} /></div>
          <button type="button" className="token-revoke" aria-describedby={'token-' + item.token_id}
            hidden={confirm?.id === item.token_id}
            onClick={event => { setConfirm({ id: item.token_id, button: event.currentTarget }) }}>Revoke</button>
          {confirm?.id === item.token_id && <div className="token-actions">
            <p id="revoke-warning">This stops clients using this token immediately.</p>
            <button type="button" ref={cancel} onClick={cancelRevoke}>Cancel</button>
            <button type="button" className="token-revoke" aria-describedby="revoke-warning"
              onClick={() => { start({ method: 'DELETE', id: item.token_id }) }}>Confirm revocation</button>
          </div>}
        </li>)}
      </ul>}
      {page.next_cursor && <button type="button" onClick={() => { start({ method: 'GET', cursor: page.next_cursor }) }}>Older tokens</button>}
    </>}
  </section>
}

import { personalId } from './identifiers'
import Icon from './Icon'
import AccessTokens from './AccessTokens'
import { Fragment, useLayoutEffect, useRef, useState } from 'react'
import { inboxFor, type SessionResult } from './api/currentSession'
import { localMessages } from './historyFailure'
import { HistoryTime } from './EventInspector'
import { boundEnabled } from './api/boundInbox'
import { restoreFocus, type Browse } from './runNavigation'
import { RunIdForm } from './RunDestination'

const themes = ['system', 'light', 'dark'] as const
type Theme = typeof themes[number]
type Props = {
  access: SessionResult | null
  dialog: boolean
  team: boolean
  marker: string
  expire: () => void
  close: () => void
  openRun: (namespace: string, run: string) => boolean
  signOut: () => void
  load: (position: string | null) => void
  theme: Theme
  chooseTheme: (theme: Theme) => void
  browse: (namespace: string, view: Browse) => void
}

const zone = Intl.DateTimeFormat().resolvedOptions().timeZone

function AccessError({ result }: { result: Exclude<SessionResult, { kind: 'ready' }> }) {
  if (result.kind === 'cancelled') return null
  const bodyId = result.kind === 'api-error' ? result.errorRequestId : null
  return <div role="status">
    {result.kind === 'api-error' ? <>
      <p><code>{result.error.error.code}</code> {result.error.error.code === 'API003'
        ? 'The list has changed. Start again from the first page.'
        : result.error.error.code === 'API005' ? 'You no longer have access to this list.'
          : 'Could not read your access. Choose Retry to check again.'}</p>
    </> : <>
      <p><code>{result.code}</code> {localMessages[result.code]}</p>
      <p>{result.reason === 'destination_policy' ? 'Request not sent.' : 'Choose Retry to check access again.'}</p>
    </>}
    {result.requestId && <p>Request <code>{result.requestId}</code></p>}
    {bodyId && bodyId !== result.requestId && <p>Error request <code>{bodyId}</code></p>}
  </div>
}

function LoadingAccess() {
  const [delayed, setDelayed] = useState(false)
  useLayoutEffect(() => {
    const timer = window.setTimeout(() => { setDelayed(true) }, 1000)
    return () => { window.clearTimeout(timer) }
  }, [])
  return <div className="pending-grants">{delayed && <p role="status">Loading…</p>}</div>
}

export function SessionPreferences({ theme, chooseTheme, signOut }: Pick<Props, 'theme' | 'chooseTheme' | 'signOut'>) {
  return <div className="session-preferences">
    <fieldset className="themes">
      <legend>Theme</legend>
      {themes.map(option => <label key={option}>
        <input type="radio" name="theme" checked={option === theme} onChange={() => { chooseTheme(option) }} />
        {option.charAt(0).toUpperCase() + option.slice(1)}
      </label>)}
    </fieldset>
    <button className="session-exit" type="button" onClick={signOut}>Sign out</button>
  </div>
}

export default function SessionPanel({ access, dialog, team, marker, expire, close, openRun, signOut, load, theme, chooseTheme, browse }: Props) {
  const [tokensOpen, setTokensOpen] = useState(false)
  const [tokenPending, setTokenPending] = useState(false)
  const tokenButton = useRef<HTMLButtonElement>(null)
  const commits = !dialog && boundEnabled()
  const panel = useRef<HTMLDialogElement>(null)
  const summary = useRef<HTMLDivElement>(null)
  const grants = useRef<HTMLHeadingElement>(null)
  const turn = useRef(false)
  const page = access?.kind === 'ready' ? access.page : null
  const [choice, setChoice] = useState<{
    page: NonNullable<typeof page>
    name: string
    button: HTMLButtonElement
  } | null>(null)
  if (choice && choice.page !== page) setChoice(null)

  const code = access?.kind === 'api-error' ? access.error.error.code : null

  useLayoutEffect(() => {
    const element = panel.current
    if (!element) return
    element.showModal()
    return () => { element.close() }
  }, [])

  useLayoutEffect(() => {
    const element = summary.current
    if (!element || !page) return
    const measure = () => {
      element.style.setProperty('--ready-height', `${String(element.getBoundingClientRect().height)}px`)
    }
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    measure()
    return () => { observer.disconnect() }
  }, [page])

  useLayoutEffect(() => {
    if (access && turn.current) {
      turn.current = false
      grants.current?.focus()
    }
  }, [access])

  const read = (position: string | null) => {
    turn.current = true
    load(position)
  }
  const content = <div className={dialog ? 'session-panel' : 'session-panel session-home'}>
    {dialog && <>
      <div className="session-toolbar">
        <h2 id="account-title">Account and access</h2>
        <button type="button" aria-label="Close account" onClick={close}>×</button>
      </div>
      <p>Time zone <bdi>{zone}</bdi></p>
      <SessionPreferences theme={theme} chooseTheme={chooseTheme} signOut={signOut} />
    </>}
    <div className="account-summary" ref={summary} aria-hidden={!page}>
      {page && <>
        <div><p>Signed in as</p>{!team && personalId(page.owner)
          ? <details data-personal=""><summary>Personal · ID</summary><bdi>{page.owner}</bdi></details>
          : <bdi data-personal="">{page.owner}</bdi>}</div>
        <dl>
          <div><dt>Approve</dt><dd data-personal="">{page.approve ? 'Yes' : 'No'}</dd></div>
          <div><dt>Publish platform settings</dt><dd data-personal="">{page.platform ? 'Yes' : 'No'}</dd></div>
        </dl>
        {team && !dialog && <button type="button" className="token-toggle" ref={tokenButton}
          aria-expanded={tokensOpen} onClick={() => { setTokensOpen(!tokensOpen) }}>
          <Icon name="shield" />Access tokens<Icon name={tokensOpen ? 'down' : 'right'} size={14} />
        </button>}
      </>}
    </div>
    {team && !dialog && page && tokensOpen && <AccessTokens marker={marker} expire={expire}
      interrupted={tokenPending} changing={setTokenPending} close={() => {
        setTokensOpen(false)
        restoreFocus(tokenButton.current)
      }} />}
    <div className="access-list" aria-busy={!access}>
      <div className="namespace-heading">
        {dialog ? <h3 ref={grants} tabIndex={-1}>Namespaces</h3> : <h2 ref={grants} tabIndex={-1}>Namespaces</h2>}
        {page && <p>Observed <HistoryTime timestamp={page.observed_at} />{!dialog && <> · <bdi>{zone}</bdi></>}</p>}
      </div>
      {!access ? <LoadingAccess /> : access.kind === 'ready' ? <>
        {access.page.items.length === 0 ? <>
          <p role="status">{access.continued ? 'No further namespaces.' : 'No namespaces available.'}</p>
          {!access.continued && <>
            <p>{team ? 'Check the signed-in account and ask for Viewer access to a namespace.'
              : 'Check that the account above has read access to a namespace.'}</p>
            <button type="button" onClick={() => { read(null) }}>Refresh access</button>
          </>}
        </> : <table>
            <thead><tr><th scope="col">Name</th><th scope="col">Transcripts</th>
              {!dialog && <th scope="col">Actions</th>}
            </tr></thead>
            <tbody>{access.page.items.map((item, index) => <Fragment key={item.name}>
              <tr>
                <th scope="row" id={`grant-${String(index)}`}>{dialog ? <code data-personal="">{item.name}</code>
                  : <button type="button" className="browse-graphs" onClick={() => { browse(item.name, 'Graphs') }}>
                    <code data-personal="">{item.name}</code>
                  </button>}</th>
                <td><span data-personal="">{item.transcripts ? 'Yes' : 'No'}</span></td>
                {!dialog && <td><div className="run-choices">
                  <button type="button" className="browse-graphs" aria-describedby={`grant-${String(index)}`}
                    onClick={() => { browse(item.name, 'Graphs') }}><Icon name="graphs" />Graphs</button>
                  <button type="button" className="browse-graphs" aria-describedby={`grant-${String(index)}`}
                    onClick={() => { browse(item.name, 'Runs') }}><Icon name="runs" />Runs</button>
                  {inboxFor(access, item.name, item.transcripts) && <button type="button" className="browse-graphs"
                    aria-describedby={`grant-${String(index)}`} onClick={() => { browse(item.name, 'Inbox') }}><Icon name="inbox" />Inbox</button>}
                  {commits && item.transcripts && <button type="button" className="browse-graphs"
                    aria-describedby={`grant-${String(index)}`} onClick={() => { browse(item.name, 'Commit reviews') }}><Icon name="commit" />Commit reviews</button>}
                  <button type="button" className="run-choice" aria-expanded={choice?.name === item.name}
                    aria-describedby={`grant-${String(index)}`} onClick={event => {
                      setChoice(choice?.name === item.name ? null : {
                        page: access.page, name: item.name, button: event.currentTarget,
                      })
                    }}><Icon name="search" />Open run by ID</button>
                </div></td>}
              </tr>
              {choice?.name === item.name && <tr className="chosen-run"><td colSpan={3}>
                <RunIdForm namespace={choice.name} submitRun={run => openRun(choice.name, run)}
                  cancel={() => { setChoice(null); restoreFocus(choice.button) }} />
              </td></tr>}
            </Fragment>)}</tbody>
          </table>}
        {access.page.next_cursor && <button type="button"
          onClick={() => { read(access.page.next_cursor) }}>Next page</button>}
        {access.continued && <button type="button" onClick={() => { read(null) }}>First page</button>}
      </> : <>
        <AccessError result={access} />
        {code !== 'API005' && <button type="button" onClick={() => { read(null) }}>
          {code === 'API003' ? 'First page' : 'Retry'}
        </button>}
      </>}
    </div>
  </div>

  return dialog
    ? <dialog className="account-dialog" ref={panel} aria-labelledby="account-title"
      onCancel={close} onClick={event => { if (event.target === event.currentTarget) close() }}>{content}</dialog>
    : content
}

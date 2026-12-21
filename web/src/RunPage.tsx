import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { csrfToken, endSession, sessionPage, type SessionResult } from './api/currentSession'
import { restoreFocus, type Browse, type RunNavigation } from './runNavigation'
import RunTimeline from './RunTimeline'
import SessionPanel, { SessionPreferences } from './SessionPanel'
import RunList from './RunList'
import BoundInbox from './BoundInbox'
import Inbox from './Inbox'
import GraphCatalog from './GraphCatalog'

type Scope = { namespace: string; run: string }
type Phase = 'active' | 'signing-out' | 'signed-out' | 'graph-session-ended' | 'failed'
type Theme = 'system' | 'light' | 'dark'
type AuthMode = 'local' | 'oidc'

function readAuthMode(): AuthMode {
  return document.querySelector('meta[name="kora-auth-mode"]')?.getAttribute('content') === 'oidc'
    ? 'oidc' : 'local'
}

type Props = {
  scope?: Scope
  generation: number
  navigation: RunNavigation
  navigate: (move: () => boolean) => boolean
}

function destination(navigation: RunNavigation): { namespace: string; view: Browse; graph?: string } | null {
  const list = navigation.listPosition()
  if (list) return { namespace: list.namespace, view: 'Runs' }
  return navigation.launch ? { ...navigation.launch, view: 'Graphs' } : null
}

export default function RunPage({ scope, generation, navigation, navigate }: Props) {
  const [currentVisit, setCurrentVisit] = useState(generation)
  const [authMode] = useState(readAuthMode)
  const [marker] = useState(csrfToken)
  const [phase, setPhase] = useState<Phase>(marker ? 'active' : 'signed-out')
  const [access, setAccess] = useState<SessionResult | null>(null)
  const [transcriptsDenied, denyTranscripts] = useState(false)
  const [open, setOpen] = useState(false)
  const [browser, setBrowser] = useState(() => destination(navigation))
  const view = browser?.view
  const [theme, setTheme] = useState<Theme>('system')
  const initialRead = useRef<number | undefined>(undefined)
  const read = useRef<AbortController | null>(null)
  const logout = useRef<AbortController | null>(null)
  const account = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)

  if (currentVisit !== generation) {
    setCurrentVisit(generation)
    setBrowser(destination(navigation))
    setOpen(false)
    setAccess(null)
    denyTranscripts(false)
  }

  const cancelRead = useCallback(() => {
    window.clearTimeout(initialRead.current)
    initialRead.current = undefined
    read.current?.abort()
    read.current = null
  }, [])
  const discard = useCallback(() => {
    cancelRead()
    setAccess(null)
  }, [cancelRead])
  const clear = useCallback((next: Phase) => {
    navigation.clear()
    discard()
    setBrowser(null)
    setOpen(false)
    setPhase(next)
  }, [discard, navigation])
  const expire = useCallback(() => { clear('signed-out') }, [clear])
  const endGraphSession = useCallback(() => { clear('graph-session-ended') }, [clear])

  const load = useCallback(async (position: string | null = null) => {
    if (logout.current) return
    if (!marker || marker !== csrfToken()) { expire(); return }
    discard()
    const request = new AbortController()
    read.current = request
    const result = await sessionPage(position, request.signal, { marker, expire })
    if (read.current !== request) return
    read.current = null
    if (marker !== csrfToken() || (result.kind === 'api-error' && result.error.error.code === 'API009')) {
      expire()
      return
    }
    if (result.kind === 'api-error' && result.error.error.code === 'API005') navigation.clear()
    if (scope && result.kind === 'ready') {
      const grant = result.page.items.find(item => item.name === scope.namespace)
      if (grant) denyTranscripts(!grant.transcripts)
      else if (!result.continued && !result.page.next_cursor) denyTranscripts(true)
    }
    setAccess(result)
  }, [scope, marker, discard, expire, navigation])

  const refresh = useCallback(() => { void load() }, [load])
  const revokeReview = useCallback(() => {
    setAccess(previous => previous?.kind === 'ready' && previous.inbox === scope?.namespace
      ? { ...previous, inbox: null } : previous)
  }, [scope])

  useLayoutEffect(() => {
    if (generation > 0 && !browser) {
      window.scrollTo(0, 0)
      heading.current?.focus({ preventScroll: true })
    }
    document.title = scope ? `Run history · ${scope.namespace} · kora` : view ? `${view} · kora` : 'Session · kora'
    return () => { document.title = 'kora' }
  }, [scope, generation, browser, view])

  useLayoutEffect(() => {
    if (phase !== 'active') {
      heading.current?.focus()
      return
    }
    if (browser) return
    const focus = () => {
      if (marker !== csrfToken()) expire()
      else if (scope) discard()
      else refresh()
    }
    initialRead.current = window.setTimeout(refresh, 0)
    window.addEventListener('focus', focus)
    return () => {
      window.removeEventListener('focus', focus)
      cancelRead()
    }
  }, [scope, phase, marker, cancelRead, discard, expire, refresh, browser, generation])

  useLayoutEffect(() => () => { logout.current?.abort(); logout.current = null }, [])

  async function signOut() {
    if (logout.current) return
    if (!marker || marker !== csrfToken()) { expire(); return }
    const controller = new AbortController()
    logout.current = controller
    clear('signing-out')
    const ended = await endSession(controller, marker)
    if (logout.current !== controller) return
    logout.current = null
    setPhase(ended ? 'signed-out' : 'failed')
  }

  const openFromSession = (namespace: string, run: string) => {
    if (marker !== csrfToken()) { expire(); return false }
    if (scope || browser || read.current || logout.current || access?.kind !== 'ready'
      || !access.page.items.some(item => item.name === namespace)) return false
    return navigate(() => navigation.fromSession(namespace, run))
  }
  const close = () => {
    setOpen(false)
    queueMicrotask(() => {
      if (!document.querySelector('#event-inspector[open]')) restoreFocus(account.current)
    })
  }
  const enabled = phase === 'active' && marker !== undefined
  const owner = access?.kind === 'ready' ? access.page.owner : null
  const unlisted = access?.kind === 'ready' && !access.continued && access.page.next_cursor === null
    && !access.page.items.some(item => item.name === scope?.namespace)
  const resultAccess = !access ? 'checking' : access.kind !== 'ready' ? 'unavailable'
    : transcriptsDenied ? 'denied' : access.inbox === scope?.namespace ? 'reviewer' : 'requestable'

  const exitBrowser = () => {
    if (browser?.view === 'Runs' || navigation.launch) {
      navigate(() => navigation.session())
      return
    }
    navigation.forgetList()
    setBrowser(null)
    heading.current?.focus()
  }

  return <main className="run-timeline" data-theme={theme}>
    <header className="run-header">
      <div className="run-brand">
        <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeWidth="2" aria-hidden="true">
          <path d="M5 6v12m0-6c8 0 6-7 12-7M5 12c8 0 6 7 12 7" />
          <circle cx="18" cy="5" r="2" /><circle cx="18" cy="19" r="2" />
        </svg>
        <strong>kora</strong>
        {!scope && !browser && enabled && <SessionPreferences theme={theme} chooseTheme={setTheme} signOut={() => { void signOut() }} />}
        {(scope || browser) && <><span>Namespace</span><code>{scope?.namespace ?? browser?.namespace}</code></>}
        {browser && <button className="graph-exit" type="button" onClick={() => { void signOut() }}>Sign out</button>}
        {scope && enabled && <button type="button" className="session-return" onClick={() => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.session())
        }}>Your session</button>}
        {scope && enabled && <button className="account" type="button" ref={account}
          aria-haspopup="dialog" aria-label={owner ? `Account and access, ${owner}` : 'Account and access'}
          aria-expanded={open}
          onClick={() => { if (marker !== csrfToken()) expire(); else setOpen(true) }}>
          <bdi data-personal="">{owner ?? 'Account'}</bdi> <i aria-hidden="true">⌄</i>
        </button>}
      </div>
      <h1 tabIndex={-1} ref={heading}>{scope ? 'Run history' : view ?? 'Your session'}</h1>
      {scope && <code className="run-id">{scope.run}</code>}
    </header>
    {enabled ? <>
      {scope && navigation.hasList(scope.namespace) && <button className="return-runs" type="button" onClick={() => {
        if (marker !== csrfToken()) expire()
        else navigate(() => navigation.backToList())
      }}>Back to runs</button>}
      {scope && <RunTimeline key={generation} {...scope} access={resultAccess} unlisted={unlisted} marker={marker} suspended={open} expire={expire}
        newRun={graph => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.graphs(scope.namespace, graph))
        }}
        graphRuns={graph => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.openList(scope.namespace, graph, scope.run))
        }}
        navigation={navigation} visit={(run, offset) => navigate(() => navigation.open(scope.namespace, run, offset))}
        refreshed={refresh} revokeReview={revokeReview} signOut={() => { void signOut() }} />}
      {browser?.view === 'Inbox' && <Inbox namespace={browser.namespace} marker={marker} expire={expire} close={exitBrowser} />}
      {browser?.view === 'Commit reviews' && <BoundInbox namespace={browser.namespace} marker={marker} expire={expire} close={exitBrowser} />}
      {browser?.view === 'Runs' && <RunList key={generation} namespace={browser.namespace} marker={marker}
        personal={authMode === 'local'} save={position => navigation.saveList(position)}
        graphs={() => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.graphs(browser.namespace))
        }}
        expire={expire} close={exitBrowser} position={navigation.listPosition()}
        visit={position => navigate(() => navigation.fromList(position))} />}
      {browser?.view === 'Graphs' && <GraphCatalog initialGraph={browser.graph} namespace={browser.namespace} marker={marker} expire={endGraphSession}
        runs={graph => { navigate(() => navigation.openList(browser.namespace, graph)) }}
        close={exitBrowser} visit={run => navigate(() => navigation.fromSession(browser.namespace, run))} />}
      {!browser && (!scope || open) && <SessionPanel access={access} dialog={open} close={close} team={authMode === 'oidc'}
        browse={(namespace, view) => {
          if (marker !== csrfToken()) { expire(); return }
          if (view === 'Runs') {
            navigate(() => navigation.openList(namespace))
            return
          }
          discard()
          setBrowser({ namespace, view })
        }}
        key={`access-${String(generation)}`} openRun={openFromSession}
        signOut={() => { void signOut() }} load={position => { void load(position) }}
        theme={theme} chooseTheme={setTheme} />}
    </> : <div role="status">
      {(phase === 'signed-out' || phase === 'graph-session-ended') && <>
        <p>{scope ? 'Sign in to view this run’s events.' : 'Sign in to view your account.'}</p>
        {phase === 'graph-session-ended' && <p>If you submitted a run, check whether it started before trying again.</p>}
        {authMode === 'oidc' ? <>
          {scope && <p className="sign-in-guide">After signing in, reopen this link to view the run.</p>}
          <a className="sign-in-link" href="/api/v1/auth/oidc/login">Sign in with OIDC</a>
        </> : <>
          <p className="sign-in-guide">Run this command in a terminal on the computer running Kora.</p>
          <code className="sign-in-command">{scope ? `kora open ${scope.run} --namespace ${scope.namespace}` : 'kora open'}</code>
        </>}
      </>}
      {phase === 'signing-out' && 'Signing out…'}
      {phase === 'failed' && <>
        <p>Could not confirm sign-out.</p>
        <button type="button" onClick={() => { void signOut() }}>Sign out</button>
      </>}
    </div>}
  </main>
}

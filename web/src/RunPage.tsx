import { useCallback, useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import { csrfToken, endSession, inboxFor, readAuthMode, sessionPage, type InboxKind, type SessionResult } from './api/currentSession'
import KoraLogo from './KoraLogo'
import { restoreFocus, type Browse, type RunNavigation } from './runNavigation'
import { NavigationLock } from './navigationLock'
import ConsoleNav from './ConsoleNav'
import { boundEnabled } from './api/boundInbox'
import { CopyId } from './RunIdentity'
import { shortId, personalId } from './identifiers'
import Icon from './Icon'
import RunTimeline from './RunTimeline'
import SessionPanel, { SessionPreferences } from './SessionPanel'
import RunList from './RunList'
import BoundInbox from './BoundInbox'
import Inbox from './Inbox'
import PersonalInbox from './PersonalInbox'
import GraphCatalog, { type LeaveGraph } from './GraphCatalog'

type Scope = { namespace: string; run: string }
type Phase = 'active' | 'signing-out' | 'signed-out' | 'graph-session-ended' | 'failed'
type Theme = 'system' | 'light' | 'dark'

function initials(owner: string) {
  const words = owner.match(/[\p{L}\p{N}]+/gu) ?? []
  const letters = words.slice(0, 2).map(word => Array.from(word)[0]).join('')
  return Array.from(letters.toUpperCase()).slice(0, 2).join('') || '?'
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
  return navigation.section
}

export default function RunPage({ scope, generation, navigation, navigate }: Props) {
  const [currentVisit, setCurrentVisit] = useState(generation)
  const [authMode] = useState(readAuthMode)
  const [marker] = useState(csrfToken)
  const [phase, setPhase] = useState<Phase>(marker ? 'active' : 'signed-out')
  const [access, setAccess] = useState<SessionResult | null>(null)
  const [transcriptsDenied, denyTranscripts] = useState(false)
  const [open, setOpen] = useState(false)
  const [submitting, lock] = useState(false)
  const leaveGraph = useRef<LeaveGraph>(null)
  const [browser, setBrowser] = useState(() => destination(navigation))
  const [openedInbox, setOpenedInbox] = useState<InboxKind>(null)
  const view = browser?.view
  const [theme, setTheme] = useState<Theme>('system')
  const initialRead = useRef<number | undefined>(undefined)
  const accessPage = useRef<{ position: string | null; personal: boolean } | null>(null)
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
  const expire = useCallback(() => { clear(view === 'Graphs' ? 'graph-session-ended' : 'signed-out') }, [clear, view])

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
    if (result.kind === 'ready') accessPage.current = { position, personal: result.personalInbox !== null }
    if (scope && result.kind === 'ready') {
      const grant = result.page.items.find(item => item.name === scope.namespace)
      if (grant) denyTranscripts(!grant.transcripts)
      else if (!result.continued && !result.page.next_cursor) denyTranscripts(true)
    }
    setAccess(result)
  }, [scope, marker, discard, expire, navigation])

  const refresh = useCallback(() => { void load(view ? accessPage.current?.position : null) }, [load, view])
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

  const recheck = useEffectEvent((local: boolean) => {
    if (marker !== csrfToken()) expire()
    else if (scope) discard()
    else if (selectedInbox === 'personal' ? !submitting : !local) refresh()
  })

  useLayoutEffect(() => {
    if (phase !== 'active') {
      heading.current?.focus()
      return
    }
    const local = !!browser && authMode === 'local' && !boundEnabled() && accessPage.current?.personal === false
    if (local && browser.view !== 'Inbox') return
    const focus = () => { recheck(local) }
    initialRead.current = window.setTimeout(refresh, 0)
    window.addEventListener('focus', focus)
    return () => {
      window.removeEventListener('focus', focus)
      cancelRead()
    }
  }, [phase, cancelRead, refresh, browser, generation, authMode])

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
  const avatar = owner && (authMode === 'oidc' || !personalId(owner)) ? initials(owner) : null
  const command = scope ? `kora open ${scope.run} --namespace ${scope.namespace}` : 'kora open'
  const unlisted = access?.kind === 'ready' && !access.continued && access.page.next_cursor === null
    && !access.page.items.some(item => item.name === scope?.namespace)
  const resultAccess = !access ? 'checking' : access.kind !== 'ready' ? 'unavailable'
    : transcriptsDenied ? 'denied' : access.inbox === scope?.namespace ? 'reviewer' : 'requestable'

  const exitBrowser = () => {
    if (browser?.view === 'Runs' || navigation.section) {
      navigate(() => navigation.session())
      return
    }
    navigation.forgetList()
    discard()
    setBrowser(null)
    heading.current?.focus()
  }

  const namespace = scope?.namespace ?? browser?.namespace
  const grant = access?.kind === 'ready' && access.page.items.find(item => item.name === namespace)
  const granted = !!grant && grant.transcripts && resultAccess !== 'denied'
  const inbox = grant ? inboxFor(access, grant.name, granted) : null
  const selectedInbox = view !== 'Inbox' ? null : access ? inbox : openedInbox
  if (selectedInbox !== openedInbox) setOpenedInbox(selectedInbox)
  const commits = granted && boundEnabled()
  const leave: LeaveGraph = (button, proceed) => {
    if (leaveGraph.current) leaveGraph.current(button, proceed)
    else proceed()
  }
  const browse = (next: Browse) => {
    if (marker !== csrfToken()) expire()
    else if (namespace && !submitting && next !== view) navigate(() => navigation.browse(namespace, next))
  }
  return <main className="run-timeline" data-theme={theme} data-page={scope ? 'history' : view?.toLowerCase().replace(' ', '-') ?? 'session'}>
    <header className="run-header">
      <div className="run-brand">
        <KoraLogo compact />
        {!scope && !browser && enabled && <SessionPreferences theme={theme} chooseTheme={setTheme} signOut={() => { void signOut() }} />}
        {namespace && (enabled ? <>
          <button type="button" className="session-return" disabled={submitting} aria-label={(scope ? 'Your session, ' : 'Switch namespace, ') + namespace}
            title={'Your session · ' + namespace} onClick={event => {
              if (marker !== csrfToken()) expire()
              else if (browser) leave(event.currentTarget, exitBrowser)
              else navigate(() => navigation.session())
            }}><Icon name="workspace" /><code>{namespace}</code><Icon name="down" size={13} /></button>
          <ConsoleNav current={view ?? 'Runs'} active={!!view} locked={submitting} theme={theme} choose={setTheme}
            commits={commits} inbox={inbox} browse={(next, button) => { leave(button, () => { browse(next) }) }} />
        </> : <code>{namespace}</code>)}
        {scope && enabled && <button className="account" type="button" ref={account}
          aria-haspopup="dialog" aria-label={owner ? `Account and access, ${owner}${avatar ? ', ' + avatar : ''}` : 'Account and access'}
          aria-expanded={open}
          onClick={() => { if (marker !== csrfToken()) expire(); else setOpen(true) }}>
          <bdi data-personal="" title={owner ?? 'Account'} className="avatar">
            {avatar || <Icon name="account" size={18} />}
          </bdi>
        </button>}
        {namespace && enabled && !open && <button className="graph-exit" type="button" aria-label="Sign out" title="Sign out"
          onClick={() => { void signOut() }}><Icon name="signOut" /><span>Sign out</span></button>}
      </div>
      {(!scope || !enabled) && <h1 tabIndex={-1} ref={heading}
        className={view === 'Graphs' || view === 'Runs' || selectedInbox === 'personal' ? 'focus-heading' : undefined}>
        {scope ? 'Run history' : view ?? 'Your session'}
      </h1>}
      {scope && !enabled && <code className="run-id" title={scope.run}>{shortId(scope.run)}</code>}
    </header>
    {enabled ? <NavigationLock value={lock}>
      {scope && <RunTimeline key={generation} {...scope} access={resultAccess} unlisted={unlisted} marker={marker} suspended={open} expire={expire}
        submitting={submitting} queues={(inbox || commits) && <div className="review-queues">
          {inbox && <button type="button" disabled={submitting} onClick={() => { browse('Inbox') }}><Icon name="inbox" />Open Inbox</button>}
          {commits && <button type="button" disabled={submitting} onClick={() => { browse('Commit reviews') }}>
            <Icon name="commit" />Open commit reviews
          </button>}
        </div>}
        newRun={graph => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.graphs(scope.namespace, graph))
        }}
        graphRuns={graph => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.openList(scope.namespace, graph, scope.run))
        }}
        navigation={navigation} visit={(run, offset) => navigate(() => navigation.open(scope.namespace, run, offset))}
        refreshed={refresh} revokeReview={revokeReview} denyTranscripts={() => { denyTranscripts(true) }}
        runHeading={heading} back={navigation.hasList(scope.namespace) && <button className="return-runs" type="button" disabled={submitting} onClick={() => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.backToList())
        }}><Icon name="back" />Back to runs</button>} />}
      {browser && selectedInbox === 'team' && <Inbox namespace={browser.namespace} marker={marker} expire={expire} close={exitBrowser} />}
      {browser && selectedInbox === 'personal' && <PersonalInbox key={browser.namespace} namespace={browser.namespace} marker={marker}
        expire={expire} close={exitBrowser} checking={!access} visit={run => navigate(() => navigation.fromSession(browser.namespace, run))} />}
      {view === 'Inbox' && !selectedInbox && (!access ? <p role="status">Checking Inbox…</p> : <div role="alert">
        <p>{access.kind === 'ready' ? 'Inbox is unavailable in this namespace.' : 'Could not check Inbox access.'}</p>
        <button type="button" onClick={refresh}>Refresh access</button>
      </div>)}
      {browser?.view === 'Commit reviews' && <BoundInbox namespace={browser.namespace} marker={marker} expire={expire} close={exitBrowser} />}
      {browser?.view === 'Runs' && <RunList key={generation} namespace={browser.namespace} marker={marker}
        personal={authMode === 'local'} save={position => navigation.saveList(position)}
        graphs={() => {
          if (marker !== csrfToken()) expire()
          else navigate(() => navigation.graphs(browser.namespace))
        }}
        expire={expire} close={exitBrowser} position={navigation.listPosition()}
        visit={position => navigate(() => navigation.fromList(position))} />}
      {browser?.view === 'Graphs' && <GraphCatalog ref={leaveGraph} initialGraph={browser.graph} namespace={browser.namespace} marker={marker} expire={expire}
        runs={graph => { navigate(() => navigation.openList(browser.namespace, graph)) }}
        visit={run => navigate(() => navigation.fromSession(browser.namespace, run))} />}
      {!browser && (!scope || open) && <SessionPanel access={access} marker={marker} expire={expire} dialog={open} close={close} team={authMode === 'oidc'}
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
    </NavigationLock> : <div role="status">
      {(phase === 'signed-out' || phase === 'graph-session-ended') && <>
        <p>{scope ? 'Sign in to view this run’s events.' : 'Sign in to view your account.'}</p>
        {phase === 'graph-session-ended' && <p>If you submitted a run, check whether it started before trying again.</p>}
        {authMode === 'oidc' ? <>
          {scope && <p className="sign-in-guide">After signing in, reopen this link to view the run.</p>}
          <a className="sign-in-link" href="/api/v1/auth/oidc/login">Sign in with OIDC</a>
        </> : <>
          <p className="sign-in-guide">Run this command in a terminal on the computer running Kora.</p>
          <code className="sign-in-command">{scope
            ? <>kora open {scope.run} <span>--namespace</span> {scope.namespace}</> : command}</code>
          <CopyId key={command} command label="Copy command" value={command} />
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

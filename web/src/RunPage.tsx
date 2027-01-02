import { useLayoutEffect, useRef, useState, type Ref } from 'react'
import { useRunSession, type Phase, type Scope } from './useRunSession'
import type { InboxKind, SessionResult } from './api/currentSession'
import KoraLogo from './KoraLogo'
import { restoreFocus, type Browse, type RunNavigation } from './runNavigation'
import { NavigationLock } from './navigationLock'
import ConsoleNav from './ConsoleNav'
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

function Account({ owner, team, open, show, ref }: {
  owner?: string; team: boolean; open: boolean; show: () => void; ref: Ref<HTMLButtonElement>
}) {
  const avatar = owner && (team || !personalId(owner)) ? initials(owner) : null
  return <button className="account" type="button" ref={ref}
    aria-haspopup="dialog" aria-label={owner ? `Account and access, ${owner}${avatar ? ', ' + avatar : ''}` : 'Account and access'}
    aria-expanded={open} onClick={show}>
    <bdi data-personal="" title={owner ?? 'Account'} className="avatar">
      {avatar || <Icon name="account" size={18} />}
    </bdi>
  </button>
}

function SessionStatus({ scope, phase, team, signOut }: {
  scope?: Scope; phase: Phase; team: boolean; signOut: () => void
}) {
  const command = scope ? `kora open ${scope.run} --namespace ${scope.namespace}` : 'kora open'
  return <div role="status">
    {(phase === 'signed-out' || phase === 'graph-session-ended') && <>
      <p>{scope ? 'Sign in to view this run’s events.' : 'Sign in to view your account.'}</p>
      {phase === 'graph-session-ended' && <p>If you submitted a run, check whether it started before trying again.</p>}
      {team ? <>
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
      <button type="button" onClick={signOut}>Sign out</button>
    </>}
  </div>
}

function ReviewQueues({ inbox, commits, submitting, browse }: {
  inbox: InboxKind; commits: boolean; submitting: boolean; browse: (view: Browse) => void
}) {
  return <div className="review-queues">
    {inbox && <button type="button" disabled={submitting} onClick={() => { browse('Inbox') }}><Icon name="inbox" />Open Inbox</button>}
    {commits && <button type="button" disabled={submitting} onClick={() => { browse('Commit reviews') }}>
      <Icon name="commit" />Open commit reviews
    </button>}
  </div>
}

function InboxStatus({ access, refresh }: { access: SessionResult | null; refresh: () => void }) {
  if (!access) return <p role="status">Checking Inbox…</p>
  return <div role="alert">
    <p>{access.kind === 'ready' ? 'Inbox is unavailable in this namespace.' : 'Could not check Inbox access.'}</p>
    <button type="button" onClick={refresh}>Refresh access</button>
  </div>
}

export default function RunPage({ scope, generation, navigation, navigate }: Props) {
  const [theme, setTheme] = useState<Theme>('system')
  const [submitting, lock] = useState(false)
  const session = useRunSession(scope, generation, navigation, submitting)
  const { browser, namespace, selectedInbox, inbox, commits, access, marker, expire, phase, open, team, signOut } = session
  const view = browser?.view
  const enabled = phase === 'active' && marker !== undefined
  const leaveGraph = useRef<LeaveGraph>(null)
  const account = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)

  useLayoutEffect(() => {
    if (generation > 0 && !browser) {
      window.scrollTo(0, 0)
      heading.current?.focus({ preventScroll: true })
    }
    document.title = scope ? `Run history · ${scope.namespace} · kora` : view ? `${view} · kora` : 'Session · kora'
    return () => { document.title = 'kora' }
  }, [scope, generation, browser, view])

  useLayoutEffect(() => {
    if (!enabled) heading.current?.focus()
  }, [enabled, phase])

  function close() {
    session.setOpen(false)
    queueMicrotask(() => {
      if (!document.querySelector('#event-inspector[open]')) restoreFocus(account.current)
    })
  }

  function exitBrowser() {
    if (view === 'Runs' || navigation.section) {
      navigate(() => navigation.session())
      return
    }
    navigation.forgetList()
    session.changeBrowser(null)
    heading.current?.focus()
  }

  const leave: LeaveGraph = (button, proceed) => {
    if (leaveGraph.current) leaveGraph.current(button, proceed)
    else proceed()
  }

  function browse(next: Browse) {
    if (session.current() && namespace && !submitting && next !== view) navigate(() => navigation.browse(namespace, next))
  }

  function browseFromSession(namespace: string, view: Browse) {
    if (!session.current()) return
    if (view === 'Runs') navigate(() => navigation.openList(namespace))
    else session.changeBrowser({ namespace, view })
  }

  function section() {
    if (!browser || !marker) return null
    const { namespace, view } = browser
    const common = { namespace, marker, expire }
    const visit = (run: string) => navigate(() => navigation.fromSession(namespace, run))
    switch (view) {
      case 'Inbox':
        if (selectedInbox === 'team') return <Inbox {...common} close={exitBrowser} />
        if (selectedInbox === 'personal') return <PersonalInbox key={namespace} {...common} close={exitBrowser} checking={!access} visit={visit} />
        return <InboxStatus access={access} refresh={session.refresh} />
      case 'Commit reviews':
        return <BoundInbox {...common} close={exitBrowser} />
      case 'Runs':
        return <RunList key={generation} {...common} close={exitBrowser} personal={!team}
          save={position => navigation.saveList(position)} position={navigation.listPosition()}
          graphs={() => { if (session.current()) navigate(() => navigation.graphs(namespace)) }}
          visit={position => navigate(() => navigation.fromList(position))} />
      case 'Graphs':
        return <GraphCatalog ref={leaveGraph} {...common} initialGraph={browser.graph}
          runs={graph => { navigate(() => navigation.openList(namespace, graph)) }} visit={visit} />
    }
  }

  return <main className="run-timeline" data-theme={theme} data-page={scope ? 'history' : view?.toLowerCase().replace(' ', '-') ?? 'session'}>
    <header className="run-header">
      <div className="run-brand">
        <KoraLogo compact />
        {!scope && !browser && enabled && <SessionPreferences theme={theme} chooseTheme={setTheme} signOut={signOut} />}
        {namespace && (enabled ? <>
          <button type="button" className="session-return" disabled={submitting} aria-label={(scope ? 'Your session, ' : 'Switch namespace, ') + namespace}
            title={'Your session · ' + namespace} onClick={event => {
              if (!session.current()) return
              if (browser) leave(event.currentTarget, exitBrowser)
              else navigate(() => navigation.session())
            }}><Icon name="workspace" /><code>{namespace}</code><Icon name="down" size={13} /></button>
          <ConsoleNav current={view ?? 'Runs'} active={!!view} locked={submitting} theme={theme} choose={setTheme}
            commits={commits} inbox={inbox} browse={(next, button) => { leave(button, () => { browse(next) }) }} />
        </> : <code>{namespace}</code>)}
        {scope && enabled && <Account ref={account} owner={session.owner} team={team} open={open}
          show={() => { if (session.current()) session.setOpen(true) }} />}
        {namespace && enabled && !open && <button className="graph-exit" type="button" aria-label="Sign out" title="Sign out"
          onClick={signOut}><Icon name="signOut" /><span>Sign out</span></button>}
      </div>
      {(!scope || !enabled) && <h1 tabIndex={-1} ref={heading}
        className={view === 'Graphs' || view === 'Runs' || selectedInbox === 'personal' ? 'focus-heading' : undefined}>
        {scope ? 'Run history' : view ?? 'Your session'}
      </h1>}
      {scope && !enabled && <code className="run-id" title={scope.run}>{shortId(scope.run)}</code>}
    </header>
    {enabled ? <NavigationLock value={lock}>
      {scope && <RunTimeline key={generation} {...scope} access={session.resultAccess} unlisted={session.unlisted}
        marker={marker} suspended={open} expire={expire} submitting={submitting}
        queues={(inbox || commits) && <ReviewQueues inbox={inbox} commits={commits} submitting={submitting} browse={browse} />}
        newRun={graph => { if (session.current()) navigate(() => navigation.graphs(scope.namespace, graph)) }}
        graphRuns={graph => { if (session.current()) navigate(() => navigation.openList(scope.namespace, graph, scope.run)) }}
        navigation={navigation} visit={(run, offset) => navigate(() => navigation.open(scope.namespace, run, offset))}
        refreshed={session.refresh} revokeReview={session.revokeReview} denyTranscripts={session.denyTranscripts}
        runHeading={heading} back={navigation.hasList(scope.namespace) && <button className="return-runs" type="button" disabled={submitting}
          onClick={() => { if (session.current()) navigate(() => navigation.backToList()) }}><Icon name="back" />Back to runs</button>} />}
      {section()}
      {!browser && (!scope || open) && <SessionPanel access={access} marker={marker} expire={expire} dialog={open} close={close}
        team={team} browse={browseFromSession} key={`access-${String(generation)}`}
        openRun={(namespace, run) => session.canOpenRun(namespace) && navigate(() => navigation.fromSession(namespace, run))}
        signOut={signOut} load={session.load} theme={theme} chooseTheme={setTheme} />}
    </NavigationLock> : <SessionStatus scope={scope} phase={phase} team={team} signOut={signOut} />}
  </main>
}

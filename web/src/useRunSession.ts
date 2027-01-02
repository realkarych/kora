import { useCallback, useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import { csrfToken, endSession, inboxFor, readAuthMode, sessionPage, type InboxKind, type SessionResult } from './api/currentSession'
import { boundEnabled } from './api/boundInbox'
import type { Browse, RunNavigation } from './runNavigation'
import type { ResultAccess } from './RunSummary'

export type Scope = { namespace: string; run: string }
export type Phase = 'active' | 'signing-out' | 'signed-out' | 'graph-session-ended' | 'failed'
type Destination = { namespace: string; view: Browse; graph?: string }
type Visit = { generation: number; browser: Destination | null; open: boolean }

function destination(navigation: RunNavigation, generation: number): Visit {
  const list = navigation.listPosition()
  const browser: Destination | null = list ? { namespace: list.namespace, view: 'Runs' } : navigation.section
  return { generation, browser, open: false }
}

function grants(access: SessionResult | null, namespace: string | undefined, denied: boolean) {
  const ready = access?.kind === 'ready' ? access : null
  const grant = ready?.page.items.find(item => item.name === namespace)
  const unlisted = !!ready && !ready.continued && ready.page.next_cursor === null && !grant
  const resultAccess: ResultAccess = !access ? 'checking' : !ready ? 'unavailable' : denied ? 'denied'
    : ready.inbox === namespace ? 'reviewer' : 'requestable'
  const transcripts = !!grant?.transcripts && !denied
  const inbox = ready && grant ? inboxFor(ready, grant.name, transcripts) : null
  return { resultAccess, unlisted, inbox, commits: transcripts && boundEnabled(), owner: ready?.page.owner }
}

export function useRunSession(scope: Scope | undefined, generation: number, navigation: RunNavigation, submitting: boolean) {
  const [authMode] = useState(readAuthMode)
  const [marker] = useState(csrfToken)
  const [phase, setPhase] = useState<Phase>(marker ? 'active' : 'signed-out')
  const [visit, setVisit] = useState(() => destination(navigation, generation))
  const [denied, deny] = useState(false)
  const [openedInbox, setOpenedInbox] = useState<InboxKind>(null)
  const timer = useRef<number | undefined>(undefined)
  const read = useRef<AbortController | null>(null)
  const [access, setAccess] = useState<SessionResult | null>(null)
  const page = useRef<{ position: string | null; personal: boolean } | null>(null)
  const logout = useRef<AbortController | null>(null)
  const { browser, open } = visit
  const view = browser?.view
  const namespace = scope?.namespace ?? browser?.namespace
  const permissions = grants(access, namespace, denied)
  const selectedInbox = view !== 'Inbox' ? null : access ? permissions.inbox : openedInbox

  if (visit.generation !== generation) {
    setVisit(destination(navigation, generation))
    setAccess(null)
    deny(false)
  }
  if (selectedInbox !== openedInbox) setOpenedInbox(selectedInbox)

  const cancel = useCallback(() => {
    window.clearTimeout(timer.current)
    timer.current = undefined
    read.current?.abort()
    read.current = null
  }, [])
  const discard = useCallback(() => {
    cancel()
    setAccess(null)
  }, [cancel])
  const changeBrowser = useCallback((browser: Destination | null) => {
    discard()
    setVisit(current => ({ ...current, browser, open: false }))
  }, [discard])
  const clear = useCallback((next: Phase) => {
    navigation.clear()
    changeBrowser(null)
    setPhase(next)
  }, [changeBrowser, navigation])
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
    if (marker !== csrfToken() || (result.kind === 'api-error' && result.error.error.code === 'API009')) { expire(); return }
    if (result.kind === 'api-error' && result.error.error.code === 'API005') navigation.clear()
    if (result.kind === 'ready') {
      page.current = { position, personal: result.personalInbox !== null }
      if (scope) {
        const grant = result.page.items.find(item => item.name === scope.namespace)
        if (grant) deny(!grant.transcripts)
        else if (!result.continued && !result.page.next_cursor) deny(true)
      }
    }
    setAccess(result)
  }, [scope, marker, discard, expire, navigation])

  const refresh = useCallback(() => { void load(view ? page.current?.position : null) }, [load, view])
  const revokeReview = useCallback(() => {
    setAccess(previous => previous?.kind === 'ready' && previous.inbox === scope?.namespace
      ? { ...previous, inbox: null } : previous)
  }, [scope])
  const recheck = useEffectEvent((local: boolean) => {
    if (marker !== csrfToken()) expire()
    else if (scope) discard()
    else if (selectedInbox === 'personal' ? !submitting : !local) refresh()
  })

  useLayoutEffect(() => {
    if (phase !== 'active') return
    const local = !!browser && authMode === 'local' && !boundEnabled() && page.current?.personal === false
    if (local && browser.view !== 'Inbox') return
    const focus = () => { recheck(local) }
    timer.current = window.setTimeout(refresh, 0)
    window.addEventListener('focus', focus)
    return () => {
      window.removeEventListener('focus', focus)
      cancel()
    }
  }, [phase, cancel, refresh, browser, generation, authMode])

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

  function current() {
    if (marker === csrfToken()) return true
    expire()
    return false
  }

  function canOpenRun(namespace: string) {
    return current() && !scope && !browser && !read.current && !logout.current && access?.kind === 'ready'
      && access.page.items.some(item => item.name === namespace)
  }

  return { phase, marker, team: authMode === 'oidc', access, expire, current, refresh, revokeReview, canOpenRun,
    load: (position: string | null) => { void load(position) }, signOut: () => { void signOut() },
    denyTranscripts: () => { deny(true) }, ...permissions, namespace, browser, selectedInbox, changeBrowser,
    open, setOpen: (open: boolean) => { setVisit(current => ({ ...current, open })) } }
}

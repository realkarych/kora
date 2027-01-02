import { useLayoutEffect, useRef, useState } from 'react'
import { csrfToken } from './api/currentSession'
import { classifyReviewFailure, exchangeReview, isExpired, parseReview, ReviewRefusal, type Review, type ReviewScope } from './api/runReview'
import { PendingCommands, previewExpired, reviewCommand, reviewFailure, unavailable, type Command, type Plan, type Receipt, type Saved } from './reviewCommands'
import { matrixResult, matrixStopped, refreshedEvidence, type Evidence } from './reviewEvidence'
import { useExpiry } from './useExpiry'

type Request = { controller: AbortController; refresh: boolean }
type Entry = Record<string, unknown>
type Phase = 'closed' | 'loading' | 'idle'

function useOperatorForm() {
  const [assessment, edit] = useState({ open: false, saved: false, completed: 0, draft: '' })
  const [plan, preview] = useState<Plan | null>(null)
  const [message, inform] = useState('')

  useExpiry(plan?.expires, () => {
    preview(current => current === plan ? null : current)
    inform(previewExpired)
  }, plan)

  function start(action?: string) {
    edit(form => ({ ...form, saved: false, draft: '' }))
    if (action !== 'benchmark') preview(null)
    inform('')
  }

  function completed() {
    edit(form => ({ ...form, completed: form.completed + 1 }))
  }

  function receive(receipt: Receipt, action: string): Saved {
    switch (receipt.kind) {
      case 'draft':
        edit(form => ({ ...form, draft: receipt.draft, open: true }))
        return null
      case 'preview':
        if (isExpired(receipt.plan.expires)) inform(previewExpired)
        else preview(receipt.plan)
        return null
      case 'judge_settings':
        edit(form => ({ ...form, saved: true, open: true }))
        inform('AI judge settings saved.')
        return receipt.kind
      case 'entry':
        if (action === 'assess') completed()
        preview(null)
        inform('Review saved. Release remains manual.')
        return receipt.kind
    }
  }

  function discard() {
    edit(form => ({ ...form, draft: '' }))
    preview(null)
  }

  return { start, receive, completed, discard, inform, message, plan, assessment,
    toggle: (open: boolean) => { edit(form => ({ ...form, open })) },
    discardPreview: () => { preview(null) } }
}

export function useRunReview(scope: ReviewScope, updateHistory: (previous: Review | null, next: Review | null) => void) {
  const active = useRef<Request | null>(null)
  const [pending] = useState(() => new PendingCommands())
  const latest = useRef<Evidence | null>(null)
  const [snapshot, show] = useState<Evidence | null>(null)
  const [phase, setPhase] = useState<Phase>('closed')
  const form = useOperatorForm()

  useLayoutEffect(() => () => { active.current?.controller.abort() }, [])
  useExpiry(snapshot?.view.expires, expireReview, snapshot?.view)

  function publish(next: Evidence | null) {
    const previous = latest.current
    if (!next || !next.view.operator) {
      pending.clear()
      form.discard()
    }
    if (next?.view.matrices !== previous?.view.matrices) updateHistory(previous?.view ?? null, next?.view ?? null)
    latest.current = next
    show(next)
  }

  function invalidate(expired: boolean, notice?: string) {
    active.current?.controller.abort()
    active.current = null
    setPhase('idle')
    publish(null)
    if (expired) scope.expire()
    else if (notice !== undefined) form.inform(notice)
  }

  function expireReview() {
    invalidate(false, 'Evidence expired. Refresh to check what remains available.')
  }

  const reviewScope: ReviewScope = {
    ...scope,
    onAccessLost: () => { invalidate(false, 'Check Operator and transcript access.'); scope.onAccessLost() },
  }

  function benchmarkResult(result: (previous: Evidence) => Evidence) {
    const previous = latest.current
    if (!previous?.view.operator || scope.marker !== csrfToken()) return
    const next = result(previous)
    if (isExpired(next.view.expires)) expireReview()
    else publish(next)
  }

  function acceptRead(view: Review, atStart: Evidence | null, saved: Saved) {
    const confirmed = pending.confirm(view.entryKeys)
    if (confirmed.has('assess')) form.completed()
    if (confirmed.size && !saved) form.inform('Saved review entry confirmed. Release remains manual.')
    const next = refreshedEvidence(view, atStart?.receipts, latest.current?.receipts)
    if (view.operator && isExpired(next.view.expires)) expireReview()
    else publish(next)
  }

  function fail(error: unknown, post: Command | null, saved: Saved) {
    const kind = classifyReviewFailure(error, scope.marker, post ? 'POST' : 'GET')
    if (kind === 'expired') { invalidate(true); return }
    if (kind === 'denied' || kind === 'missing') {
      invalidate(false, error instanceof ReviewRefusal ? error.message : unavailable)
      return
    }
    if (post && kind === 'definitive') pending.refuse(post)
    const current = latest.current
    const keep = !!current && !isExpired(current.view.expires) && (kind === 'transient' || kind === 'definitive')
    const notice = reviewFailure(error, kind, post, saved, keep)
    if (keep) form.inform(notice)
    else invalidate(false, notice)
  }

  async function load(post: Command | null, background = false) {
    if (active.current) {
      if (background) active.current.refresh = true
      return
    }
    const request = { controller: new AbortController(), refresh: false }
    const { signal } = request.controller
    active.current = request
    setPhase('loading')
    if (!background) form.start(post?.action)
    let saved: Saved = null
    try {
      if (post) {
        const command = pending.prepare(post)
        const response = await exchangeReview(reviewScope, signal, command, latest.current?.view.settings)
        if (signal.aborted || !latest.current) return
        const receipt = pending.accept(scope, latest.current, post, response)
        if ('evidence' in receipt) {
          if (receipt.kind === 'entry' && isExpired(receipt.evidence.view.expires)) { expireReview(); return }
          publish(receipt.evidence)
        }
        saved = form.receive(receipt, post.action)
        post = null
      }
      const atStart = latest.current
      const data = await exchangeReview(reviewScope, signal)
      if (!signal.aborted) acceptRead(parseReview(scope, data), atStart, saved)
    } catch (error) {
      if (!signal.aborted) fail(error, post, saved)
    } finally {
      if (!signal.aborted && active.current === request) {
        active.current = null
        if (request.refresh && scope.marker === csrfToken()) void load(null, true)
        else setPhase('idle')
      }
    }
  }

  const builder = snapshot?.view.operator && {
    scope: reviewScope, sample: snapshot.view.sample, profiles: snapshot.view.profiles, knownKeys: snapshot.view.entryKeys,
    settledKeys: snapshot.settledKeys, isSettled: (key: string) => latest.current?.settledKeys.has(key) ?? false,
    markStopped: (key: string, entry: Entry) => { benchmarkResult(previous => matrixStopped(previous, key, entry)) },
    markFinished: (entry: Entry) => { benchmarkResult(previous => matrixResult(previous, entry)) },
    refresh: () => { void load(null, true) }, invalidate,
  }

  return { phase, view: snapshot?.view, builder, message: form.message, plan: form.plan, assessment: form.assessment,
    running: snapshot?.view.running.filter(key => !snapshot.receipts.has(key)),
    toggleAssessment: form.toggle, discardPreview: form.discardPreview,
    invalidPairs: () => { form.inform('Enter a JSON array of reviewed case pairs.') },
    submit: (operation: object) => { void load(reviewCommand(operation)) },
    refresh: () => { void load(null) },
    close: () => { invalidate(false, ''); form.toggle(false); setPhase('closed') } }
}

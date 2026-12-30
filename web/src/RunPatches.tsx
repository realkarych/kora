import { useCallback, useId, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import type { Inspection, RunScope } from './api/artifacts'
import { csrfToken } from './api/currentSession'
import { readPatchFile, type PatchSummary } from './api/runPatches'
import Icon from './Icon'
import './runPatches.css'

type Props = {
  scope: RunScope
  result: Inspection<PatchSummary[]> | undefined
  attempt?: string
  allowed: boolean
  deny: () => void
}

const unavailable = {
  worker_only: 'Worker only',
  expired: 'Expired',
  restricted: 'Transcript access required',
}

function save(file: Blob, attempt: string) {
  const link = document.createElement('a')
  link.download = 'kora-' + attempt.slice(4) + '.patch'
  link.href = URL.createObjectURL(file)
  try {
    link.click()
  } finally {
    URL.revokeObjectURL(link.href)
  }
}

function Download({ scope, patch, deny, description }: Pick<Props, 'scope' | 'deny'> & {
  patch: PatchSummary; description: string
}) {
  const pending = useRef<AbortController | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, report] = useState('')
  const button = useRef<HTMLButtonElement>(null)
  useLayoutEffect(() => () => {
    pending.current?.abort()
    if (button.current === document.activeElement) button.current?.closest('li')?.querySelector('summary')?.focus()
  }, [])

  async function download() {
    if (pending.current) return
    if (csrfToken() !== scope.marker) { scope.expire(); return }
    const request = new AbortController()
    pending.current = request
    setBusy(true)
    report('')
    const onAccessLost = (status: 401 | 403) => {
      flushSync(() => {
        if (status === 401 || csrfToken() !== scope.marker) scope.expire()
        else deny()
      })
    }
    try {
      const result = await readPatchFile({ ...scope, onAccessLost }, patch)(request.signal)
      if (request.signal.aborted) return
      if (csrfToken() !== scope.marker) { scope.expire(); return }
      if (result.kind === 'failed') {
        report(result.status === 404 ? 'Patch unavailable. Reload latest to check again.'
          : result.code === 'CLT003' ? 'Patch verification failed. Nothing was saved.'
          : 'Could not read the patch. Try again.')
        return
      }
      save(result.value, patch.attempt_id)
      report('SHA-256 verified. Download started.')
    } catch {
      if (!request.signal.aborted) report('Could not download the patch. Try again.')
    } finally {
      pending.current = null
      if (!request.signal.aborted) setBusy(false)
    }
  }

  return <div className="patch-download">
    <button type="button" aria-disabled={busy} aria-describedby={description} ref={button}
      onClick={() => { void download() }}>Download patch</button>
    <span aria-live="polite">{busy ? 'Checking patch…' : message}</span>
  </div>
}

export default function RunPatches({ scope, result, attempt, allowed, deny }: Props) {
  const hint = useId()
  const panel = useCallback((section: HTMLElement | null) => {
    if (!section) return
    return () => {
      if (!section.contains(document.activeElement)) return
      const heading = section.closest('dialog')?.querySelector('h2') ?? document.querySelector('.run-version h1')
      if (heading instanceof HTMLElement) heading.focus({ preventScroll: true })
    }
  }, [])
  if (!result) return null
  if (result.kind === 'failed') return attempt ? null : <p role="alert">
    Could not load Git patches. Choose Reload latest to try again.
  </p>
  const items = attempt ? result.value.filter(item => item.attempt_id === attempt) : result.value
  if (!items.length) return null
  const review = allowed && items.some(item => !item.empty && item.availability === 'available')
  return <section className="run-patches" aria-label="Git patches" ref={panel}>
    <div className="patch-heading">
      <h2><Icon name="commit" />Git patches</h2>
      {review && <p id={hint}>Review each patch before applying it manually.</p>}
    </div>
    <ul role="list">
      {items.map(patch => {
        const availability = !allowed && patch.availability === 'available' ? 'restricted' : patch.availability
        const id = hint + patch.attempt_id
        const change = id + '-change'
        return <li key={patch.attempt_id}>
          <div id={id}><strong>{patch.node_path}</strong><code>{patch.attempt_id}</code></div>
          <div>
            <div className="patch-change" id={change}>
              <strong>{patch.empty ? 'No changes' : 'Changes'}</strong>
              <span>{patch.size_bytes.toLocaleString('en-US')} {patch.size_bytes === 1 ? 'byte' : 'bytes'}</span>
            </div>
            <details>
              <summary>SHA-256 <code>{patch.sha256.slice(0, 12)}…</code></summary>
              <code>{patch.sha256}</code>
              Base revision<code>{patch.base_rev}</code>
            </details>
          </div>
          {availability === 'available'
            ? <Download key={[patch.sha256, patch.base_rev, patch.node_path, patch.size_bytes].join('/')}
              scope={scope} patch={patch} description={id + ' ' + change + (patch.empty ? '' : ' ' + hint)} deny={deny} />
            : <span>{unavailable[availability]}</span>}
        </li>
      })}
    </ul>
  </section>
}

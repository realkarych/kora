import { useLayoutEffect, useState } from 'react'
import type { InboxKind } from './api/currentSession'
import type { Browse } from './runNavigation'
import Icon from './Icon'

type Props = {
  current: Browse
  active: boolean
  locked: boolean
  inbox: InboxKind
  commits: boolean
  browse: (view: Browse, button: HTMLButtonElement) => void
  theme: 'system' | 'light' | 'dark'
  choose: (theme: 'light' | 'dark') => void
}

const sections = [
  ['Graphs', 'graphs'], ['Runs', 'runs'], ['Inbox', 'inbox'], ['Commit reviews', 'commit'],
] as const

export default function ConsoleNav({ current, active, locked, inbox, commits, browse, theme, choose }: Props) {
  const [media] = useState(() => window.matchMedia('(prefers-color-scheme: dark)'))
  const [dark, update] = useState(media.matches)
  useLayoutEffect(() => {
    const changed = () => { update(media.matches) }
    media.addEventListener('change', changed)
    return () => { media.removeEventListener('change', changed) }
  }, [media])
  const night = theme === 'system' ? dark : theme === 'dark'
  const label = night ? 'Switch to light theme' : 'Switch to dark theme'
  return <>
    <nav className="console-nav" aria-label="Namespace pages">
      {sections.map(([view, icon]) => {
        if (view !== current && ((view === 'Inbox' && !inbox) || (view === 'Commit reviews' && !commits))) return null
        return <button key={view} type="button" disabled={locked || (active && current === view)} aria-current={current === view ? 'page' : undefined}
          onClick={event => { browse(view, event.currentTarget) }}><Icon name={icon} />{view}</button>
      })}
    </nav>
    <button type="button" className="theme-toggle" aria-label={label} title={label}
      onClick={() => { choose(night ? 'light' : 'dark') }}><Icon name={night ? 'sun' : 'moon'} size={18} /></button>
  </>
}

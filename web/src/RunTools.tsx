import { useLayoutEffect, useRef, useState, type ReactNode, type Ref } from 'react'
import Icon from './Icon'
import { restoreFocus } from './runNavigation'

type Props = {
  ref: Ref<HTMLDivElement>
  tabs: Ref<HTMLDivElement>
  review: Ref<HTMLDivElement>
  cost: ReactNode
  inspections: ReactNode
  destination: ReactNode
  children: ReactNode
}

export default function RunTools({ ref, tabs, review, cost, inspections, destination, children }: Props) {
  const [compact] = useState(() => window.matchMedia('(max-width: 640px)'))
  const [narrow, resize] = useState(compact.matches)
  const [expanded, expand] = useState(false)
  const more = useRef<HTMLButtonElement>(null)
  const group = useRef<HTMLDivElement>(null)

  useLayoutEffect(() => {
    const changed = () => {
      const active = document.activeElement
      const moving = active === more.current
      if (compact.matches && active?.closest('.run-inspections, .run-cost')) expand(true)
      resize(compact.matches)
      if (moving) queueMicrotask(() => { restoreFocus(more.current) })
    }
    compact.addEventListener('change', changed)
    return () => { compact.removeEventListener('change', changed) }
  }, [compact])

  useLayoutEffect(() => {
    if (!expanded) return
    function outside(event: Event) {
      if (event.target instanceof Node && !group.current?.contains(event.target)) expand(false)
    }
    function escape(event: KeyboardEvent) {
      if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented || document.querySelector('dialog[open]')) return
      expand(false)
      restoreFocus(more.current)
    }
    document.addEventListener('focusin', outside)
    document.addEventListener('pointerdown', outside)
    document.addEventListener('keydown', escape)
    return () => {
      document.removeEventListener('focusin', outside)
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('keydown', escape)
    }
  }, [expanded])

  const toggle = children && <button type="button" id="more-actions" ref={more} aria-expanded={expanded}
    aria-controls={narrow ? 'run-commands extra-commands' : 'extra-commands'}
    onClick={() => { expand(!expanded) }}>More <Icon name="down" size={14} /></button>

  return <div className="run-tools" ref={ref}>
    <div ref={tabs} className="view-slot" />
    <div className="run-commands" ref={group} data-expanded={expanded} onClick={event => {
      const target = event.target
      if (!(target instanceof Element) || target.closest('dialog, form, .open-run, #more-actions')) return
      if (target.closest('button')) expand(false)
    }}>
      {narrow && toggle}
      <div id="run-commands">
        {cost}
        {inspections && <div className="run-inspections" role="group" aria-label="Run inspection">{inspections}</div>}
      </div>
      {!narrow && toggle}
      <div id="extra-commands">
        {children}
        {expanded && destination}
        <div ref={review} className="review-slot" />
      </div>
    </div>
  </div>
}

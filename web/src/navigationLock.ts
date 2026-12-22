import { createContext, useContext, useLayoutEffect } from 'react'

export const NavigationLock = createContext<((busy: boolean) => void) | null>(null)

export function useNavigationLock(busy: boolean) {
  const lock = useContext(NavigationLock)
  useLayoutEffect(() => {
    if (!busy || !lock) return
    lock(true)
    return () => { lock(false) }
  }, [busy, lock])
}

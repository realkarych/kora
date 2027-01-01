import { useLayoutEffect, useRef } from 'react'

export function useExpiry(expires: number | null | undefined, onExpire: () => void, token: unknown) {
  const callback = useRef(onExpire)
  useLayoutEffect(() => { callback.current = onExpire })
  useLayoutEffect(() => {
    if (!expires) return
    const deadline = expires
    let timer: number
    function check() {
      const delay = deadline - Date.now()
      if (delay > 0) {
        timer = window.setTimeout(check, Math.min(delay, 2_147_483_647))
        return
      }
      callback.current()
    }
    timer = window.setTimeout(check, Math.max(0, Math.min(deadline - Date.now(), 2_147_483_647)))
    return () => { window.clearTimeout(timer) }
  }, [expires, token])
}

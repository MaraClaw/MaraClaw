import { useCallback, useEffect, useRef } from 'react'

/** A function whose identity never changes but whose body is always the latest one, so memoized children are not re-rendered by a new handler. */
export function useStableCallback<Args extends unknown[], Result>(callback: (...args: Args) => Result): (...args: Args) => Result {
  const latest = useRef(callback)
  useEffect(() => { latest.current = callback })
  return useCallback((...args: Args) => latest.current(...args), [])
}

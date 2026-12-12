import { useEffect, useEffectEvent, useRef } from 'react'
import { ControlButton } from './controls'

export function LoadMore({
  load,
  busy,
  automatic = true,
}: {
  load: () => void
  busy: boolean
  automatic?: boolean
}) {
  const target = useRef<HTMLDivElement>(null)
  const request = useEffectEvent(() => {
    if (automatic && !busy) load()
  })
  useEffect(() => {
    if (busy || !automatic || !target.current || typeof IntersectionObserver === 'undefined') return
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) request()
    })
    observer.observe(target.current)
    return () => observer.disconnect()
  }, [automatic, busy])
  return (
    <div className="panel-footer" ref={target}>
      <ControlButton
        type="button"
        className="btn"
        aria-disabled={busy}
        onClick={() => !busy && load()}
      >
        {busy ? 'Загрузка…' : 'Загрузить ещё'}
      </ControlButton>
    </div>
  )
}

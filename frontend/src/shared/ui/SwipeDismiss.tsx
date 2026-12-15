import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { X } from 'lucide-react'
import './swipe-dismiss.css'

// Trackpad inertia must finish before the next item can claim the same gesture.
let quietUntil = 0
const editable = (target: EventTarget | null) =>
  target instanceof Element && !!target.closest('input, textarea, select, [contenteditable=true]')

export function SwipeDismiss({
  children,
  onDismiss,
  label,
  showClose = true,
  className = '',
}: {
  children: ReactNode
  onDismiss: () => void
  label: string
  showClose?: boolean
  className?: string
}) {
  const element = useRef<HTMLDivElement>(null)
  const callback = useRef(onDismiss)
  callback.current = onDismiss
  const [offset, setOffset] = useState(0)
  const [leaving, setLeaving] = useState(false)
  const dismiss = useRef<() => void>(() => {})
  const suppressClick = useRef(0)

  useEffect(() => {
    const node = element.current
    if (!node) return
    let distance = 0
    let settled: ReturnType<typeof setTimeout> | undefined
    let removed: ReturnType<typeof setTimeout> | undefined
    let dismissed = false
    const threshold = () => Math.min(96, Math.max(56, node.clientWidth * 0.25))
    const finish = () => {
      if (settled) clearTimeout(settled)
      if (dismissed) return
      dismissed = true
      quietUntil = Date.now() + 400
      suppressClick.current = Date.now() + 500
      setLeaving(true)
      setOffset((distance < 0 ? -1 : 1) * node.clientWidth)
      const focused = node.contains(document.activeElement)
      const next = node.nextElementSibling?.querySelector<HTMLElement>('a, button')
      const previous = node.previousElementSibling?.querySelector<HTMLElement>('a, button')
      const panelClose = node
        .closest('.notification-panel')
        ?.querySelector<HTMLElement>('[aria-label="Закрыть уведомления"]')
      const bell = document.querySelector<HTMLElement>('.notification-toggle')
      const remove = () => {
        callback.current()
        if (focused)
          requestAnimationFrame(() => {
            const destination = [next, previous, panelClose, bell].find(
              (candidate) => candidate?.isConnected,
            )
            destination?.focus()
          })
      }
      if (matchMedia('(prefers-reduced-motion: reduce)').matches) remove()
      else removed = setTimeout(remove, 160)
    }
    dismiss.current = finish
    const wheel = (event: WheelEvent) => {
      if (event.ctrlKey || event.metaKey || editable(event.target)) return
      const scale = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? node.clientWidth : 1
      const x = event.deltaX * scale
      const y = event.deltaY * scale
      // Mac two-finger scrolling arrives as wheel events. Do not capture vertical scroll.
      if (Math.abs(x) < 1 || Math.abs(x) <= Math.abs(y) * 1.3) return
      if (event.cancelable) event.preventDefault()
      if (dismissed || Date.now() < quietUntil) {
        quietUntil = Date.now() + 180
        return
      }
      if (settled) clearTimeout(settled)
      distance = Math.max(-node.clientWidth, Math.min(node.clientWidth, distance + x))
      if (Math.abs(distance) > 8) suppressClick.current = Date.now() + 400
      setOffset(distance)
      settled = setTimeout(() => {
        if (Math.abs(distance) >= threshold()) finish()
        else {
          distance = 0
          setOffset(0)
        }
      }, 140)
    }
    node.addEventListener('wheel', wheel, { passive: false })
    return () => {
      node.removeEventListener('wheel', wheel)
      if (settled) clearTimeout(settled)
      if (removed) clearTimeout(removed)
    }
  }, [])

  return (
    <div
      ref={element}
      className={'swipe-dismiss ' + className + (leaving ? ' is-leaving' : '')}
      role="group"
      aria-label={label}
      aria-keyshortcuts="Delete"
      data-swipe-dismiss=""
      onClickCapture={(event) => {
        if (Date.now() < suppressClick.current) {
          event.preventDefault()
          event.stopPropagation()
        }
      }}
      onKeyDownCapture={(event) => {
        if (
          event.key === 'Delete' &&
          !event.altKey &&
          !event.ctrlKey &&
          !event.metaKey &&
          !editable(event.target)
        ) {
          event.preventDefault()
          event.stopPropagation()
          dismiss.current()
        }
      }}
    >
      <div className="swipe-dismiss-reveal" aria-hidden="true">
        <X size={17} />
        <span>Скрыть</span>
      </div>
      <div
        className={'swipe-dismiss-content' + (showClose ? ' has-dismiss-button' : '')}
        style={
          { '--swipe-offset': offset + 'px', '--swipe-opacity': leaving ? 0 : 1 } as CSSProperties
        }
      >
        {children}
        {showClose && (
          <button
            type="button"
            className="swipe-dismiss-close"
            aria-label="Скрыть уведомление"
            title="Скрыть уведомление"
            onClick={() => dismiss.current()}
          >
            <X size={15} />
          </button>
        )}
      </div>
    </div>
  )
}

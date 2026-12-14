import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import './scroll-area.css'

/** Scroll shadows reflect actual overflow, including after content/viewport resize. */
export function ScrollArea({
  children,
  className = '',
}: {
  children: ReactNode
  className?: string
}) {
  const viewport = useRef<HTMLDivElement>(null)
  const content = useRef<HTMLDivElement>(null)
  const [edges, setEdges] = useState({ top: false, bottom: false })
  useLayoutEffect(() => {
    const element = viewport.current
    if (!element) return
    const measure = () => {
      const next = {
        top: element.scrollTop > 2,
        bottom: element.scrollHeight - element.clientHeight - element.scrollTop > 2,
      }
      setEdges((previous) =>
        previous.top === next.top && previous.bottom === next.bottom ? previous : next,
      )
    }
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    if (content.current) observer.observe(content.current)
    element.addEventListener('scroll', measure, { passive: true })
    measure()
    return () => {
      observer.disconnect()
      element.removeEventListener('scroll', measure)
    }
  }, [])
  return (
    <div
      className={'scroll-area ' + className}
      data-scroll-top={edges.top}
      data-scroll-bottom={edges.bottom}
    >
      <div ref={viewport} className="scroll-area-viewport">
        <div ref={content} className="scroll-area-content">
          {children}
        </div>
      </div>
    </div>
  )
}

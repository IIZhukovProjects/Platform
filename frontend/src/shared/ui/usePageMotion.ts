import { useEffect, type RefObject } from 'react'
import { useLocation } from 'react-router-dom'

// Animate the existing page surface without remounting forms, terminals or
// subscriptions. Filters and live polling never replay a navigation transition.
export function usePageMotion(content: RefObject<HTMLElement | null>) {
  const { pathname } = useLocation()
  useEffect(() => {
    const element = content.current
    const preference = window.matchMedia('(prefers-reduced-motion: reduce)')
    if (!element || preference.matches || !element.animate) return
    const animation = element.animate([{ opacity: 0.72 }, { opacity: 1 }], {
      duration: 180,
      easing: 'cubic-bezier(0.2, 0, 0, 1)',
    })
    const stop = () => animation.cancel()
    preference.addEventListener('change', stop)
    return () => {
      animation.cancel()
      preference.removeEventListener('change', stop)
    }
  }, [pathname, content])
}

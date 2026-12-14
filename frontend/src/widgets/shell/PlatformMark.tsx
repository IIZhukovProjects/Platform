import type { SVGProps } from 'react'

export function PlatformMark(props: SVGProps<SVGSVGElement>) {
  return (
    <svg
      {...props}
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
    >
      <path d="M4 3h7v8H3V4a1 1 0 0 1 1-1ZM3 13h8v8H4a1 1 0 0 1-1-1v-7Z" fill="var(--text)" />
      <path d="M13 3h7a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1h-7V3Z" fill="var(--accent-fill)" />
    </svg>
  )
}

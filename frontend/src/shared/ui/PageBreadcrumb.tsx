import { ChevronRight } from 'lucide-react'
import { Link } from 'react-router-dom'
import './section.css'

export function PageBreadcrumb({ items }: { items: { label: string; to: string }[] }) {
  return (
    <nav className="section-crumbs" aria-label="Путь к странице">
      {items.map(({ label, to }, index) => (
        <span key={to}>
          {index > 0 && <ChevronRight size={13} aria-hidden="true" />}
          <Link to={to}>{label}</Link>
        </span>
      ))}
    </nav>
  )
}

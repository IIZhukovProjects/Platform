import { Breadcrumbs } from '@gravity-ui/uikit'
import { useNavigate } from 'react-router-dom'
import './section.css'
export function PageBreadcrumb({ items }: { items: { label: string; to: string }[] }) {
  const navigate = useNavigate()
  return (
    <Breadcrumbs className="section-crumbs" aria-label="Путь к странице">
      {items.map(({ label, to }, index) => (
        <Breadcrumbs.Item
          key={to + ':' + index}
          href={to}
          onClick={(event) => {
            if (!event.metaKey && !event.ctrlKey) {
              event.preventDefault()
              navigate(to)
            }
          }}
        >
          {label}
        </Breadcrumbs.Item>
      ))}
    </Breadcrumbs>
  )
}

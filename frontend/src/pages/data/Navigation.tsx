import { ChevronRight } from 'lucide-react'
import { Link } from 'react-router-dom'
import { dataPath } from '../../entities/data/types'

export const clusterUrl = (id: string) => dataPath('data', id)
export const resourceUrl = (clusterId: string, resourceId: string) =>
  clusterUrl(clusterId) + '/resources/' + encodeURIComponent(resourceId)

export function DataBreadcrumb({ items }: { items: { label: string; to?: string }[] }) {
  return (
    <nav className="data-breadcrumb" aria-label="Путь к данным">
      <ol>
        {items.map(({ label, to }, index) => (
          <li key={index}>
            {index > 0 && <ChevronRight size={13} aria-hidden="true" />}
            {to ? <Link to={to}>{label}</Link> : <span aria-current="page">{label}</span>}
          </li>
        ))}
      </ol>
    </nav>
  )
}

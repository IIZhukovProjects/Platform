import { useParams } from 'react-router-dom'
import { dataPath, type DataCluster, type DataResource } from '../../entities/data/types'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice } from '../../shared/ui'
import { PostgreSQL } from './PostgreSQL'
import { clusterUrl, DataBreadcrumb } from './Navigation'
import './browser.css'

export function PostgreSQLPage() {
  const { id = '', resourceId = '', view } = useParams()
  const path = dataPath('data-clusters', id)
  const cluster = useResource<DataCluster>(path)
  const resources = useResource<DataResource[]>(path + '/resources')
  const error = cluster.error ?? resources.error
  if (error)
    return <ErrorNotice error={error} retry={cluster.error ? cluster.reload : resources.reload} />
  if (!cluster.data || !resources.data) return <Busy />

  const resource = resources.data.find((row) => row.id === resourceId)
  if (resource?.kind !== 'postgresql-database' || resource.status === 'archived')
    return (
      <>
        <DataBreadcrumb
          items={[
            { label: 'Данные', to: '/data' },
            { label: cluster.data.name, to: clusterUrl(id) },
          ]}
        />
        <Empty>База данных недоступна.</Empty>
      </>
    )

  return <PostgreSQL key={resourceId} cluster={cluster.data} resource={resource} view={view} />
}

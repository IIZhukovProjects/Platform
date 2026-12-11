import { useParams } from 'react-router-dom'
import { dataPath, type DataCluster, type DataResource } from '../../entities/data/types'
import { kvAccessMessage } from '../../entities/data/kv'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Heading, Panel } from '../../shared/ui'
import { ObjectBrowser } from './ObjectBrowser'
import { PostgreSQL } from './PostgreSQL'
import { KVBrowser } from './KVBrowser'
import { clusterUrl, DataBreadcrumb } from './Navigation'
import './browser.css'

export function DataResourcePage() {
  const { id = '', resourceId = '', view } = useParams()
  const path = dataPath('data-clusters', id)
  const cluster = useResource<DataCluster>(path)
  const resourceQuery = useResource<DataResource>(dataPath('data-resources', resourceId))
  const error = cluster.error ?? resourceQuery.error
  if (error)
    return (
      <ErrorNotice error={error} retry={cluster.error ? cluster.reload : resourceQuery.reload} />
    )
  if (!cluster.data || !resourceQuery.data) return <Busy />

  const resource = resourceQuery.data
  if (
    resource.clusterId !== id ||
    resource.status === 'archived' ||
    !['postgresql-database', 's3-bucket', 'kv-namespace'].includes(resource.kind)
  )
    return (
      <>
        <DataBreadcrumb
          items={[
            { label: 'Данные', to: '/data' },
            { label: cluster.data.name, to: clusterUrl(id) },
          ]}
        />
        <Empty>Ресурс недоступен.</Empty>
      </>
    )

  if (resource.kind === 'kv-namespace')
    return (
      <>
        <DataBreadcrumb
          items={[
            { label: 'Данные', to: '/data' },
            { label: cluster.data.name, to: clusterUrl(id) },
            { label: resource.name },
          ]}
        />
        <Heading title={resource.name} />
        {!kvAccessMessage(resource) ? (
          <KVBrowser key={resource.id} resource={resource} />
        ) : (
          <Panel title={kvAccessMessage(resource) ?? 'Ключи'}>
            <Empty>
              {!resource.readConnectionId
                ? 'Для этого пространства ещё нет подключения для чтения. Его настраивает администратор.'
                : 'Запросите у администратора доступ к содержимому этого пространства.'}
            </Empty>
          </Panel>
        )}
      </>
    )

  if (resource.kind === 's3-bucket')
    return (
      <ObjectBrowser
        key={resourceId}
        cluster={cluster.data}
        resource={resource}
        view={view}
        reloadResource={resourceQuery.reload}
      />
    )

  return <PostgreSQL key={resourceId} cluster={cluster.data} resource={resource} view={view} />
}

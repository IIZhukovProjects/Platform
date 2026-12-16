import { ArrowRight } from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import type { DataCluster, DataNode, DataResource } from '../../entities/data/types'
import { dataPath } from '../../entities/data/types'
import { DataKindIcon } from '../../entities/data/DataKindIcon'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Panel, Status } from '../../shared/ui'

const engines = { postgresql: 'PostgreSQL', s3: 'S3 · Garage', kv: 'KV · Valkey' }
const nodeStatuses = { reserved: 'queued', running: 'active' }
export function HostDatabases({ hostId, compact = false }: { hostId: string; compact?: boolean }) {
  const clusters = useResource<DataCluster[]>('/data-clusters')
  const nodes = useResource<DataNode[]>('/data-nodes?vpsId=' + encodeURIComponent(hostId))
  const managed = (clusters.data ?? []).filter(
    (cluster) => cluster.management === 'managed' && cluster.phase !== 'archived',
  )
  const local = managed.flatMap((cluster) => {
    const assignments = nodes.data?.filter(
      (node) => node.clusterId === cluster.id && node.vpsId === hostId,
    )
    return assignments?.length ? [{ cluster, nodes: assignments }] : []
  })
  const loading = (!clusters.data && clusters.loading) || (!nodes.data && nodes.loading)
  const unavailable = !!clusters.error || !!nodes.error
  return (
    <>
      <ErrorNotice error={clusters.error} retry={clusters.reload} stale={!!clusters.data} />
      <ErrorNotice error={nodes.error} retry={nodes.reload} stale={!!nodes.data} />
      {compact ? (
        <Panel title="Кластеры данных на сервере">
          <div className="vps-local-clusters">
            {local.map(({ cluster, nodes }) => (
              <Link
                className="vps-local-cluster"
                key={cluster.id}
                to={dataPath('data', cluster.id)}
              >
                <div>
                  <strong>{cluster.name}</strong>
                  <span className="secondary">
                    {engines[cluster.kind]} · узлов: {nodes.length}
                  </span>
                </div>
                <Status value={cluster.phase} />
                <ArrowRight size={15} />
              </Link>
            ))}
            {!local.length && !loading && !clusters.loading && !clusters.error && !unavailable && (
              <Empty>Кластеров данных не найдено.</Empty>
            )}
          </div>
        </Panel>
      ) : (
        local.map(({ cluster, nodes }) => (
          <ClusterOnHost key={cluster.id} cluster={cluster} nodes={nodes} />
        ))
      )}
      {((!clusters.data && clusters.loading) || loading) && <Busy />}
      {!compact &&
        clusters.data &&
        !loading &&
        !clusters.error &&
        !unavailable &&
        !local.length && (
          <Panel>
            <Empty>На этом VPS нет доступных управляемых кластеров данных.</Empty>
          </Panel>
        )}
    </>
  )
}

function ClusterOnHost({ cluster, nodes }: { cluster: DataCluster; nodes: DataNode[] }) {
  const session = useUnit($session)
  const path = dataPath('data', cluster.id)
  const canReadResources = allows(session, 'data.resource.read')
  const resources = useResource<DataResource[]>(
    canReadResources ? dataPath('data-clusters', cluster.id) + '/resources' : null,
  )
  const visible = resources.data?.filter((resource) => resource.status !== 'archived')
  return (
    <Panel title={cluster.name} action={<Status value={cluster.phase} />}>
      <div className="vps-workload-title">
        <span>{engines[cluster.kind]}</span>
        <Link className="text-link" to={path}>
          Открыть кластер <ArrowRight size={13} aria-hidden="true" />
        </Link>
      </div>
      <ul className="vps-workload-list">
        {nodes.map((node) => (
          <li key={node.id}>
            <DataKindIcon kind={cluster.kind} size={15} />
            <span>
              <strong>
                {node.address.includes(':') ? '[' + node.address + ']' : node.address}:{node.port}
              </strong>
              <small>{node.zone}</small>
            </span>
            <Status value={nodeStatuses[node.state as keyof typeof nodeStatuses] ?? node.state} />
          </li>
        ))}
      </ul>
      <ErrorNotice error={resources.error} retry={resources.reload} />
      {!!visible?.length && (
        <ul className="vps-data-resources" aria-label="Ресурсы кластера">
          {visible.map((resource) => {
            const canOpen = resource.allowedActions.some((action) =>
              ['data.content.read', 'data.sql.read', 'data.sql.write'].includes(action),
            )
            return (
              <li key={resource.id}>
                {canOpen ? (
                  <Link
                    className="text-link"
                    to={path + '/resources/' + encodeURIComponent(resource.id)}
                  >
                    {resource.name}
                  </Link>
                ) : (
                  resource.name
                )}
              </li>
            )
          })}
        </ul>
      )}
    </Panel>
  )
}

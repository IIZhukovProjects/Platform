import { ArrowUpRight, Box } from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import {
  deliveryServiceLink,
  environmentDeploymentLink,
  type DeliveryOverview,
} from '../../entities/delivery/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Panel } from '../../shared/ui'

export function HostReleaseReplicas({
  hostId,
  showTitle = true,
}: {
  hostId: string
  showTitle?: boolean
}) {
  const session = useUnit($session)
  const canList = allows(session, 'project.read') && allows(session, 'application.read')
  const summary = useResource<DeliveryOverview>(
    canList ? '/deployments?vpsId=' + encodeURIComponent(hostId) : null,
    30000,
  )
  if (!canList) return null
  const groups = (summary.data?.applications ?? []).flatMap((application) => {
    const delivery = summary.data?.deliveries[application.id]
    const project = summary.data?.projects.find((item) => item.id === application.projectId)
    return (delivery?.environments ?? []).flatMap((state) => {
      const instances = state.active?.instances.filter((instance) => instance.vpsId === hostId)
      if (!instances?.length) return []
      const env = summary.data?.environments.find((item) => item.id === state.id)
      return [
        {
          name: application.name,
          project: project?.name ?? application.projectId,
          kind: env?.kind,
          instances,
          href: environmentDeploymentLink(application.projectId, application.id, state.id),
        },
      ]
    })
  })
  const loading = summary.loading && !summary.data
  return (
    <Panel title={showTitle ? 'Приложения на сервере' : undefined}>
      <ErrorNotice error={summary.error} retry={summary.reload} stale={!!summary.data} />
      {groups.map(({ name, project, kind, instances, href }) => (
        <section className="vps-workload" key={href}>
          <Link to={href} className="vps-workload-title text-link">
            {name}
            <small>{kind ? project + ' · ' + kind : project}</small>
            <ArrowUpRight size={14} aria-hidden="true" />
          </Link>
          <ul className="vps-workload-list">
            {instances.map((instance) => (
              <li key={instance.id}>
                <Box size={15} aria-hidden="true" />
                <span>
                  <Link className="text-link" to={deliveryServiceLink(href, instance.component)}>
                    {instance.component}
                  </Link>
                  <small>{instance.id}</small>
                </span>
                <code>
                  {instance.ip}:{instance.port}
                </code>
              </li>
            ))}
          </ul>
        </section>
      ))}
      {loading && <Busy />}
      {!loading && !summary.error && !groups.length && (
        <Empty>На этом VPS нет развёрнутых экземпляров доступных приложений.</Empty>
      )}
    </Panel>
  )
}

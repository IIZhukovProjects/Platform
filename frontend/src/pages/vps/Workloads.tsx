import { confirmAction } from '../../shared/ui/Confirmations'
import { ControlButton } from '../../shared/ui/controls'
import { ArrowUpRight, Box } from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import {
  deliveryServiceLink,
  environmentDeploymentLink,
  type DeliveryOverview,
} from '../../entities/delivery/types'
import { OperationReceipt } from '../../entities/operation/ui'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import type { Vps } from '../../shared/api/types'
import {
  Busy,
  CommandFeedback,
  date,
  Empty,
  ErrorNotice,
  Panel,
  Status,
  useCommand,
} from '../../shared/ui'

type ComposeInventory = {
  projects: {
    projectId: string
    containers: { ID?: string; Name?: string; Service: string; State: string }[]
  }[]
  observedAt: number
}

export function HostComposeProjects({
  host,
  root,
  manage = false,
}: {
  host: Vps
  root: string
  manage?: boolean
}) {
  const session = useUnit($session)
  const path = root + '/projects'
  const projects = useResource<ComposeInventory>(path)
  const stop = useCommand()
  const canStop = allows(session, 'vps.command', []) && host.allowedActions.includes('vps.command')
  const visible = projects.data?.projects.filter((project) => manage || project.containers.length)
  if (!manage && projects.data && !visible?.length && !projects.error) return null
  return (
    <Panel
      title="Контейнеры Compose"
      action={
        !manage &&
        canStop &&
        !!visible?.length && (
          <Link className="text-link desktop-control" to={root + '/compose'}>
            Управление
          </Link>
        )
      }
    >
      <ErrorNotice error={projects.error} retry={projects.reload} />
      {projects.loading && !projects.data && <Busy />}
      {!!projects.data && (
        <>
          {visible?.length ? (
            visible.map((project) => (
              <section key={project.projectId} className="vps-workload">
                <div className="vps-workload-title">
                  <h3>{project.projectId}</h3>
                  {manage && canStop && (
                    <ControlButton
                      className="btn danger desktop-control"
                      disabled={stop.busy}
                      onClick={async () => {
                        if (
                          await confirmAction(
                            'Остановить Compose-проект ' + project.projectId + '?',
                          )
                        )
                          void stop.run(
                            path + '/' + encodeURIComponent(project.projectId) + '/down',
                            { method: 'POST', body: {} },
                            true,
                          )
                      }}
                    >
                      Остановить проект
                    </ControlButton>
                  )}
                </div>
                <ul className="vps-workload-list">
                  {project.containers.map((container, index) => (
                    <li key={container.ID ?? container.Name ?? index}>
                      <Box size={15} aria-hidden="true" />
                      <span>
                        <strong>{container.Name || container.Service}</strong>
                        {container.Name && container.Service !== container.Name && (
                          <small>{container.Service}</small>
                        )}
                      </span>
                      <Status value={container.State === 'running' ? 'running' : container.State} />
                    </li>
                  ))}
                </ul>
                {!project.containers.length && <Empty>У проекта нет контейнеров.</Empty>}
              </section>
            ))
          ) : (
            <Empty>Контейнеров в зарегистрированных Compose-проектах нет.</Empty>
          )}
          {!!visible?.length && (
            <small className="vps-inventory-time">Проверено {date(projects.data.observedAt)}</small>
          )}
        </>
      )}
      <CommandFeedback command={stop} />
      <OperationReceipt response={stop.result} />
    </Panel>
  )
}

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

import { confirmAction } from '../../shared/ui/Confirmations'
import { ControlButton } from '../../shared/ui/controls'
import { ArrowUpRight, Box } from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import {
  catalogPath,
  type Application,
  type Environment,
  type Project,
} from '../../entities/catalog/types'
import {
  deliveryRoot,
  deliveryServiceLink,
  environmentDeploymentLink,
  type Delivery,
} from '../../entities/delivery/types'
import { OperationReceipt } from '../../entities/operation/ui'
import { $session, allows } from '../../entities/session/model'
import { $responses, useResource } from '../../shared/api/model'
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

function LoadHostApplication({ id, hostId }: { id: string; hostId: string }) {
  const root = deliveryRoot(id)
  const delivery = useResource<Delivery>(root + '/delivery')
  const onHost = delivery.data?.environments.some((environment) =>
    environment.active?.instances.some((instance) => instance.vpsId === hostId),
  )
  useResource<Environment[]>(onHost ? root + '/environments' : null)
  return null
}

function LoadHostProject({ project, hostId }: { project: Project; hostId: string }) {
  const applications = useResource<Application[]>(
    catalogPath('projects', project.id) + '/applications',
  )
  return (applications.data ?? []).map((application) => (
    <LoadHostApplication key={application.id} id={application.id} hostId={hostId} />
  ))
}

export function HostReleaseReplicas({ hostId }: { hostId: string }) {
  const session = useUnit($session)
  const canList = allows(session, 'project.read') && allows(session, 'application.read')
  const projects = useResource<Project[]>(canList ? '/projects' : null)
  const cache = useUnit($responses)
  if (!canList) return null
  const visible = (projects.data ?? []).filter((project) =>
    allows(session, 'application.read', [project.id]),
  )
  let loading = !projects.data && projects.loading
  let unavailable = Boolean(projects.error)
  const groups = visible.flatMap((project) => {
    const applicationEntry = cache[catalogPath('projects', project.id) + '/applications']
    const applications = applicationEntry?.data as Application[] | undefined
    loading ||= !applications && !applicationEntry?.error
    unavailable ||= Boolean(applicationEntry?.error)
    return (applications ?? []).flatMap((application) => {
      const root = deliveryRoot(application.id)
      const deliveryEntry = cache[root + '/delivery']
      const delivery = deliveryEntry?.data as Delivery | undefined
      loading ||= !delivery && !deliveryEntry?.error
      unavailable ||= Boolean(deliveryEntry?.error)
      return (delivery?.environments ?? []).flatMap((state) => {
        const instances = state.active?.instances.filter((instance) => instance.vpsId === hostId)
        if (!instances?.length) return []
        const envEntry = cache[root + '/environments']
        const env = (envEntry?.data as Environment[] | undefined)?.find(
          (item) => item.id === state.id,
        )
        return [
          {
            name: application.name,
            project: project.name,
            kind: env?.kind,
            instances,
            href: environmentDeploymentLink(project.id, application.id, state.id),
          },
        ]
      })
    })
  })
  return (
    <Panel title="Приложения на сервере">
      {visible.map((project) => (
        <LoadHostProject key={project.id} project={project} hostId={hostId} />
      ))}
      <ErrorNotice error={projects.error} retry={projects.reload} />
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
      {unavailable && !projects.error && <Empty>Часть деплоев недоступна.</Empty>}
      {!loading && !unavailable && !groups.length && (
        <Empty>На этом VPS нет развёрнутых экземпляров доступных приложений.</Empty>
      )}
    </Panel>
  )
}

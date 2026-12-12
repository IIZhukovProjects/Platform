import { ArrowRight, ChevronRight, Layers, Rocket } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import { type Application, type Environment, type Project } from '../../entities/catalog/types'
import {
  deliveryKinds,
  deliveryServiceLink,
  deliveryStepComponent,
  deploymentOperationLink,
  environmentDeploymentLink,
  isDeliveryRunning,
  latestDeliveryOperation,
  operationForEnvironment,
  projectDeploymentLink,
  type DeliveryEnvironment,
  type DeliveryOperation,
} from '../../entities/delivery/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Panel, date } from '../../shared/ui'
import { DeliveryStatus } from './Shared'
import './delivery.css'

type BoardEnvironment = Pick<DeliveryEnvironment, 'id' | 'operationId' | 'needsAttention'> & {
  active: { releaseId: string; instances: { component: string }[] } | null
}
type BoardDelivery = {
  environments: BoardEnvironment[]
  operations: DeliveryOperation[]
  releases: { id: string; commitSha: string }[]
}
type Overview = {
  applications: Application[]
  environments: Environment[]
  deliveries: Record<string, BoardDelivery>
}

type DeliveryRow = {
  application: Application
  environment: Environment
  state?: BoardEnvironment
  operation?: DeliveryOperation
  activeSha?: string
}

export function DeliveryBoard({
  projects,
  projectView = false,
  filter = '',
}: {
  projects: Project[]
  projectView?: boolean
  filter?: string
}) {
  const session = useUnit($session)
  const [poll, setPoll] = useState(30000)
  const path =
    '/deployments' +
    (projectView && projects[0] ? '?projectId=' + encodeURIComponent(projects[0].id) : '')
  const summary = useResource<Overview>(path, poll)
  const running = Object.values(summary.data?.deliveries ?? {}).some((d) =>
    d.operations.some(isDeliveryRunning),
  )
  useEffect(() => setPoll(running ? 5000 : 30000), [running])
  const term = filter.trim().toLocaleLowerCase('ru')
  const visible = projects.filter(
    (project) =>
      allows(session, 'application.read', [project.id]) &&
      (project.name + ' ' + project.slug).toLocaleLowerCase('ru').includes(term),
  )
  const boards = visible.map((project) => {
    const applications = (summary.data?.applications ?? []).filter(
      (a) => a.projectId === project.id,
    )
    const rows: DeliveryRow[] = []
    const builds: { application: Application; operation: DeliveryOperation }[] = []
    const errors: { path: string; error: unknown; label: string }[] = []
    if (summary.error) errors.push({ path, error: summary.error, label: project.name })
    const loading = summary.loading
    for (const application of applications) {
      if (!allows(session, 'application.read', [application.projectId])) continue
      const delivery = summary.data?.deliveries[application.id]
      const environments = summary.data?.environments.filter(
        (e) => e.applicationId === application.id,
      )
      for (const environment of environments ?? []) {
        const state = delivery?.environments.find((item) => item.id === environment.id)
        const operation = delivery && state && operationForEnvironment(delivery, state)
        const activeSha = delivery?.releases.find(
          (release) => release.id === state?.active?.releaseId,
        )?.commitSha
        rows.push({ application, environment, state, operation, activeSha })
      }
      const appBuilds = delivery?.operations.filter((operation) => operation.kind === 'build') ?? []
      const pendingBuilds = appBuilds.filter(isDeliveryRunning)
      const lastBuild = latestDeliveryOperation(appBuilds)
      for (const operation of pendingBuilds.length ? pendingBuilds : lastBuild ? [lastBuild] : [])
        builds.push({ application, operation })
    }
    return { project, rows, builds, errors, loading }
  })
  const attention = boards
    .flatMap(({ project, rows, builds }) => [
      ...rows.flatMap(({ application, environment, operation }) =>
        operation ? [{ project, application, operation, environment }] : [],
      ),
      ...builds.map((build) => ({ project, ...build, environment: undefined })),
    ])
    .filter(
      ({ operation }) =>
        isDeliveryRunning(operation) || ['failed', 'needs_attention'].includes(operation.status),
    )
    .sort((a, b) => {
      const severity = (operation: DeliveryOperation) =>
        operation.status === 'needs_attention' ? 0 : operation.status === 'failed' ? 1 : 2
      return (
        severity(a.operation) - severity(b.operation) ||
        b.operation.createdAt - a.operation.createdAt
      )
    })
  return (
    <>
      {attention.length > 0 && (
        <Panel title="Текущие операции и ошибки" className="delivery-board-attention">
          <ul>
            {attention.map(({ project, application, environment, operation }) => (
              <li key={operation.id}>
                <Link to={deploymentOperationLink(application.id, operation.id)}>
                  <Rocket size={16} aria-hidden="true" />
                  <span>
                    <strong>{deliveryKinds[operation.kind]}</strong>
                    <small>
                      {[!projectView && project.name, application.name, environment?.kind]
                        .filter(Boolean)
                        .join(' · ')}
                    </small>
                  </span>
                  <DeliveryStatus value={operation.status} />
                  <ChevronRight size={15} aria-hidden="true" />
                </Link>
              </li>
            ))}
          </ul>
        </Panel>
      )}
      {boards.length === 0 && (
        <Panel>
          <Empty>{term ? 'Проекты не найдены.' : 'Нет доступных проектов с деплоями.'}</Empty>
        </Panel>
      )}
      {boards.map(({ project, rows, errors, loading }) => (
        <section className="delivery-board-project" key={project.id} aria-label={project.name}>
          {!projectView && (
            <Link className="delivery-board-project-title" to={projectDeploymentLink(project.id)}>
              <Layers size={17} aria-hidden="true" />
              <h2>{project.name}</h2>
              <ArrowRight size={15} aria-hidden="true" />
            </Link>
          )}
          {errors.map((entry) => (
            <div key={entry.path} className="delivery-board-error">
              <span>{entry.label}</span>
              <ErrorNotice error={entry.error} retry={summary.reload} />
            </div>
          ))}
          {loading && !rows.length ? (
            <Busy />
          ) : rows.length > 0 ? (
            <div className="delivery-board-environments">
              {(['prod', 'test'] as const).map((kind) => {
                const matching = rows.filter((row) => row.environment.kind === kind)
                if (!matching.length) return null
                return (
                  <Panel
                    key={kind}
                    title={kind}
                    className={'delivery-board-kind delivery-board-' + kind}
                  >
                    {matching.map((row) => (
                      <ApplicationDelivery
                        key={row.environment.id}
                        row={row}
                        projectView={projectView}
                      />
                    ))}
                  </Panel>
                )
              })}
            </div>
          ) : (
            !errors.length && <Empty>В проекте пока нет окружений приложений.</Empty>
          )}
          {loading && rows.length > 0 && <Busy />}
        </section>
      ))}
    </>
  )
}

function ApplicationDelivery({ row, projectView }: { row: DeliveryRow; projectView: boolean }) {
  const { application, environment, state, activeSha, operation } = row
  const url = environmentDeploymentLink(application.projectId, application.id, environment.id)
  const opUrl = operation && deploymentOperationLink(application.id, operation.id)
  const components = new Map<string, number>()
  const stepsByComponent = new Map<string, NonNullable<DeliveryOperation['steps']>>()
  if (projectView) {
    for (const instance of state?.active?.instances ?? [])
      components.set(instance.component, (components.get(instance.component) ?? 0) + 1)
    for (const step of operation?.steps ?? []) {
      const component = deliveryStepComponent(step)
      if (!component) continue
      if (!components.has(component)) components.set(component, 0)
      const steps = stepsByComponent.get(component) ?? []
      steps.push(step)
      stepsByComponent.set(component, steps)
    }
  }
  return (
    <div className="delivery-board-application">
      <div className="delivery-board-app-heading">
        <Link to={url}>
          {application.name}
          <ChevronRight size={14} aria-hidden="true" />
        </Link>
        {state?.needsAttention ? <DeliveryStatus value="needs_attention" /> : null}
      </div>
      <div className="delivery-board-app-meta">
        {state?.active ? (
          <span>
            Активен <code>{activeSha?.slice(0, 12) ?? state.active.releaseId}</code>
          </span>
        ) : (
          <span>{state ? 'Нет активного релиза' : 'Статус недоступен'}</span>
        )}
        {opUrl && operation ? (
          <Link
            className="delivery-board-op"
            to={opUrl}
            title={date(operation.startedAt ?? operation.createdAt)}
          >
            <span>{deliveryKinds[operation.kind]}</span>
            <DeliveryStatus value={operation.status} />
          </Link>
        ) : (
          state?.operationId && (
            <Link
              className="text-link"
              to={deploymentOperationLink(application.id, state.operationId)}
            >
              Текущая операция
            </Link>
          )
        )}
      </div>
      {components.size > 0 && (
        <ul className="delivery-board-services">
          {[...components].map(([component, count]) => {
            const steps = stepsByComponent.get(component)
            const failure = steps?.some((step) => step.status === 'failed')
            const running = steps?.some((step) => step.status === 'running')
            const ready =
              steps?.filter(
                (step) => step.name.startsWith('readiness/') && step.status === 'succeeded',
              ).length ?? 0
            const status = failure ? 'failed' : running ? 'running' : undefined
            return (
              <li key={component}>
                <Link to={deliveryServiceLink(opUrl && steps?.length ? opUrl : url, component)}>
                  <code>{component}</code>
                  <small>
                    Активных реплик: {count}
                    {ready > 0 && ' · Проверок готовности пройдено: ' + ready}
                  </small>
                  {status && <DeliveryStatus value={status} />}
                  <ChevronRight size={13} aria-hidden="true" />
                </Link>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

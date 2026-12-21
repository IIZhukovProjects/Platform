import { ChevronRight, Rocket } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useUnit } from 'effector-react'
import { Link } from 'react-router-dom'
import {
  catalogPath,
  type Application,
  type Environment,
  type Project,
} from '../../entities/catalog/types'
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
  type DeliveryOverview,
  type DeliveryStateSummary,
  type DeliveryOperation,
} from '../../entities/delivery/types'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Panel } from '../../shared/ui'
import { DeliveryStatus } from './Shared'
import { CancelFailedDelivery } from './CancelFailed'
import './delivery.css'

type DeliveryRow = {
  application: Application
  environment: Environment
  state?: DeliveryStateSummary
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
  const summary = useResource<DeliveryOverview>(path, poll)
  const running = Object.values(summary.data?.deliveries ?? {}).some((d) =>
    d.operations.some(isDeliveryRunning),
  )
  useEffect(() => setPoll(running ? 5000 : 30000), [running])
  const term = filter.trim().toLocaleLowerCase('ru')
  const visible = projects
    .filter(
      (project) =>
        allows(session, 'application.read', [project.id]) &&
        (project.name + ' ' + project.slug).toLocaleLowerCase('ru').includes(term),
    )
    .sort((a, b) => a.name.localeCompare(b.name, 'ru'))
  const boards = visible.map((project) => {
    const applications = (summary.data?.applications ?? [])
      .filter((application) => application.projectId === project.id)
      .sort((a, b) => a.name.localeCompare(b.name, 'ru'))
    const rows: DeliveryRow[] = []
    const builds: { application: Application; operation: DeliveryOperation }[] = []
    for (const application of applications) {
      const delivery = summary.data?.deliveries[application.id]
      const environments = (summary.data?.environments ?? [])
        .filter((environment) => environment.applicationId === application.id)
        .sort((a, b) => a.kind.localeCompare(b.kind))
      for (const environment of environments) {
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
    return { project, applications, rows, builds }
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
      <ErrorNotice error={summary.error} retry={summary.reload} />
      {attention.length > 0 && (
        <Panel title="Текущие операции и ошибки" className="delivery-board-attention">
          <ul>
            {attention.map(({ project, application, environment, operation }) => {
              const context = [
                !projectView && project.name !== application.name && project.name,
                application.name,
                environment?.kind,
              ]
                .filter(Boolean)
                .join(' · ')
              return (
                <li key={operation.id}>
                  <div className="delivery-board-attention-row">
                    <Link to={deploymentOperationLink(application.id, operation.id)}>
                      <Rocket size={16} aria-hidden="true" />
                      <span>
                        <strong>{deliveryKinds[operation.kind]}</strong>
                        <small>{context}</small>
                      </span>
                      <DeliveryStatus value={operation.status} />
                      <ChevronRight size={15} aria-hidden="true" />
                    </Link>
                    <CancelFailedDelivery operation={operation} context={context} />
                  </div>
                </li>
              )
            })}
          </ul>
        </Panel>
      )}
      {boards.length === 0 ? (
        <Panel>
          <Empty>{term ? 'Проекты не найдены.' : 'Нет доступных проектов с деплоями.'}</Empty>
        </Panel>
      ) : !summary.data ? (
        summary.loading && <Busy />
      ) : (
        <div className="delivery-board-list">
          {boards.flatMap(({ project, applications, rows }) =>
            projectView ? (
              applications.length ? (
                applications.map((application) => (
                  <DeploymentGroup
                    key={application.id}
                    title={application.name}
                    to={catalogPath('applications', application.id)}
                    rows={rows.filter((row) => row.application.id === application.id)}
                    projectView
                  />
                ))
              ) : (
                <Panel key={project.id}>
                  <Empty>В проекте пока нет приложений.</Empty>
                </Panel>
              )
            ) : (
              <DeploymentGroup
                key={project.id}
                title={project.name}
                to={projectDeploymentLink(project.id)}
                rows={rows}
              />
            ),
          )}
        </div>
      )}
    </>
  )
}

function DeploymentGroup({
  title,
  to,
  rows,
  projectView = false,
}: {
  title: string
  to: string
  rows: DeliveryRow[]
  projectView?: boolean
}) {
  return (
    <section className="delivery-board-project" aria-label={title}>
      <header className="delivery-board-project-heading">
        <h2>
          <Link to={to}>{title}</Link>
        </h2>
      </header>
      {rows.length ? (
        <ul className="delivery-board-rows">
          {rows.map((row) => (
            <ApplicationDelivery key={row.environment.id} row={row} projectView={projectView} />
          ))}
        </ul>
      ) : (
        <p className="delivery-board-empty">Пока нет окружений</p>
      )}
    </section>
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
    <li className="delivery-board-application">
      <details className="delivery-board-environment">
        <summary className="delivery-board-environment-summary">
          <span className="delivery-board-app-heading">
            {!projectView && <strong>{application.name}</strong>}
            <span className="delivery-board-env" data-environment={environment.kind}>
              {environment.kind}
            </span>
          </span>
          <span className="delivery-board-operation-status">
            {state?.needsAttention ? (
              <DeliveryStatus value="needs_attention" />
            ) : operation &&
              operation.status !== 'succeeded' &&
              operation.status !== 'cancelled' ? (
              <DeliveryStatus value={operation.status} />
            ) : state?.operationId ? (
              <small>Выполняется операция</small>
            ) : state?.suspendedPhase === 'suspended' ? (
              <span className="delivery-board-state">Приостановлено</span>
            ) : state?.active ? (
              <span className="delivery-board-state is-active">Активно</span>
            ) : (
              <span className="delivery-board-state">
                {state ? 'Без релиза' : 'Статус недоступен'}
              </span>
            )}
          </span>
          <ChevronRight size={15} aria-hidden="true" />
        </summary>
        <div className="delivery-board-environment-detail">
          {state?.active && (
            <small className="delivery-board-release">
              Активный коммит <code>{activeSha?.slice(0, 12) ?? state.active.releaseId}</code>
            </small>
          )}
          <Link className="text-link" to={url}>
            Открыть окружение →
          </Link>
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
      </details>
    </li>
  )
}

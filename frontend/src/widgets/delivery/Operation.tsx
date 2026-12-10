import { confirmAction } from '../../shared/ui/Confirmations'
import { ButtonLink, ControlButton } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { ChevronRight, RotateCcw } from 'lucide-react'
import type { Application, Environment } from '../../entities/catalog/types'
import {
  deliveryKinds,
  isDeliveryRunning,
  deliveryRoot,
  deploymentOperationLink,
  deliveryServiceLink,
  deliveryStepComponent,
  environmentDeploymentLink,
  projectDeploymentLink,
  type Delivery,
  type DeliveryOperation,
} from '../../entities/delivery/types'
import { invalidate, useResource } from '../../shared/api/model'
import { Busy, Empty, ErrorNotice, Heading, KV, Panel, date, useCommand } from '../../shared/ui'
import { DeliveryStatus, elapsed, retryable } from './Shared'
import { Pipeline } from './Pipeline'

export function OperationJournal({
  operation,
  compact = false,
  component,
}: {
  operation: DeliveryOperation
  compact?: boolean
  component?: string
}) {
  const link = deploymentOperationLink(operation.applicationId, operation.id)
  const services = Array.from(
    new Set(operation.steps.map(deliveryStepComponent).filter((key): key is string => !!key)),
  )
  return (
    <Panel
      title={component ? 'Граф операции · ' + component : 'Граф операции'}
      action={<DeliveryStatus value={operation.status} />}
    >
      {(compact || component) && (
        <div className="delivery-pipeline-links row-actions">
          {compact && (
            <Link
              className="text-link"
              to={component ? deliveryServiceLink(link, component) : link}
            >
              Открыть операцию
            </Link>
          )}
          {component && (
            <Link className="text-link" to={link}>
              Граф всей выкладки
            </Link>
          )}
        </div>
      )}
      {!compact && services.length > 1 && (
        <nav className="delivery-operation-services" aria-label="Сервисы операции">
          {services.map((service) => (
            <ButtonLink
              className="btn"
              key={service}
              aria-current={component === service ? 'page' : undefined}
              to={deliveryServiceLink(link, service)}
            >
              {service}
            </ButtonLink>
          ))}
        </nav>
      )}
      {operation.error && (
        <p className="delivery-message" role="alert">
          {operation.error}
        </p>
      )}
      <Pipeline operation={operation} component={component} />
    </Panel>
  )
}

export function Recovery({
  operationId,
  applicationId,
  available,
}: {
  operationId: string
  applicationId: string
  available: boolean
}) {
  const command = useCommand()
  const navigate = useNavigate()
  const result = command.result as DeliveryOperation | undefined
  useEffect(() => {
    if (result?.id) navigate(deploymentOperationLink(applicationId, result.id))
  }, [applicationId, navigate, result])
  const retry = retryable(command.error)
  if (!available && !retry) return null
  return (
    <Panel title="Восстановление окружения">
      <div className="form">
        <p className="subtitle">
          Платформа попытается вернуть реплики и маршруты до неудачной выкладки.
        </p>
        <ErrorNotice error={command.error} />
        <ControlButton
          type="button"
          className="btn primary"
          disabled={command.busy}
          onClick={async () => {
            if (retry || (await confirmAction('Запустить восстановление окружения?')))
              void command.run(
                deliveryRoot(applicationId) +
                  '/delivery/operations/' +
                  encodeURIComponent(operationId) +
                  '/recovery',
                { method: 'POST' },
                'delivery:recovery:' + operationId,
              )
          }}
        >
          <RotateCcw />
          {retry ? 'Повторить запрос восстановления' : 'Восстановить окружение'}
        </ControlButton>
      </div>
    </Panel>
  )
}

export function DeliveryOperationDetail({
  applicationId,
  operationId,
}: {
  applicationId: string
  operationId: string
}) {
  const root = deliveryRoot(applicationId)
  const [poll, setPoll] = useState(0)
  const query = useResource<DeliveryOperation>(
    root + '/delivery/operations/' + encodeURIComponent(operationId),
    poll,
  )
  const running = !!query.data && isDeliveryRunning(query.data)
  useEffect(() => setPoll(running ? 5000 : 0), [running])
  const app = useResource<Application>(root)
  const delivery = useResource<Delivery>(
    query.data?.environmentId ? root + '/delivery' : null,
    running ? 5000 : 0,
  )
  const envs = useResource<Environment[]>(query.data?.environmentId ? root + '/environments' : null)
  const operation = query.data
  const observedRunning = useRef(new Set<string>())
  useEffect(() => {
    if (!operation) return
    if (isDeliveryRunning(operation)) observedRunning.current.add(operation.id)
    else if (observedRunning.current.delete(operation.id)) invalidate()
  }, [operation?.id, operation?.status])
  const env = envs.data?.find((e) => e.id === operation?.environmentId)
  const state = delivery.data?.environments.find((e) => e.id === operation?.environmentId)
  const [search] = useSearchParams()
  const component = search.get('service') ?? undefined
  const application = app.data
  const environmentUrl =
    application && operation?.environmentId
      ? environmentDeploymentLink(application.projectId, applicationId, operation.environmentId)
      : undefined
  return (
    <>
      <nav className="delivery-breadcrumb" aria-label="Путь к операции">
        <Link to="/deployments">Деплои</Link>
        {application && (
          <>
            <ChevronRight size={13} aria-hidden="true" />
            <Link to={projectDeploymentLink(application.projectId)}>Деплои проекта</Link>
            <ChevronRight size={13} aria-hidden="true" />
            {environmentUrl ? (
              <Link to={environmentUrl}>
                {application.name} · {env?.kind ?? 'Окружение'}
              </Link>
            ) : (
              <Link to={root + '/delivery?view=builds'}>{application.name}</Link>
            )}
          </>
        )}
        <ChevronRight size={13} aria-hidden="true" />
        <span aria-current="page">{operation ? deliveryKinds[operation.kind] : 'Операция'}</span>
      </nav>
      <Heading
        title={operation ? deliveryKinds[operation.kind] : 'Операция деплоя'}
        subtitle={[app.data?.name, env?.kind].filter(Boolean).join(' · ')}
      />
      <ErrorNotice error={query.error} retry={query.reload} />
      {operation ? (
        <>
          <OperationJournal operation={operation} component={component} />
          <ErrorNotice error={delivery.error} retry={delivery.reload} />
          {delivery.data?.canDeploy && (
            <Recovery
              key={operation.id}
              applicationId={applicationId}
              operationId={operation.id}
              available={
                operation.status === 'needs_attention' &&
                !!state?.needsAttention &&
                state.operationId === operation.id
              }
            />
          )}
          <Panel title="Операция">
            <KV label="ID">
              <code>{operation.id}</code>
            </KV>
            <KV label="В очереди с">{date(operation.createdAt)}</KV>
            <KV label="Длительность">{elapsed(operation.startedAt, operation.finishedAt)}</KV>
            {operation.result?.releaseId && (
              <KV label="Релиз">
                <code>{operation.result.releaseId}</code>
              </KV>
            )}
          </Panel>
        </>
      ) : query.loading ? (
        <Busy />
      ) : (
        <Empty>Операция недоступна</Empty>
      )}
    </>
  )
}

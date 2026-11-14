import { useEffect } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowLeft, RotateCcw } from 'lucide-react'
import type { Application, Environment } from '../../entities/catalog/types'
import {
  deliveryKinds,
  deliveryRoot,
  deploymentOperationLink,
  isDeliveryRunning,
  type Delivery,
  type DeliveryOperation,
} from '../../entities/delivery/types'
import { useResource } from '../../shared/api/model'
import {
  Busy,
  Empty,
  ErrorNotice,
  Heading,
  KV,
  Panel,
  Table,
  date,
  useCommand,
} from '../../shared/ui'
import { DeliveryStatus, elapsed, retryable } from './Shared'

const stepNames: Record<string, string> = {
  checkout: 'Получение исходников',
  toolchain: 'Подготовка codegen',
  validate: 'Проверка манифестов',
  generate: 'Генерация кода',
  tests: 'Тесты',
  build: 'Сборка образов',
  publish: 'Публикация образов',
  manifest: 'Подготовка манифеста релиза',
  release: 'Сохранение релиза',
  'verify-agent-capabilities': 'Проверка агентов VPS',
  'prepare-rollout': 'Подготовка выкладки',
  'private-gateway': 'Внутренний ingress',
  resource: 'Подготовка ресурсов',
  observability: 'Доступ к observability',
  configuration: 'Подготовка конфигурации',
  migrate: 'Миграция',
  initialize: 'Инициализация',
  start: 'Запуск реплики',
  readiness: 'Проверка готовности',
  'route-replica': 'Подключение реплики к маршрутам',
  'route-cutover': 'Переключение маршрутов',
  retire: 'Остановка старой реплики',
  'remove-retired': 'Удаление старой реплики',
  'retire-credentials': 'Отзыв прежних доступов',
  restore: 'Восстановление реплики',
  discard: 'Удаление новой реплики',
  'restore-environment': 'Восстановление окружения',
}

export function OperationJournal({
  operation,
  compact = false,
}: {
  operation: DeliveryOperation
  compact?: boolean
}) {
  return (
    <Panel
      title={compact ? 'Текущая операция' : 'Журнал шагов'}
      action={<DeliveryStatus value={operation.status} />}
    >
      {compact && (
        <KV label={deliveryKinds[operation.kind]}>
          <Link
            className="text-link"
            to={deploymentOperationLink(operation.applicationId, operation.id)}
          >
            Открыть операцию
          </Link>
        </KV>
      )}
      {operation.error && (
        <p className="delivery-message" role="alert">
          {operation.error}
        </p>
      )}
      {operation.steps.length ? (
        <Table
          heads={['Шаг', 'Статус', 'Начало', 'Длительность']}
          rows={operation.steps.map((step) => {
            const [key, ...detail] = step.name.split('/')
            return [
              <span>
                {stepNames[key] ?? key}
                {detail.length > 0 && <small className="secondary">{detail.join(' / ')}</small>}
              </span>,
              <DeliveryStatus value={step.status} />,
              date(step.startedAt),
              elapsed(step.startedAt, step.finishedAt),
            ]
          })}
        />
      ) : (
        <Empty>{isDeliveryRunning(operation) ? 'Ожидает выполнения' : 'Шаги не записаны'}</Empty>
      )}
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
        <button
          type="button"
          className="btn primary"
          disabled={command.busy}
          onClick={() => {
            if (retry || window.confirm('Запустить восстановление окружения?'))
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
        </button>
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
  const query = useResource<DeliveryOperation>(
    root + '/delivery/operations/' + encodeURIComponent(operationId),
    1500,
  )
  const app = useResource<Application>(root)
  const delivery = useResource<Delivery>(
    query.data?.environmentId ? root + '/delivery' : null,
    2500,
  )
  const envs = useResource<Environment[]>(query.data?.environmentId ? root + '/environments' : null)
  const operation = query.data
  const env = envs.data?.find((e) => e.id === operation?.environmentId)
  const state = delivery.data?.environments.find((e) => e.id === operation?.environmentId)
  const back = new URLSearchParams({ application: applicationId })
  if (app.data) back.set('project', app.data.projectId)
  if (operation?.kind === 'build') back.set('view', 'builds')
  if (operation?.environmentId) back.set('environment', operation.environmentId)
  return (
    <>
      <Link className="text-link delivery-back" to={'/deployments?' + back}>
        <ArrowLeft /> Деплои
      </Link>
      <Heading
        title={operation ? deliveryKinds[operation.kind] : 'Операция деплоя'}
        subtitle={[app.data?.name, env?.kind].filter(Boolean).join(' · ')}
      />
      <ErrorNotice error={query.error} retry={query.reload} />
      {operation ? (
        <>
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
          <OperationJournal operation={operation} />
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
        </>
      ) : query.loading ? (
        <Busy />
      ) : (
        <Empty>Операция недоступна</Empty>
      )}
    </>
  )
}

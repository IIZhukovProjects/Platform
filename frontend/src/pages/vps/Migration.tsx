import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useResource } from '../../shared/api/model'
import { values, type Envelope, type Vps } from '../../shared/api/types'
import { Panel, Field, ErrorNotice, Busy, CommandFeedback, useCommand, date } from '../../shared/ui'
import { ControlButton, ControlSelect } from '../../shared/ui/controls'

interface MigrationPlan {
  id: string
  sourceVpsId: string
  targetVpsId: string
  pipeline: 'workloads' | 'infrastructure'
  expiresAt: number
  items: { id: string; kind: string; label: string; method: string; blockers: string[] }[]
  blockers: string[]
  canExecute: boolean
}
interface MigrationOperation {
  id: string
  planId: string
  status: string
  steps: { id: string; label: string; status: string; operationId?: string; message?: string }[]
  error?: string
  remainingSourceConsumers?: string[]
  canDetach: boolean
}
const methods: Record<string, string> = {
  'rolling-with-gateway': 'Перенос реплик и внутреннего шлюза',
  'cold-preserve': 'Перенос с остановкой и сохранением данных',
  'prepare-cutover-drain': 'Подготовка маршрутов, переключение и завершение старых соединений',
  'replace-host-reference': 'Обновление размещения в конфигурации',
  'refresh-data-connections': 'Обновление подключений к данным',
  'dedicated-infrastructure': 'Перенос инфраструктуры отдельным этапом',
}
const statuses: Record<string, string> = {
  queued: 'В очереди',
  running: 'Выполняется',
  succeeded: 'Завершено',
  failed: 'Ошибка',
  pending: 'Ожидает',
  skipped: 'Пропущено',
}
export function VpsMigration({ host }: { host: Vps }) {
  const root = '/vps/' + encodeURIComponent(host.id)
  const [params, setParams] = useSearchParams()
  const operationId = params.get('operation')
  const hosts = useResource<Envelope<Vps>>('/vps?limit=100&preparationState=ready')
  const [target, setTarget] = useState('')
  const [pipeline, setPipeline] = useState<'workloads' | 'infrastructure'>('workloads')
  const [plan, setPlan] = useState<MigrationPlan | null>(null)
  const prepare = useCommand(),
    start = useCommand(),
    retry = useCommand()
  const operation = useResource<MigrationOperation>(
    operationId ? root + '/migrations/' + encodeURIComponent(operationId) : null,
    3000,
  )
  const history = useResource<MigrationOperation[]>(root + '/migrations', 5000)
  useEffect(() => {
    const pending = history.data?.find((item) =>
      ['queued', 'running', 'failed'].includes(item.status),
    )
    if (!operationId && pending) setParams({ operation: pending.id })
  }, [history.data, operationId, setParams])
  const current = operation.data
  const active =
    (!operationId && (history.loading || !!history.error)) ||
    (!!operationId && (!current || ['queued', 'running'].includes(current.status)))
  function showOperation(result: MigrationOperation) {
    setParams({ operation: result.id })
  }
  return (
    <>
      <Panel title="Перенос на другую VPS">
        <p>Данные и образы сохраняются. Исходная VPS не удаляется автоматически.</p>
        <p className="subtitle">
          Сначала переносятся приложения, базы и ingress. Отдельный перенос Platform и observability
          доступен после освобождения сервера от остальных нагрузок.
        </p>
        <p className="subtitle">
          Выключенные приложения останутся выключенными. При смене публичного адреса этап ingress
          может ожидать обновления DNS. Следуйте сообщению этапа, повторно запускать перенос не
          нужно.
        </p>
        <ErrorNotice error={hosts.error} retry={hosts.reload} />
        <ErrorNotice error={history.error} retry={history.reload} />
        {hosts.loading && <Busy />}
        <div className="form">
          <Field label="Целевая VPS">
            <ControlSelect
              value={target}
              disabled={active || prepare.busy || start.busy}
              onChange={(e) => {
                setTarget(e.target.value)
                setPlan(null)
              }}
            >
              <option value="">Выберите сервер</option>
              {values(hosts.data, 'vps')
                .filter((v) => v.id !== host.id && v.preparationState === 'ready')
                .map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.name}
                  </option>
                ))}
            </ControlSelect>
          </Field>
          <Field label="Что переносить">
            <ControlSelect
              value={pipeline}
              disabled={active || prepare.busy || start.busy}
              onChange={(e) => {
                setPipeline(e.target.value as typeof pipeline)
                setPlan(null)
              }}
            >
              <option value="workloads">Приложения, базы, ingress</option>
              <option value="infrastructure">Platform и observability</option>
            </ControlSelect>
          </Field>
          <ControlButton
            className="btn"
            disabled={
              !target || active || prepare.busy || start.busy || host.preparationState !== 'ready'
            }
            onClick={async () => {
              setPlan(null)
              const result = await prepare.run(root + '/migration-plans', {
                method: 'POST',
                body: { targetVpsId: target, pipeline },
              })
              if (result) setPlan(result)
            }}
          >
            Подготовить план
          </ControlButton>
          <CommandFeedback command={prepare} />
        </div>
      </Panel>
      {plan && (
        <Panel title="План переноса">
          <p>
            Действует до {date(plan.expiresAt)}. Перенос может потребовать временной остановки
            сервисов.
          </p>
          <ul>
            {plan.items.map((item) => (
              <li key={item.kind + item.id}>
                <strong>{item.label}</strong> · {methods[item.method] ?? item.method}
                {item.blockers.map((reason, i) => (
                  <p key={i} role="alert">
                    {reason}
                  </p>
                ))}
              </li>
            ))}
          </ul>
          {plan.items.length === 0 && <p>Нагрузок для выбранного переноса не найдено.</p>}
          {plan.blockers.map((reason, i) => (
            <p key={i} role="alert">
              {reason}
            </p>
          ))}
          {!plan.canExecute && (
            <p>Перенос заблокирован. Устраните указанные причины и подготовьте новый план.</p>
          )}
          <ControlButton
            className="btn primary"
            disabled={
              !plan.canExecute ||
              !!plan.blockers.length ||
              plan.items.some((i) => i.blockers.length > 0) ||
              Date.now() / 1000 >= plan.expiresAt ||
              active ||
              start.busy ||
              !!start.result
            }
            onClick={async () => {
              const result = await start.run(
                root + '/migrations',
                { method: 'POST', body: { planId: plan.id } },
                true,
              )
              if (result) showOperation(result)
            }}
          >
            Подтвердить перенос
          </ControlButton>
          <CommandFeedback command={start} />
        </Panel>
      )}
      {!!history.data?.length && (
        <Panel title="История переносов">
          <ul>
            {history.data.map((item) => (
              <li key={item.id}>
                <Link to={root + '/migration?operation=' + encodeURIComponent(item.id)}>
                  {item.id}
                </Link>
                {' · '}
                {statuses[item.status] ?? item.status}
              </li>
            ))}
          </ul>
        </Panel>
      )}
      {operationId && (
        <Panel title="Ход переноса">
          <ErrorNotice error={operation.error} retry={operation.reload} />
          {operation.loading && !current && <Busy />}
          {current && (
            <>
              <p>
                {statuses[current.status] ?? current.status} ·{' '}
                <span className="mono">{current.id}</span>
              </p>
              {current.steps.map((step) => (
                <div key={step.id}>
                  <strong>{step.label}</strong> · {statuses[step.status] ?? step.status}
                  {step.message && <p>{step.message}</p>}
                  {step.operationId && <p className="mono">Операция: {step.operationId}</p>}
                </div>
              ))}
              {current.error && <p role="alert">{current.error}</p>}
              {!!current.remainingSourceConsumers?.length && (
                <>
                  <p>На исходной VPS остаются:</p>
                  <ul>
                    {current.remainingSourceConsumers.map((item) => (
                      <li key={item}>{item}</li>
                    ))}
                  </ul>
                </>
              )}
              {current.status === 'failed' && (
                <ControlButton
                  className="btn"
                  disabled={retry.busy}
                  onClick={async () => {
                    const result = await retry.run(
                      root + '/migrations/' + encodeURIComponent(current.id) + '/retry',
                      { method: 'POST', body: {} },
                      true,
                    )
                    if (result) {
                      showOperation(result)
                      void operation.reload()
                    }
                  }}
                >
                  Продолжить перенос
                </ControlButton>
              )}
              <CommandFeedback command={retry} />
              {current.status === 'succeeded' &&
                (current.canDetach ? (
                  <p>
                    <Link to={root + '/detach'}>Проверить и отсоединить исходную VPS</Link>
                  </p>
                ) : (
                  <p>
                    Отсоединение пока недоступно: на сервере могут оставаться инфраструктура или
                    другие зависимости.
                  </p>
                ))}
            </>
          )}
        </Panel>
      )}
    </>
  )
}

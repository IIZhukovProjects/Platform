import { useEffect } from 'react'
import { useNavigate } from 'react-router-dom'
import type { Application, Environment } from '../../entities/catalog/types'
import {
  deliveryRoot,
  deploymentOperationLink,
  type DeliveryEnvironment,
  type DeliveryOperation,
  type SuspensionPlan,
} from '../../entities/delivery/types'
import { ErrorNotice, Panel, useCommand } from '../../shared/ui'
import { ControlButton } from '../../shared/ui/controls'
import { confirmAction } from '../../shared/ui/Confirmations'

export function Suspensions({
  application,
  environment,
  state,
  allowed,
}: {
  application: Application
  environment: Environment
  state: DeliveryEnvironment
  allowed: boolean
}) {
  const preview = useCommand()
  const mutation = useCommand()
  const navigate = useNavigate()
  const plan = preview.result as SuspensionPlan | undefined
  const operation = mutation.result as DeliveryOperation | undefined
  const suspended = state.suspended
  useEffect(() => {
    if (operation?.id) navigate(deploymentOperationLink(application.id, operation.id))
  }, [application.id, navigate, operation?.id])
  if (!allowed && !suspended) return null
  const root = deliveryRoot(application.id) + '/environments/' + encodeURIComponent(environment.id)
  const blocked = !!state.operationId || state.needsAttention || mutation.busy || preview.busy
  const currentPlan = plan && plan.baseRevision === state.revision && !suspended ? plan : undefined
  return (
    <section className="delivery-suspensions">
      {suspended ? (
        <Panel
          title={
            suspended.phase === 'suspended'
              ? 'Приложение приостановлено'
              : suspended.phase === 'suspending'
                ? 'Приостановка приложения'
                : 'Возобновление приложения'
          }
        >
          <p>
            {suspended.phase === 'suspending'
              ? 'Идёт приостановка.'
              : suspended.phase === 'resuming'
                ? 'Идёт возобновление.'
                : 'Контейнеры остановлены. Данные и резервные копии сохранены.'}
          </p>
          <p>
            Последний коммит: <code>{suspended.commitSha}</code>. Возобновление использует
            сохранённый релиз без новой сборки.
          </p>
          {suspended.data.clusters.map((cluster) => (
            <p key={cluster.id}>
              {cluster.name}:{' '}
              {cluster.stop ? 'выделенный кластер остановлен' : 'общий кластер продолжает работу'}
              {cluster.reason ? ' · ' + cluster.reason : ''}
            </p>
          ))}
          <ControlButton
            type="button"
            className="btn primary"
            disabled={!allowed || blocked || suspended.phase !== 'suspended'}
            onClick={async () => {
              if (await confirmAction('Возобновить приложение из сохранённого релиза?'))
                void mutation.run(
                  root + '/resumptions',
                  {
                    method: 'POST',
                    body: { expectedRevision: state.revision, suspensionId: suspended.id },
                  },
                  'delivery:resume:' + suspended.id + ':' + state.revision,
                )
            }}
          >
            Возобновить приложение
          </ControlButton>
        </Panel>
      ) : (
        state.active && (
          <>
            <ControlButton
              type="button"
              className="btn"
              disabled={blocked}
              onClick={() =>
                void preview.run(root + '/suspension-plans', {
                  method: 'POST',
                  body: { expectedRevision: state.revision },
                })
              }
            >
              Приостановить приложение
            </ControlButton>
            {currentPlan && (
              <Panel title="План приостановки">
                <p>
                  Приложение станет недоступно. До остановки выделенных кластеров Platform создаст
                  резервные копии на VPS или в S3. Тома сохранятся для возобновления.
                </p>
                <p>
                  Релиз <code>{currentPlan.commitSha}</code>
                </p>
                {currentPlan.clusters.map((cluster) => (
                  <p key={cluster.id}>
                    <strong>{cluster.name}</strong> ({cluster.kind}):{' '}
                    {cluster.stop
                      ? 'остановить после резервного копирования'
                      : 'оставить работающим'}
                    {cluster.reason ? ' · ' + cluster.reason : ''}
                  </p>
                ))}
                {currentPlan.warnings.map((warning, index) => (
                  <p role="note" key={index}>
                    {warning}
                  </p>
                ))}
                <ControlButton
                  type="button"
                  className="btn danger"
                  disabled={blocked}
                  onClick={async () => {
                    if (await confirmAction('Приостановить приложение по этому плану?'))
                      void mutation.run(
                        root + '/suspensions',
                        { method: 'POST', body: { planId: currentPlan.id } },
                        'delivery:suspend:' + currentPlan.id,
                      )
                  }}
                >
                  Подтвердить приостановку
                </ControlButton>
                <ControlButton
                  type="button"
                  className="btn"
                  disabled={mutation.busy}
                  onClick={preview.reset}
                >
                  Отмена
                </ControlButton>
              </Panel>
            )}
            {plan && !currentPlan && (
              <p role="status">Окружение изменилось. Подготовьте новый план.</p>
            )}
          </>
        )
      )}
      <ErrorNotice error={preview.error} />
      <ErrorNotice error={mutation.error} />
    </section>
  )
}

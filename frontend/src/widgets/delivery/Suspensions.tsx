import { Dialog } from '@gravity-ui/uikit'
import { Link } from 'react-router-dom'
import type { Application, Environment } from '../../entities/catalog/types'
import {
  deliveryRoot,
  deploymentOperationLink,
  type DeliveryEnvironment,
  type DeliveryOperation,
  type SuspensionPlan,
} from '../../entities/delivery/types'
import { ErrorNotice, Panel, useCommand } from '../../shared/ui'
import { DeliveryStatus } from './Shared'
import { ControlButton } from '../../shared/ui/controls'

export function Suspensions({
  application,
  environment,
  state,
  allowed,
  currentOperation,
}: {
  application: Application
  environment: Environment
  state: DeliveryEnvironment
  allowed: boolean
  currentOperation?: DeliveryOperation
}) {
  const preview = useCommand()
  const mutation = useCommand()
  const plan = preview.result as SuspensionPlan | undefined
  const suspended = state.suspended
  if (!allowed && !suspended) return null
  const root = deliveryRoot(application.id) + '/environments/' + encodeURIComponent(environment.id)
  const blocked = !!state.operationId || state.needsAttention || mutation.busy || preview.busy
  const currentPlan = plan && plan.baseRevision === state.revision && !suspended ? plan : undefined
  const interrupted = !!suspended && state.needsAttention
  const canRetry =
    allowed &&
    interrupted &&
    currentOperation?.id === state.operationId &&
    currentOperation?.status === 'needs_attention' &&
    (currentOperation.kind === 'resume' || currentOperation.kind === 'suspend')
  const paused = suspended?.phase === 'suspended'
  return (
    <section className="delivery-suspensions">
      {suspended ? (
        <Panel
          title="Работа приложения"
          action={interrupted ? <DeliveryStatus value="needs_attention" /> : undefined}
        >
          <div className="form delivery-suspension-body">
            <div className="delivery-suspension-summary">
              <div>
                <h3>
                  {interrupted
                    ? suspended.phase === 'resuming'
                      ? 'Включение прервано'
                      : 'Выключение прервано'
                    : paused
                      ? 'Приложение выключено'
                      : suspended.phase === 'resuming'
                        ? 'Приложение включается'
                        : 'Приложение выключается'}
                </h3>
                <p className="muted">
                  {interrupted
                    ? currentOperation?.error?.includes('Private gateway')
                      ? 'Сбой при подключении приватного шлюза.'
                      : 'Операцию можно продолжить с сохранённого шага.'
                    : 'Сохранённый релиз '}
                  {!interrupted && (
                    <code title={suspended.commitSha}>{suspended.commitSha.slice(0, 12)}</code>
                  )}
                </p>
              </div>
              {canRetry ? (
                <ControlButton
                  type="button"
                  className="btn primary"
                  disabled={mutation.busy}
                  onClick={() =>
                    void mutation.run(
                      deliveryRoot(application.id) +
                        '/suspensions/' +
                        encodeURIComponent(currentOperation.id) +
                        '/retry',
                      { method: 'POST' },
                      'delivery:recovery:' + currentOperation.id,
                    )
                  }
                >
                  Продолжить операцию
                </ControlButton>
              ) : paused && allowed && !blocked ? (
                <ControlButton
                  type="button"
                  className="btn primary"
                  onClick={() =>
                    void mutation.run(
                      root + '/resumptions',
                      {
                        method: 'POST',
                        body: { expectedRevision: state.revision, suspensionId: suspended.id },
                      },
                      'delivery:resume:' + suspended.id + ':' + state.revision,
                    )
                  }
                >
                  Включить приложение
                </ControlButton>
              ) : null}
            </div>
            {paused && !interrupted && suspended.data.clusters.length > 0 && (
              <ul className="delivery-suspension-clusters">
                {suspended.data.clusters.map((cluster) => (
                  <li key={cluster.id}>
                    <span>{cluster.name}</span>
                    <span className="muted">
                      {cluster.stop ? 'Остановлен, данные сохранены' : 'Продолжает работать'}
                    </span>
                  </li>
                ))}
              </ul>
            )}
            {interrupted && state.operationId && (
              <Link
                className="text-link"
                to={deploymentOperationLink(application.id, state.operationId)}
              >
                Журнал операции
              </Link>
            )}
          </div>
        </Panel>
      ) : (
        state.active && (
          <>
            <Panel title="Работа приложения">
              <div className="form delivery-suspension-body">
                <div className="delivery-suspension-summary">
                  <div>
                    <h3>Приложение включено</h3>
                    <p className="muted">При выключении релиз и данные сохранятся.</p>
                  </div>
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
                    Выключить приложение
                  </ControlButton>
                </div>
              </div>
            </Panel>
            {currentPlan && (
              <Dialog
                open
                maxWidth="s"
                fullWidth
                aria-labelledby="delivery-suspension-confirmation"
                onOpenChange={(open) => {
                  if (!open && !mutation.busy) preview.reset()
                }}
              >
                <Dialog.Header
                  caption="Выключить приложение?"
                  id="delivery-suspension-confirmation"
                />
                <Dialog.Body>
                  <p>
                    Приложение станет недоступно. Platform сохранит релиз, тома и свежую резервную
                    копию выделенных кластеров.
                  </p>
                  <ul className="delivery-suspension-clusters">
                    {currentPlan.clusters.map((cluster) => (
                      <li key={cluster.id}>
                        <span>{cluster.name}</span>
                        <span className="muted">
                          {cluster.stop
                            ? 'Остановить после резервного копирования'
                            : 'Оставить работающим'}
                        </span>
                      </li>
                    ))}
                  </ul>
                  {currentPlan.warnings.map((warning, index) => (
                    <p role="note" key={index}>
                      {warning}
                    </p>
                  ))}
                  <ErrorNotice error={mutation.error} />
                </Dialog.Body>
                <Dialog.Footer
                  textButtonApply="Выключить"
                  textButtonCancel="Отмена"
                  propsButtonApply={{
                    view: 'outlined-danger',
                    disabled: blocked,
                    loading: mutation.busy,
                  }}
                  propsButtonCancel={{ disabled: mutation.busy }}
                  onClickButtonCancel={preview.reset}
                  onClickButtonApply={async () => {
                    if (
                      await mutation.run(
                        root + '/suspensions',
                        { method: 'POST', body: { planId: currentPlan.id } },
                        'delivery:suspend:' + currentPlan.id,
                      )
                    )
                      preview.reset()
                  }}
                />
              </Dialog>
            )}
            {plan && !currentPlan && (
              <p role="status">Окружение изменилось. Подготовьте новый план.</p>
            )}
          </>
        )
      )}
      <ErrorNotice error={preview.error} />
      <ErrorNotice error={currentPlan ? undefined : mutation.error} />
    </section>
  )
}

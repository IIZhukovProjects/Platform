import { deploymentOperationLink } from '../../entities/delivery/types'
import { useResource } from '../../shared/api/model'
import { ApiError } from '../../shared/api/client'
import { ErrorNotice, Panel, Status, useCommand } from '../../shared/ui'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ControlButton } from '../../shared/ui/controls'
import { Link } from 'react-router-dom'

type Target = {
  applicationId: string
  applicationName: string
  environmentId: string
  environment: string
}

type SuspensionPlan = {
  revision: string
  items: (Target & {
    planId: string
    clusters: { id: string; name: string; stop: boolean }[]
  })[]
}

type Lifecycle = {
  revision: string
  active: number
  suspended: number
  blocked: boolean
  lastBatch: {
    kind: 'suspend' | 'resume'
    items: (Target & { operationId: string; status: string })[]
  } | null
}

export function ProjectLifecycle({ root }: { root: string }) {
  const path = root + '/delivery-lifecycle'
  const query = useResource<Lifecycle>(path, 5000)
  const preview = useCommand()
  const apply = useCommand()
  const state = query.data
  const draft: SuspensionPlan | undefined = preview.result
  const plan = draft?.revision === state?.revision ? draft : undefined
  const disabled = !!(state?.blocked || query.error || preview.busy || apply.busy)

  if (!state && query.error instanceof ApiError && query.error.status === 404) return null
  if (!state?.active && !state?.suspended && !state?.blocked && !state?.lastBatch && !query.error)
    return null

  return (
    <Panel title="Работа проекта">
      <div className="form project-lifecycle-body">
        <ErrorNotice error={query.error} retry={query.reload} stale={!!state} />
        {state && (
          <>
            <div className="project-lifecycle-summary">
              <dl className="project-lifecycle-counts">
                <div>
                  <dt>Активные окружения</dt>
                  <dd>{state.active}</dd>
                </div>
                <div>
                  <dt>Приостановленные</dt>
                  <dd>{state.suspended}</dd>
                </div>
              </dl>
              <div className="row-actions">
                {state.active > 0 && (
                  <ControlButton
                    className="btn"
                    disabled={disabled}
                    onClick={() => {
                      apply.reset()
                      void preview.run(path + '/suspension-plan', {
                        method: 'POST',
                        body: { revision: state.revision },
                      })
                    }}
                  >
                    Приостановить проект
                  </ControlButton>
                )}
                {state.suspended > 0 && (
                  <ControlButton
                    className="btn primary"
                    disabled={disabled}
                    onClick={async () => {
                      if (
                        !(await confirmAction(
                          'Возобновить все приостановленные окружения проекта?',
                        ))
                      )
                        return
                      preview.reset()
                      await apply.run(
                        path + '/resumptions',
                        { method: 'POST', body: { revision: state.revision } },
                        'project:resume:' + root + ':' + state.revision,
                      )
                      void query.reload()
                    }}
                  >
                    Возобновить проект
                  </ControlButton>
                )}
              </div>
            </div>
            {state.blocked && (
              <p role="status">Дождитесь завершения текущих операций или восстановите их.</p>
            )}
            {plan && (
              <section className="project-lifecycle-details">
                <h3>План приостановки</h3>
                <p>
                  Остановятся перечисленные окружения. Platform сохранит образы и тома, а перед
                  остановкой выделенных баз сделает резервные копии на VPS или в S3. Общие кластеры
                  продолжат работу.
                </p>
                <ul>
                  {plan.items.map((item) => (
                    <li key={item.environmentId}>
                      {item.applicationName} · {item.environment}
                      {item.clusters.length > 0 && (
                        <ul>
                          {item.clusters.map((cluster) => (
                            <li key={cluster.id}>
                              {cluster.name} · {cluster.stop ? 'остановить' : 'оставить работающим'}
                            </li>
                          ))}
                        </ul>
                      )}
                    </li>
                  ))}
                </ul>
                <div className="row-actions">
                  <ControlButton
                    className="btn danger"
                    disabled={disabled}
                    onClick={async () => {
                      if (
                        await apply.run(
                          path + '/suspensions',
                          {
                            method: 'POST',
                            body: {
                              revision: plan.revision,
                              plans: Object.fromEntries(
                                plan.items.map((item) => [item.environmentId, item.planId]),
                              ),
                            },
                          },
                          'project:suspend:' + root + ':' + plan.revision,
                        )
                      )
                        preview.reset()
                      void query.reload()
                    }}
                  >
                    Подтвердить приостановку проекта
                  </ControlButton>
                  <ControlButton className="btn" disabled={apply.busy} onClick={preview.reset}>
                    Отмена
                  </ControlButton>
                </div>
              </section>
            )}
            {draft && !plan && <p role="status">Окружения изменились. Подготовьте новый план.</p>}
            {state.lastBatch && (
              <section className="project-lifecycle-details">
                <h3>{state.lastBatch.kind === 'suspend' ? 'Приостановка' : 'Возобновление'}</h3>
                <ul>
                  {state.lastBatch.items.map((item) => (
                    <li key={item.operationId}>
                      <Link to={deploymentOperationLink(item.applicationId, item.operationId)}>
                        {item.applicationName} · {item.environment}
                      </Link>{' '}
                      <Status value={item.status} />
                    </li>
                  ))}
                </ul>
              </section>
            )}
          </>
        )}
        <ErrorNotice error={preview.error} />
        <ErrorNotice error={apply.error} />
      </div>
    </Panel>
  )
}

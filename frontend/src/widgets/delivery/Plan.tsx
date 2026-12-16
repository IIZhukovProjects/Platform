import { ControlButton, ControlInput } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import { useNavigate } from 'react-router-dom'
import { Play, RefreshCw } from 'lucide-react'
import type { Environment } from '../../entities/catalog/types'
import {
  deliveryRoot,
  deploymentOperationLink,
  hasMigrations,
  imageDigest,
  migrationStepLabel,
  type DeliveryEnvironment,
  type DeliveryOperation,
  type PlacementPlan,
  type Release,
} from '../../entities/delivery/types'
import { ApiError } from '../../shared/api/client'
import type { Vps } from '../../shared/api/types'
import { bytes, date, Empty, ErrorNotice, KV, Panel, Table, useCommand } from '../../shared/ui'
import { HostName, Quotas, retryable } from './Shared'

function PlannedHost({ id, hosts }: { id: string; hosts: Vps[] }) {
  const session = useUnit($session)
  const known = hosts.some((host) => host.id === id)
  const detail = useResource<Vps>(
    !known && allows(session, 'vps.read') ? '/vps/' + encodeURIComponent(id) : null,
  )
  return <HostName id={id} hosts={detail.data ? [...hosts, detail.data] : hosts} />
}

export function DeploymentPlanner({
  applicationId,
  environment,
  state,
  release,
  releases,
  rollback,
  hosts,
  onClose,
}: {
  applicationId: string
  environment: Environment
  state: DeliveryEnvironment
  release: Release
  releases: Release[]
  rollback: boolean
  hosts: Vps[]
  onClose: () => void
}) {
  const heading = useRef<HTMLDivElement>(null)
  const [compatible, setCompatible] = useState(false)
  const [now, setNow] = useState(Date.now() / 1000)
  const preview = useCommand()
  const confirm = useCommand()
  const navigate = useNavigate()
  const root = deliveryRoot(applicationId) + '/environments/' + encodeURIComponent(environment.id)
  const plan = preview.result as PlacementPlan | undefined
  const operation = confirm.result as DeliveryOperation | undefined
  const activeRelease = releases.find((item) => item.id === state.active?.releaseId)
  const requiresSchema =
    plan?.requiresSchemaConfirmation ??
    (!!state.active && (!activeRelease || hasMigrations(release) || hasMigrations(activeRelease)))
  const retry = retryable(confirm.error)
  const busy = preview.busy || confirm.busy
  const blocked = state.needsAttention || !!state.operationId
  const expired = !!plan && plan.expiresAt <= now
  const changed =
    !!plan &&
    (plan.baseRevision !== state.revision ||
      plan.configurationRevision !== state.configurationRevision ||
      plan.schemaCompatible !== compatible)
  const conflict = confirm.error instanceof ApiError && [409, 412].includes(confirm.error.status)

  useEffect(() => {
    heading.current?.scrollIntoView({ block: 'start' })
    heading.current?.focus({ preventScroll: true })
  }, [])
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => window.clearInterval(timer)
  }, [])
  useEffect(() => {
    if (operation?.id) navigate(deploymentOperationLink(applicationId, operation.id))
  }, [applicationId, navigate, operation])

  const migrations =
    plan?.migrationSteps?.map(migrationStepLabel) ??
    Object.entries(release.manifest.components).flatMap(([component, spec]) =>
      Object.entries(spec.resources).flatMap(([resource, binding]) =>
        binding?.migrations ? [component + ' · ' + resource] : [],
      ),
    )
  const before = plan?.previous
  const baseline = releases.find((item) => item.id === before?.releaseId)
  const components = new Set([
    ...Object.keys(release.manifest.components),
    ...(before?.instances.map((item) => item.component) ?? []),
  ])
  const replaced = new Set(
    plan?.placement.flatMap((item) => (item.replaces ? [item.replaces] : [])),
  )
  const retired = before?.instances.filter((item) => !replaced.has(item.id)) ?? []
  const routes = (item?: Release) =>
    item?.manifest.environments[environment.kind]?.ingress.flatMap((host) =>
      host.routes.map(
        (route) =>
          host.hostname +
          route.pathPrefix +
          ' → ' +
          route.target +
          ':' +
          route.port +
          (host.tls === 'automatic' ? ' (HTTPS)' : ' (HTTP)'),
      ),
    ) ?? []
  const beforeRoutes = routes(baseline)
  const nextRoutes = routes(release)
  const routeChanges = [
    ...nextRoutes
      .filter((route) => !beforeRoutes.includes(route))
      .map((route) => ['Добавится', route]),
    ...beforeRoutes
      .filter((route) => !nextRoutes.includes(route))
      .map((route) => ['Будет удалён', route]),
  ]
  return (
    <div
      className="delivery-plan"
      ref={heading}
      tabIndex={-1}
      aria-label={rollback ? 'План отката' : 'План выкладки'}
    >
      <Panel
        title={rollback ? 'План отката' : 'План выкладки'}
        action={
          <ControlButton className="btn" disabled={busy} onClick={onClose}>
            Закрыть
          </ControlButton>
        }
      >
        <KV label="Релиз">
          <code>{release.commitSha}</code>
        </KV>
        <KV label="Окружение">{environment.kind}</KV>
        {plan?.placementMode && (
          <KV label="Выбор серверов">
            {plan.placementMode === 'auto' ? 'Автоматический' : 'Вручную'}
          </KV>
        )}
        {plan?.placementMode === 'auto' && !plan.errors.length && (
          <KV label="Серверы по плану">
            {[...new Set(plan.placement.map((item) => item.vpsId))].map((id) => (
              <span key={id}>
                <PlannedHost id={id} hosts={hosts} />{' '}
              </span>
            ))}
          </KV>
        )}
        {plan?.placementMode === 'auto' && !!plan.errors.length && (
          <p className="form-hint">
            Автоматический подбор не смог разместить все реплики. Проверьте доступность серверов
            приложения и свободные CPU, RAM и диск, затем пересчитайте план.
          </p>
        )}
        <KV label="Миграции">
          {rollback ? (
            'Схема базы сохраняется'
          ) : migrations.length ? (
            <span>{migrations.join(', ')} · перед запуском реплик</span>
          ) : plan?.migrationSteps ? (
            'Нет запланированных миграций'
          ) : (
            'В релизе не заданы'
          )}
        </KV>
        <div className="form">
          {requiresSchema && (
            <fieldset className="delivery-fields">
              <legend>Совместимость схемы PostgreSQL</legend>
              <ControlInput
                type="checkbox"
                checked={compatible}
                disabled={busy || retry}
                onChange={(e) => setCompatible(e.target.checked)}
                className="delivery-check"
              >
                <span>Подтверждаю совместимость схемы с активным и выбранным релизами</span>
              </ControlInput>
            </fieldset>
          )}
          {rollback && (
            <p className="subtitle">
              Откат возвращает образы релиза. Применённая схема БД сохраняется.
            </p>
          )}
          {blocked && (
            <p className="delivery-message" role="status">
              {state.needsAttention
                ? 'Сначала восстановите окружение.'
                : 'Дождитесь завершения текущей операции.'}
            </p>
          )}
          <ErrorNotice error={preview.error} />
          <ErrorNotice error={confirm.error} />
          {plan?.errors.length ? (
            <ul className="delivery-errors" role="alert">
              {plan.errors.map((error, i) => (
                <li key={i}>{error}</li>
              ))}
            </ul>
          ) : null}
          {plan?.placementMode === 'auto' &&
            !!plan.errors.length &&
            !!plan.hostDecisions?.length && (
              <details className="delivery-host-decisions">
                <summary>Почему серверы подходят или недоступны</summary>
                <p className="form-hint">
                  Подходящие кандидаты ещё не означают, что сервер выбран. Итоговое размещение
                  определяется планом.
                </p>
                <Table
                  heads={['Сервер', 'Доступность', 'Причина']}
                  rows={plan.hostDecisions.map((item) => [
                    <PlannedHost id={item.vpsId} hosts={hosts} />,
                    item.eligible ? 'Подходит как кандидат' : 'Недоступен',
                    item.reason,
                  ])}
                />
              </details>
            )}
          {!!plan?.warnings?.length && (
            <ul className="delivery-warnings">
              {plan.warnings.map((warning, index) => (
                <li key={index}>{warning}</li>
              ))}
            </ul>
          )}
          {expired && (
            <p className="delivery-message" role="status">
              Срок действия плана истёк. Рассчитайте новый план.
            </p>
          )}
          {(changed || conflict) && (
            <p className="delivery-message" role="status">
              План нужно пересчитать с актуальной конфигурацией и квотами.
            </p>
          )}
          <div className="row-actions">
            <ControlButton
              className="btn"
              disabled={busy || blocked || retry}
              onClick={() => {
                confirm.reset()
                setNow(Date.now() / 1000)
                void preview.run(root + '/deployment-plans', {
                  method: 'POST',
                  body: { releaseId: release.id, rollback, schemaCompatible: compatible },
                })
              }}
            >
              <RefreshCw />
              {preview.busy ? 'Расчёт…' : plan || conflict ? 'Пересчитать план' : 'Рассчитать план'}
            </ControlButton>
            {plan && (
              <ControlButton
                className="btn primary"
                disabled={
                  busy ||
                  (!retry &&
                    (blocked ||
                      expired ||
                      changed ||
                      conflict ||
                      plan.errors.length > 0 ||
                      (requiresSchema && !compatible)))
                }
                onClick={() =>
                  void confirm.run(
                    root + '/deployments',
                    { method: 'POST', body: { planId: plan.id } },
                    'delivery:deploy:' + plan.id,
                  )
                }
              >
                <Play />
                {confirm.busy
                  ? 'Отправка…'
                  : retry
                    ? 'Повторить запрос'
                    : rollback
                      ? 'Подтвердить откат'
                      : 'Запустить выкладку'}
              </ControlButton>
            )}
          </div>
        </div>
      </Panel>
      {plan && (
        <>
          <Panel title="Изменения релиза">
            <KV label="Активный релиз">
              <code>{baseline?.commitSha ?? before?.releaseId ?? 'Первая выкладка'}</code>
            </KV>
            <KV label="Действует до">{date(plan.expiresAt)}</KV>
            <Table
              heads={['Компонент', 'Реплики', 'Активный digest', 'Новый digest']}
              rows={[...components].map((key) => {
                const current = before?.instances.filter((item) => item.component === key) ?? []
                const next =
                  release.manifest.environments[environment.kind]?.workloads[key]?.instances ?? 0
                const image = release.manifest.components[key]?.image
                return [
                  key,
                  current.length + ' → ' + next,
                  <code className="delivery-digest">
                    {[...new Set(current.map((item) => imageDigest(item.image)))].join(', ') || '—'}
                  </code>,
                  <code className="delivery-digest">{image ? imageDigest(image) : '—'}</code>,
                ]
              })}
            />
            {routeChanges.length > 0 && (
              <Table heads={['Изменение ingress в манифесте', 'Маршрут']} rows={routeChanges} />
            )}
          </Panel>
          {!plan.errors.length && (
            <>
              <Panel title="Размещение новых реплик">
                <Table
                  heads={['Реплика', 'VPS', 'Квоты', 'Заменяемый инстанс']}
                  rows={plan.placement.map((item) => {
                    const previous = before?.instances.find(
                      (instance) => instance.id === item.replaces,
                    )
                    return [
                      item.component + ' #' + (item.ordinal + 1),
                      <PlannedHost id={item.vpsId} hosts={hosts} />,
                      <Quotas quota={item.resources} />,
                      previous ? (
                        <span>
                          <code>{previous.id}</code>
                          <small className="secondary">
                            {previous.ip}:{previous.port}
                          </small>
                        </span>
                      ) : item.replaces ? (
                        <code>{item.replaces}</code>
                      ) : (
                        'Новая реплика'
                      ),
                    ]
                  })}
                />
                {!!retired.length && (
                  <KV label="Будут остановлены без замены">
                    {retired.map((item) => item.id).join(', ')}
                  </KV>
                )}
              </Panel>
              <Panel title="Резервы на время выкладки">
                {Object.keys(plan.reservations).length ? (
                  <Table
                    heads={['VPS', 'CPU, ядер', 'RAM', 'Диск']}
                    rows={Object.entries(plan.reservations).map(([id, quota]) => [
                      <PlannedHost id={id} hosts={hosts} />,
                      Number(quota.cpu.toFixed(3)),
                      bytes(quota.memory),
                      bytes(quota.disk),
                    ])}
                  />
                ) : (
                  <Empty>Дополнительных резервов нет</Empty>
                )}
              </Panel>
            </>
          )}
        </>
      )}
    </div>
  )
}

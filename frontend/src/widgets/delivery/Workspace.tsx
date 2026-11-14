import { useEffect, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { GitCommitHorizontal, Hammer } from 'lucide-react'
import { useUnit } from 'effector-react'
import {
  catalogPath,
  type Application,
  type Environment,
  type Repository,
} from '../../entities/catalog/types'
import {
  deliveryRoot,
  deploymentOperationLink,
  imageDigest,
  isDeliveryRunning,
  previouslyDeployed,
  type Delivery,
  type DeliveryEnvironment,
  type DeliveryOperation,
  type Release,
} from '../../entities/delivery/types'
import type { ProxyPool } from '../../entities/traffic/types'
import { $session, allows } from '../../entities/session/model'
import type { Vps } from '../../shared/api/types'
import { useResource } from '../../shared/api/model'
import {
  Busy,
  Empty,
  ErrorNotice,
  Field,
  KV,
  Panel,
  Table,
  date,
  useCommand,
} from '../../shared/ui'
import { ConfigurationEditor, ConfigurationSummary } from './Configuration'
import { DeploymentPlanner } from './Plan'
import { OperationJournal, Recovery } from './Operation'
import {
  DeliveryStatus,
  elapsed,
  HostName,
  OperationLink,
  Quotas,
  retryable,
  useDeliveryHosts,
} from './Shared'
import './delivery.css'

export function DeliveryWorkspace({ application }: { application: Application }) {
  const root = deliveryRoot(application.id)
  const query = useResource<Delivery>(root + '/delivery', 2000)
  const environments = useResource<Environment[]>(root + '/environments')
  const [search, setSearch] = useSearchParams()
  const requested = search.get('environment')
  const environment =
    environments.data?.find((row) => row.id === requested) ??
    environments.data?.find((row) => row.kind === 'test') ??
    environments.data?.[0]
  const state = query.data?.environments.find((row) => row.id === environment?.id)
  const setEnvironment = (id: string) =>
    setSearch((current) => {
      const next = new URLSearchParams(current)
      next.set('environment', id)
      next.delete('view')
      return next
    })
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      <ErrorNotice error={environments.error} retry={environments.reload} />
      {query.data && environment && state ? (
        <>
          <div className="delivery-context">
            <Field label="Окружение">
              <select value={environment.id} onChange={(e) => setEnvironment(e.target.value)}>
                {environments.data?.map((row) => (
                  <option key={row.id} value={row.id}>
                    {row.kind} · {row.name}
                  </option>
                ))}
              </select>
            </Field>
            {environment.kind === 'prod' && <span className="env prod">prod</span>}
            {!query.data.canDeploy && <span className="secondary">Только чтение</span>}
          </div>
          <EnvironmentContent
            key={environment.id}
            application={application}
            environment={environment}
            state={state}
            delivery={query.data}
            reload={query.reload}
          />
        </>
      ) : query.loading || environments.loading ? (
        <Busy />
      ) : (
        !query.error &&
        !environments.error && (
          <Panel>
            <Empty>У приложения нет окружений</Empty>
          </Panel>
        )
      )}
    </>
  )
}

const views = [
  ['overview', 'Обзор'],
  ['builds', 'Сборки и релизы'],
  ['settings', 'Настройки окружения'],
] as const

function EnvironmentContent({
  application,
  environment,
  state,
  delivery,
  reload,
}: {
  application: Application
  environment: Environment
  state: DeliveryEnvironment
  delivery: Delivery
  reload: ReturnType<typeof useResource<Delivery>>['reload']
}) {
  const [search, setSearch] = useSearchParams()
  const page = views.find(([key]) => key === search.get('view'))?.[0] ?? 'overview'
  const [candidate, setCandidate] = useState<{ id: string; rollback: boolean }>()
  const hosts = useDeliveryHosts()
  const releases = [...delivery.releases].sort((a, b) => b.createdAt - a.createdAt)
  const active = releases.find((r) => r.id === state.active?.releaseId)
  const selected = releases.find((r) => r.id === candidate?.id)
  const operation = delivery.operations.find((row) => row.id === state.operationId)
  const root = deliveryRoot(application.id)
  const current = useResource<DeliveryOperation>(
    state.operationId && !operation
      ? root + '/delivery/operations/' + encodeURIComponent(state.operationId)
      : null,
    2000,
  )
  const activeOperation = operation ?? current.data
  const selectView = (key: string) => {
    setCandidate(undefined)
    setSearch((current) => {
      const next = new URLSearchParams(current)
      if (key === 'overview') next.delete('view')
      else next.set('view', key)
      return next
    })
  }
  return (
    <>
      <nav className="tabs" aria-label="Разделы деплоя">
        {views.map(([key, label]) => (
          <button
            type="button"
            className={'tab delivery-tab ' + (page === key ? 'active' : '')}
            aria-current={page === key ? 'page' : undefined}
            key={key}
            onClick={() => selectView(key)}
          >
            {label}
          </button>
        ))}
      </nav>
      {state.needsAttention && (
        <p className="delivery-message" role="alert">
          Окружение требует восстановления. Новые выкладки заблокированы.
        </p>
      )}
      {page === 'overview' && (
        <>
          <EnvironmentOverview
            application={application}
            environment={environment}
            state={state}
            active={active}
            hosts={hosts.hosts}
            deployedOperation={delivery.operations.find(
              (row) => row.id === state.active?.deploymentId,
            )}
          />
          <ErrorNotice error={current.error} retry={current.reload} />
          {activeOperation ? (
            <>
              <OperationJournal operation={activeOperation} compact />
              {delivery.canDeploy && (
                <Recovery
                  key={activeOperation.id}
                  operationId={activeOperation.id}
                  applicationId={application.id}
                  available={
                    state.needsAttention &&
                    activeOperation.status === 'needs_attention' &&
                    state.operationId === activeOperation.id
                  }
                />
              )}
            </>
          ) : (
            <Panel title="Текущая операция">
              {state.operationId ? (
                <KV label="Операция">
                  <Link
                    className="text-link"
                    to={deploymentOperationLink(application.id, state.operationId)}
                  >
                    {state.operationId}
                  </Link>
                </KV>
              ) : (
                <Empty>Нет выполняющихся операций</Empty>
              )}
            </Panel>
          )}
          <Panel title="История выкладок">
            <Table
              heads={['Операция', 'Начало', 'Релиз', 'Статус', 'Длительность']}
              rows={delivery.operations
                .filter((op) => op.environmentId === environment.id)
                .map((op) => [
                  <OperationLink operation={op} />,
                  date(op.startedAt ?? op.createdAt),
                  <code>
                    {releases.find((r) => r.id === op.result?.releaseId)?.commitSha.slice(0, 12) ??
                      op.result?.releaseId ??
                      '—'}
                  </code>,
                  <DeliveryStatus value={op.status} />,
                  elapsed(op.startedAt, op.finishedAt),
                ])}
            />
          </Panel>
        </>
      )}
      {page === 'settings' &&
        (delivery.canDeploy && delivery.canConfigure ? (
          <ConfigurationEditor
            application={application}
            environment={environment}
            state={state}
            release={releases[0]}
            onReload={async () => {
              const refreshed = await reload()
              return refreshed
                ? (refreshed.data as Delivery).environments.find((row) => row.id === environment.id)
                : undefined
            }}
          />
        ) : (
          <ConfigurationSummary configuration={state.configuration} />
        ))}
      {page === 'builds' && (
        <>
          <Builds application={application} delivery={delivery} />
          <Releases
            delivery={delivery}
            releases={releases}
            environment={environment}
            state={state}
            showPlan={(id, rollback) => setCandidate({ id, rollback })}
          />
          {delivery.canDeploy && candidate && selected && (
            <DeploymentPlanner
              key={selected.id + ':' + candidate.rollback}
              applicationId={application.id}
              environment={environment}
              state={state}
              release={selected}
              releases={releases}
              rollback={candidate.rollback}
              hosts={hosts.hosts}
              onClose={() => setCandidate(undefined)}
            />
          )}
        </>
      )}
    </>
  )
}

function EnvironmentOverview({
  application,
  environment,
  state,
  active,
  hosts,
  deployedOperation,
}: {
  application: Application
  environment: Environment
  state: DeliveryEnvironment
  active?: Release
  hosts: Vps[]
  deployedOperation?: DeliveryOperation
}) {
  const session = useUnit($session)
  const activeState = state.active
  const poolId = deployedOperation?.steps.find((step) => step.name === 'prepare-rollout')?.request
    ?.poolId
  const selectedPoolId = poolId === undefined ? state.configuration?.ingressPoolId : poolId
  const pool = useResource<ProxyPool>(
    selectedPoolId && allows(session, 'traffic.read', [])
      ? catalogPath('traffic/pools', selectedPoolId)
      : null,
    10000,
  )
  const ownedBackends =
    pool.data?.spec.backends.filter(
      (item) =>
        item.applicationId === application.id &&
        item.environmentId === environment.id &&
        item.id.startsWith('delivery_'),
    ) ?? []
  const routes = pool.data?.spec.routes.filter((route) =>
    ownedBackends.some((item) => item.id === route.backendPoolId),
  )
  const declared = active?.manifest.environments[environment.kind]?.ingress ?? []
  const groups = new Map<string, NonNullable<DeliveryEnvironment['active']>['instances']>()
  for (const instance of activeState?.instances ?? []) {
    const group = groups.get(instance.vpsId) ?? []
    group.push(instance)
    groups.set(instance.vpsId, group)
  }
  return (
    <>
      <div className="delivery-overview">
        <Panel
          title="Активный релиз"
          action={
            activeState && (
              <span className="badge">
                <i className="dot" />
                Активен
              </span>
            )
          }
        >
          {activeState ? (
            <>
              <KV label="SHA">
                <code className="delivery-digest">{active?.commitSha ?? '—'}</code>
              </KV>
              <KV label="Релиз">
                <code>{activeState.releaseId}</code>
              </KV>
              <KV label="Ревизия окружения">{state.revision}</KV>
              <KV label="Последняя выкладка">
                <Link
                  className="text-link"
                  to={deploymentOperationLink(application.id, activeState.deploymentId)}
                >
                  Журнал выкладки
                </Link>
              </KV>
            </>
          ) : (
            <Empty>Активного релиза нет</Empty>
          )}
        </Panel>
        <Panel title="Ingress">
          {activeState && (
            <KV label="Внутренний шлюз">
              <code>
                {activeState.gateway.ip}:{activeState.gateway.port}
              </code>
              {' · '}
              <HostName id={activeState.gateway.vpsId} hosts={hosts} />
            </KV>
          )}
          <KV label="Пул">
            {pool.data ? (
              <Link className="text-link" to={catalogPath('traffic', pool.data.id)}>
                {pool.data.spec.name}
              </Link>
            ) : (
              (selectedPoolId ?? '—')
            )}
          </KV>
          {activeState &&
          pool.data &&
          routes?.some((route) =>
            pool.data?.spec.nodes.some((node) => node.bindAddress === route.hostname),
          ) ? (
            <KV label="Публичные адреса">
              {pool.data.spec.nodes.map((node) => (
                <small className="secondary" key={node.vpsId}>
                  <code>
                    http://{node.bindAddress}:{node.httpPort ?? 80}
                  </code>
                </small>
              ))}
            </KV>
          ) : null}
          {activeState && routes?.length ? (
            <Table
              heads={['Публичный маршрут', 'Протокол']}
              rows={routes.map((route) => [
                <code>
                  {route.hostname}
                  {route.pathPrefix}
                </code>,
                route.tls === 'automatic' ? 'HTTPS' : 'HTTP',
              ])}
            />
          ) : activeState && declared.length && !pool.data ? (
            <Table
              heads={['Маршрут из релиза', 'Цель']}
              rows={declared.flatMap((host) =>
                host.routes.map((route) => [
                  <code>
                    {host.hostname}
                    {route.pathPrefix}
                  </code>,
                  route.target + ':' + route.port,
                ]),
              )}
            />
          ) : (
            <Empty>Нет опубликованных маршрутов в доступных данных</Empty>
          )}
        </Panel>
      </div>
      <Panel
        title="Инстансы по VPS"
        action={<span className="secondary">{activeState?.instances.length ?? 0}</span>}
      >
        {groups.size ? (
          [...groups].map(([id, instances]) => (
            <div key={id} className="delivery-instance-group">
              <h3>
                <HostName id={id} hosts={hosts} />
              </h3>
              <Table
                heads={['Компонент', 'Адрес', 'Квоты', 'Образ']}
                rows={instances.map((item) => [
                  <span>
                    {item.component}
                    <small className="secondary mono">{item.id}</small>
                  </span>,
                  <code>
                    {item.ip}:{item.port}
                  </code>,
                  <Quotas quota={item.resources} />,
                  <code title={item.image.reference}>{imageDigest(item.image).slice(0, 19)}…</code>,
                ])}
              />
            </div>
          ))
        ) : (
          <Empty>Инстансов нет</Empty>
        )}
      </Panel>
    </>
  )
}

function Builds({ application, delivery }: { application: Application; delivery: Delivery }) {
  const root = deliveryRoot(application.id)
  const repo = useResource<Repository>(catalogPath('repositories', application.repositoryId))
  const command = useCommand()
  const navigate = useNavigate()
  const build = command.result as DeliveryOperation | undefined
  const operations = delivery.operations.filter((row) => row.kind === 'build')
  const retry = retryable(command.error)
  useEffect(() => {
    if (build?.id) navigate(deploymentOperationLink(application.id, build.id))
  }, [application.id, build, navigate])
  return (
    <Panel
      title="Сборки"
      action={
        delivery.canDeploy && (
          <button
            type="button"
            className="btn primary"
            disabled={command.busy || (!retry && !repo.data)}
            onClick={() =>
              void command.run(
                root + '/builds',
                { method: 'POST' },
                'delivery:build:' + application.id,
              )
            }
          >
            <Hammer />
            {retry ? 'Повторить запрос сборки' : 'Запустить сборку'}
          </button>
        )
      }
    >
      <KV label="Git ref">
        <Link className="text-link" to={root + '/repository'}>
          {repo.data ? repo.data.ref || 'Ветка по умолчанию' : 'Репозиторий'}
        </Link>
      </KV>
      <ErrorNotice error={repo.error} retry={repo.reload} />
      <ErrorNotice error={command.error} />
      <Table
        heads={['Сборка', 'Статус', 'Длительность', 'Релиз']}
        rows={operations.map((op) => {
          const release = delivery.releases.find((item) => item.id === op.result?.releaseId)
          return [
            <Link className="text-link" to={deploymentOperationLink(application.id, op.id)}>
              {date(op.createdAt)}
            </Link>,
            <span>
              <DeliveryStatus value={op.status} />
              {op.error && <small className="secondary">{op.error}</small>}
            </span>,
            elapsed(op.startedAt, op.finishedAt),
            <code>{release?.commitSha.slice(0, 12) ?? op.result?.releaseId ?? '—'}</code>,
          ]
        })}
      />
      {operations.some(isDeliveryRunning) && (
        <p className="delivery-message" role="status">
          Идёт сборка. Подробности доступны в журнале.
        </p>
      )}
    </Panel>
  )
}

function Releases({
  delivery,
  releases,
  environment,
  state,
  showPlan,
}: {
  delivery: Delivery
  releases: Release[]
  environment: Environment
  state: DeliveryEnvironment
  showPlan: (id: string, rollback: boolean) => void
}) {
  const prior = previouslyDeployed(delivery, environment.id)
  const blocked = state.needsAttention || !!state.operationId
  return (
    <Panel title="Релизы">
      <Table
        heads={[
          'Git SHA',
          'Создан',
          'Codegen',
          'Образы',
          ...(delivery.canDeploy ? ['Действия'] : []),
        ]}
        rows={releases.map((release) => {
          const active = state.active?.releaseId === release.id
          const enabled = !!release.manifest.environments[environment.kind]?.enabled
          return [
            <span>
              <code title={release.commitSha}>{release.commitSha.slice(0, 12)}</code>
              {active && (
                <small className="secondary">
                  <GitCommitHorizontal size={13} /> Активен
                </small>
              )}
            </span>,
            date(release.createdAt),
            <code>{release.toolchain.codegenVersion}</code>,
            <details className="delivery-images">
              <summary>{Object.keys(release.manifest.components).length} образа</summary>
              <ul>
                {Object.entries(release.manifest.components).map(([key, component]) => (
                  <li key={key}>
                    {key}
                    <code className="delivery-digest">{imageDigest(component.image)}</code>
                  </li>
                ))}
              </ul>
            </details>,
            ...(delivery.canDeploy
              ? [
                  <div className="row-actions">
                    <button
                      type="button"
                      className="btn"
                      disabled={blocked || !enabled}
                      onClick={() => showPlan(release.id, false)}
                    >
                      План выкладки
                    </button>
                    {state.active && !active && prior.has(release.id) && (
                      <button
                        type="button"
                        className="btn"
                        disabled={blocked || !enabled}
                        onClick={() => showPlan(release.id, true)}
                      >
                        План отката
                      </button>
                    )}
                    {!enabled && <small className="secondary">Окружение отключено</small>}
                  </div>,
                ]
              : []),
          ]
        })}
      />
    </Panel>
  )
}

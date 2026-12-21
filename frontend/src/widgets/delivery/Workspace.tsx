import { ButtonLink, ControlButton } from '../../shared/ui/controls'
import { useEffect, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { GitCommitHorizontal, Hammer, Play } from 'lucide-react'
import { useUnit } from 'effector-react'
import {
  catalogPath,
  type Application,
  type Environment,
  type Repository,
} from '../../entities/catalog/types'
import {
  buildOperationLink,
  deliveryRoot,
  deploymentOperationLink,
  environmentDeploymentLink,
  hasMigrations,
  latestDeliveryOperation,
  migrationStepLabel,
  projectDeploymentLink,
  operationForEnvironment,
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
  Heading,
  KV,
  Panel,
  Table,
  date,
  useCommand,
} from '../../shared/ui'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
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
import { Undeployment } from './Undeployment'
import { Suspensions } from './Suspensions'

export function DeliveryWorkspace({
  application,
  environmentId,
  section,
  showEnvironmentHeading = environmentId !== undefined,
  projectName,
  projectLoading = false,
}: {
  application: Application
  environmentId?: string
  section?: string
  showEnvironmentHeading?: boolean
  projectName?: string
  projectLoading?: boolean
}) {
  const root = deliveryRoot(application.id)
  const [poll, setPoll] = useState(30000)
  const query = useResource<Delivery>(root + '/delivery', poll)
  const running = query.data?.operations.some(isDeliveryRunning) ?? false
  useEffect(() => setPoll(running ? 5000 : 30000), [running])
  const environments = useResource<Environment[]>(root + '/environments')
  const [search, setSearch] = useSearchParams()
  const requestedRelease = search.get('release') ?? undefined
  const requested = environmentId ?? search.get('environment')
  const environment = requested
    ? environments.data?.find((row) => row.id === requested || row.kind === requested)
    : (environments.data?.find((row) => row.kind === 'test') ?? environments.data?.[0])
  const state = query.data?.environments.find((row) => row.id === environment?.id)

  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      <ErrorNotice error={environments.error} retry={environments.reload} />
      {query.data && environment && state ? (
        <EnvironmentContent
          key={
            environment.id +
            ':' +
            (section ?? search.get('view') ?? '') +
            ':' +
            (requestedRelease ?? '')
          }
          application={application}
          environment={environment}
          environments={environments.data ?? []}
          state={state}
          delivery={query.data}
          reload={query.reload}
          section={section ?? search.get('view') ?? undefined}
          component={search.get('service') ?? undefined}
          showEnvironmentHeading={showEnvironmentHeading}
          projectName={projectName}
          projectLoading={projectLoading}
          requestedRelease={requestedRelease}
          clearRequestedRelease={() => {
            setSearch(
              (previous) => {
                const updated = new URLSearchParams(previous)
                updated.delete('release')
                return updated
              },
              { replace: true, preventScrollReset: true },
            )
          }}
        />
      ) : query.loading || environments.loading ? (
        <Busy />
      ) : (
        !query.error &&
        !environments.error && (
          <Panel>
            <Empty>{requested ? 'Окружение недоступно' : 'У приложения нет окружений'}</Empty>
          </Panel>
        )
      )}
    </>
  )
}

const deploymentSections = [
  { key: 'overview', label: 'Обзор' },
  { key: 'builds', label: 'Сборки и релизы' },
  { key: 'history', label: 'История выкладок' },
  { key: 'settings', label: 'Настройки окружения' },
] as const

function EnvironmentContent({
  application,
  environment,
  environments,
  state,
  delivery,
  reload,
  section,
  component,
  showEnvironmentHeading,
  projectName,
  projectLoading,
  requestedRelease,
  clearRequestedRelease,
}: {
  application: Application
  environment: Environment
  environments: Environment[]
  state: DeliveryEnvironment
  delivery: Delivery
  reload: ReturnType<typeof useResource<Delivery>>['reload']
  section?: string
  component?: string
  showEnvironmentHeading: boolean
  projectName?: string
  projectLoading: boolean
  requestedRelease?: string
  clearRequestedRelease: () => void
}) {
  const page = section ?? 'overview'
  const currentSection = deploymentSections.find((item) => item.key === page)
  const url = (view?: (typeof deploymentSections)[number]['key'], target = environment.id) =>
    environmentDeploymentLink(
      application.projectId,
      application.id,
      target,
      view === 'overview' ? undefined : view,
    )
  const [candidate, setCandidate] = useState<{ id: string; rollback: boolean } | undefined>(
    page === 'overview' && requestedRelease ? { id: requestedRelease, rollback: false } : undefined,
  )
  const hosts = useDeliveryHosts()
  const releases = [...delivery.releases].sort((a, b) => b.createdAt - a.createdAt)
  const active = releases.find((r) => r.id === state.active?.releaseId)
  const selected = releases.find(
    (release) =>
      release.id === candidate?.id && release.manifest.environments[environment.kind]?.enabled,
  )
  const newestRelease = releases.find(
    (release) => release.manifest.environments[environment.kind]?.enabled,
  )
  const blocked = state.needsAttention || !!state.operationId || !!state.suspended
  const operation = delivery.operations.find((row) => row.id === state.operationId)
  const root = deliveryRoot(application.id)
  const current = useResource<DeliveryOperation>(
    state.operationId && !operation
      ? root + '/delivery/operations/' + encodeURIComponent(state.operationId)
      : null,
    2000,
  )
  const activeOperation =
    operation ?? (current.data?.id === state.operationId ? current.data : undefined)
  const lastOperation = activeOperation ?? operationForEnvironment(delivery, state)
  const history = delivery.operations
    .filter((item) => item.environmentId === environment.id)
    .sort((a, b) => b.createdAt - a.createdAt)

  const sameProjectName =
    application.name.trim().toLocaleLowerCase('ru') === projectName?.trim().toLocaleLowerCase('ru')
  const releaseAction =
    !delivery.canDeploy || state.suspended || page !== 'overview' ? null : newestRelease ? (
      <ControlButton
        type="button"
        className="btn primary"
        disabled={blocked || !!selected}
        onClick={() => setCandidate({ id: newestRelease.id, rollback: false })}
      >
        <Play size={16} />
        Запустить релиз
      </ControlButton>
    ) : (
      <ButtonLink className="btn primary" to={url('builds')}>
        <Hammer size={16} />К сборке релиза
      </ButtonLink>
    )

  return (
    <>
      {showEnvironmentHeading && (
        <>
          {projectLoading ? (
            <div className="delivery-breadcrumb-placeholder" aria-hidden="true" />
          ) : (
            <PageBreadcrumb
              items={[
                { label: 'Деплои', to: '/deployments' },
                ...(projectName
                  ? [{ label: projectName, to: projectDeploymentLink(application.projectId) }]
                  : []),
                ...(!sameProjectName
                  ? [{ label: application.name, to: deliveryRoot(application.id) }]
                  : []),
                { label: environment.kind, to: url() },
                ...(currentSection && page !== 'overview'
                  ? [{ label: currentSection.label, to: url(currentSection.key) }]
                  : []),
              ]}
            />
          )}
          <Heading title={application.name + ' · ' + environment.kind} actions={releaseAction} />
        </>
      )}
      {(environments.length > 1 || !showEnvironmentHeading) && (
        <nav className="delivery-environment-switch" aria-label="Окружения приложения">
          {environments.map((item) => (
            <ButtonLink
              className="btn"
              key={item.id}
              aria-current={item.id === environment.id ? 'page' : undefined}
              to={url(currentSection?.key, item.id)}
            >
              {item.kind}
            </ButtonLink>
          ))}
        </nav>
      )}
      <div className="delivery-environment-toolbar">
        <nav className="delivery-section-links" aria-label="Разделы окружения">
          {deploymentSections.map(({ key, label }) => (
            <ButtonLink
              className="btn"
              key={key}
              aria-current={page === key ? 'page' : undefined}
              to={url(key)}
            >
              {label}
            </ButtonLink>
          ))}
        </nav>
        {!showEnvironmentHeading && releaseAction}
        {!delivery.canDeploy && <span className="secondary">Только чтение</span>}
        {page === 'overview' && (
          <Undeployment
            application={application}
            environment={environment}
            state={state}
            allowed={delivery.canUndeploy === true && !state.suspended}
          />
        )}
      </div>
      {state.needsAttention ? (
        <p className="delivery-message" role="alert">
          {activeOperation?.kind === 'undeploy'
            ? 'Снятие с эксплуатации прервано. Продолжите эту операцию. Новые выкладки заблокированы.'
            : 'Окружение требует восстановления. Новые выкладки заблокированы.'}
        </p>
      ) : (
        blocked &&
        page === 'overview' &&
        delivery.canDeploy && (
          <p className="delivery-message" role="status">
            Дождитесь завершения текущей операции перед запуском релиза.
          </p>
        )
      )}
      {delivery.canDeploy && !state.suspended && candidate && selected && (
        <DeploymentPlanner
          key={selected.id + ':' + candidate.rollback}
          applicationId={application.id}
          environment={environment}
          state={state}
          release={selected}
          releases={releases}
          rollback={candidate.rollback}
          hosts={hosts.hosts}
          onClose={() => {
            setCandidate(undefined)
            if (requestedRelease) clearRequestedRelease()
          }}
        />
      )}
      {page === 'overview' && (
        <>
          <Suspensions
            application={application}
            environment={environment}
            state={state}
            currentOperation={activeOperation}
            allowed={delivery.canSuspend === true}
          />
          <div className="delivery-overview">
            <section className="delivery-summary-card">
              <h2>Активный релиз</h2>
              {state.active ? (
                <>
                  <dl>
                    <div>
                      <dt>Commit</dt>
                      <dd>
                        <code className="mono">{active?.commitSha.slice(0, 12) ?? '—'}</code>
                      </dd>
                    </div>
                    <div>
                      <dt>Реплики</dt>
                      <dd>{state.active.instances.length}</dd>
                    </div>
                  </dl>
                  <Link
                    className="text-link"
                    to={deploymentOperationLink(application.id, state.active.deploymentId)}
                  >
                    Операция релиза →
                  </Link>
                </>
              ) : (
                <Empty>Активного релиза нет</Empty>
              )}
            </section>
            <section className="delivery-summary-card">
              <h2>{state.operationId ? 'Текущая операция' : 'Последняя выкладка'}</h2>
              {lastOperation ? (
                <>
                  <div className="delivery-summary-status">
                    <OperationLink operation={lastOperation} />
                    <DeliveryStatus value={lastOperation.status} />
                  </div>
                  <dl>
                    <div>
                      <dt>Начало</dt>
                      <dd>{date(lastOperation.startedAt ?? lastOperation.createdAt)}</dd>
                    </div>
                    <div>
                      <dt>Длительность</dt>
                      <dd>{elapsed(lastOperation.startedAt, lastOperation.finishedAt)}</dd>
                    </div>
                  </dl>
                </>
              ) : state.operationId ? (
                <Link
                  className="text-link"
                  to={deploymentOperationLink(application.id, state.operationId)}
                >
                  Открыть операцию →
                </Link>
              ) : (
                <Empty>
                  {state.suspended ? 'Работа приложения приостановлена' : 'Выкладок пока нет'}
                </Empty>
              )}
            </section>
          </div>
          <ReleaseProgress
            operation={lastOperation}
            release={
              releases.find((release) => release.id === lastOperation?.result?.releaseId) ??
              (lastOperation && state.active?.deploymentId === lastOperation.id
                ? active
                : undefined)
            }
            delivery={delivery}
            environmentId={environment.id}
          />
          <ErrorNotice error={current.error} retry={current.reload} />
          {lastOperation && (
            <OperationJournal operation={lastOperation} compact component={component} />
          )}
          {activeOperation && delivery.canDeploy && !state.suspended && (
            <Recovery
              key={activeOperation.id}
              operationId={activeOperation.id}
              applicationId={application.id}
              undeploy={activeOperation.kind === 'undeploy'}
              suspension={activeOperation.kind === 'suspend' || activeOperation.kind === 'resume'}
              available={
                (activeOperation.kind !== 'undeploy' || delivery.canUndeploy === true) &&
                (!['suspend', 'resume'].includes(activeOperation.kind) ||
                  delivery.canSuspend === true) &&
                state.needsAttention &&
                activeOperation.status === 'needs_attention' &&
                state.operationId === activeOperation.id
              }
            />
          )}
          <EnvironmentOverview
            application={application}
            environment={environment}
            state={state}
            active={active}
            hosts={hosts.hosts}
            component={component}
            deployedOperation={delivery.operations.find(
              (row) => row.id === state.active?.deploymentId,
            )}
          />
        </>
      )}
      {page === 'history' && (
        <Panel title="История выкладок">
          <Table
            heads={['Операция', 'Начало', 'Релиз', 'Статус', 'Длительность']}
            rows={history.map((op) => [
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
      )}
      {page === 'settings' &&
        (delivery.canDeploy && delivery.canConfigure && !state.suspended ? (
          <ConfigurationEditor
            placementModes={delivery.placementModes}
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
          <ConfigurationSummary
            configuration={state.configuration}
            projectId={application.projectId}
          />
        ))}
      {!['overview', 'history', 'settings', 'builds'].includes(page) && (
        <Panel>
          <Empty>Раздел недоступен.</Empty>
        </Panel>
      )}
      {page === 'builds' && (
        <>
          <Builds application={application} delivery={delivery} environmentId={environment.id} />
          <Releases
            delivery={delivery}
            releases={releases}
            environment={environment}
            state={state}
            showPlan={(id, rollback) => setCandidate({ id, rollback })}
          />
        </>
      )}
    </>
  )
}

function ReleaseProgress({
  operation,
  release,
  delivery,
  environmentId,
}: {
  operation?: DeliveryOperation
  release?: Release
  delivery: Delivery
  environmentId: string
}) {
  const build = release
    ? delivery.operations.find((item) => item.kind === 'build' && item.id === release.buildId)
    : latestDeliveryOperation(delivery.operations.filter((item) => item.kind === 'build'))
  const migrations = operation?.steps.filter((step) => step.name.startsWith('migrate/')) ?? []
  if (!operation && !build) return null

  let migrationText = 'Шаги миграций отсутствуют в журнале.'
  if (operation?.kind === 'rollback') migrationText = 'При откате схема базы сохраняется.'
  else if (operation?.kind === 'relocate' || operation?.kind === 'reconcile') {
    migrationText = 'Миграции не входят в эту операцию.'
  } else if (release && !hasMigrations(release)) migrationText = 'В релизе нет миграций.'
  else if (operation && isDeliveryRunning(operation)) {
    migrationText = 'Шаги миграций пока не записаны.'
  }

  return (
    <div className="delivery-release-progress">
      {build ? (
        <Panel
          title={release ? 'Сборка релиза' : 'Последняя сборка'}
          action={<DeliveryStatus value={build.status} />}
        >
          <KV label="Запущена">
            <Link
              className="text-link"
              to={buildOperationLink(build.applicationId, build.id, environmentId)}
            >
              {date(build.startedAt ?? build.createdAt)}
            </Link>
          </KV>
        </Panel>
      ) : (
        release &&
        operation && (
          <Panel title="Сборка релиза">
            <KV label="Операция">
              <Link
                className="text-link"
                to={buildOperationLink(operation.applicationId, release.buildId, environmentId)}
              >
                Открыть сборку
              </Link>
            </KV>
          </Panel>
        )
      )}
      {operation && (
        <Panel title="Миграции">
          {migrations.length ? (
            <ul className="delivery-migrations">
              {migrations.map((step, index) => (
                <li key={step.name + ':' + index}>
                  <code>{migrationStepLabel(step.name)}</code>
                  <DeliveryStatus value={step.status} />
                </li>
              ))}
            </ul>
          ) : (
            <Empty>{migrationText}</Empty>
          )}
        </Panel>
      )}
    </div>
  )
}

function EnvironmentOverview({
  application,
  environment,
  state,
  active,
  hosts,
  deployedOperation,
  component,
}: {
  application: Application
  environment: Environment
  state: DeliveryEnvironment
  active?: Release
  hosts: Vps[]
  deployedOperation?: DeliveryOperation
  component?: string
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
    if (component && instance.component !== component) continue
    const group = groups.get(instance.vpsId) ?? []
    group.push(instance)
    groups.set(instance.vpsId, group)
  }
  return (
    <>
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
      <Panel
        title={component ? 'Реплики · ' + component : 'Реплики по VPS'}
        action={
          component ? (
            <Link
              className="text-link"
              to={environmentDeploymentLink(application.projectId, application.id, environment.id)}
            >
              Все сервисы
            </Link>
          ) : (
            <span className="secondary">{activeState?.instances.length ?? 0}</span>
          )
        }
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
          <Empty>
            {component && activeState
              ? 'У компонента нет реплик'
              : 'Текущая версия ещё не развёрнута'}
          </Empty>
        )}
      </Panel>
    </>
  )
}

function Builds({
  application,
  delivery,
  environmentId,
}: {
  application: Application
  delivery: Delivery
  environmentId: string
}) {
  const root = deliveryRoot(application.id)
  const repo = useResource<Repository>(catalogPath('repositories', application.repositoryId))
  const command = useCommand()
  const navigate = useNavigate()
  const build = command.result as DeliveryOperation | undefined
  const operations = delivery.operations.filter((row) => row.kind === 'build')
  const retry = retryable(command.error)
  useEffect(() => {
    if (build?.id) navigate(buildOperationLink(application.id, build.id, environmentId))
  }, [application.id, build, environmentId, navigate])
  return (
    <Panel
      title="Сборки"
      action={
        delivery.canDeploy && (
          <ControlButton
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
          </ControlButton>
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
            <Link
              className="text-link"
              to={buildOperationLink(application.id, op.id, environmentId)}
            >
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
  const blocked = state.needsAttention || !!state.operationId || !!state.suspended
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
                    <ControlButton
                      type="button"
                      className="btn"
                      disabled={blocked || !enabled}
                      onClick={() => showPlan(release.id, false)}
                    >
                      План выкладки
                    </ControlButton>
                    {state.active && !active && prior.has(release.id) && (
                      <ControlButton
                        type="button"
                        className="btn"
                        disabled={blocked || !enabled}
                        onClick={() => showPlan(release.id, true)}
                      >
                        План отката
                      </ControlButton>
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

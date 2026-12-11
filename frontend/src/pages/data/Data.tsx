import { ButtonLink, ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import {
  ArrowRight,
  Plus,
  ChartNoAxesCombined,
  Database,
  History,
  HardDrive,
  KeyRound,
  ChevronRight,
  Settings2,
} from 'lucide-react'
import { ResourceMetrics } from '../../shared/ui/Metrics'
import { useState } from 'react'
import { useNavigate, useParams, useSearchParams, Link } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type {
  DataCluster,
  DataResource,
  BackupTarget,
  BackupPolicy,
  BackupArtifact,
  InfrastructureJob,
} from '../../entities/data/types'
import { dataPath } from '../../entities/data/types'
import { $backupJobs, canRestore, deletingLastCopy, jobActive } from '../../features/backups/model'
import { $responses, useResource } from '../../shared/api/model'
import {
  Heading,
  Empty,
  Panel,
  Table,
  Status,
  Field,
  Submit,
  ErrorNotice,
  Busy,
  KV,
  JsonView,
  date,
  formData,
  useCommand,
} from '../../shared/ui'
import { TargetChoices, TargetForm } from './Targets'
import { RestoreForm } from './Restore'
import './browser.css'
import { clusterUrl, DataBreadcrumb, resourceUrl } from './Navigation'
import { ClusterJobs, InfraReceipt, Warnings } from './Shared'
import { kvAccessMessage } from '../../entities/data/kv'
import { ClusterSetup } from './ClusterSetup'
import { DeactivateCluster } from './DeactivateCluster'

export function DataPage() {
  const session = useUnit($session),
    resource = useResource<DataCluster[]>('/data-clusters')
  const [selected, setSelected] = useState<DataCluster | null>(null)
  const [search, setSearch] = useState('')
  const [engine, setEngine] = useState('')
  const term = search.trim().toLocaleLowerCase('ru')
  const [jobs, responses] = useUnit([$backupJobs, $responses])
  const canDeactivate = allows(session, 'data.cluster.delete', [])
  const deactivations = canDeactivate ? jobs.filter((job) => job.action === 'decommission') : []
  const clusters = (resource.data ?? []).filter((cluster) => cluster.phase !== 'archived')
  const visible = clusters.filter(
    (cluster) =>
      (!engine || cluster.kind === engine) &&
      (cluster.name + ' ' + cluster.description).toLocaleLowerCase('ru').includes(term),
  )
  const hasActions =
    canDeactivate && clusters.some((c) => c.allowedActions.includes('data.cluster.delete'))
  return (
    <>
      <Heading
        title="Данные"
        actions={
          <>
            {(allows(session, 'data.backup-target.read', []) ||
              allows(session, 'data.backup-target.manage', [])) && (
              <ButtonLink className="btn" to="/data/targets">
                Назначения бэкапов
              </ButtonLink>
            )}
            {allows(session, 'data.cluster.create', []) && (
              <ButtonLink iconOnly className="btn primary desktop-control" to="/data/new">
                <Plus />
                Создать кластер
              </ButtonLink>
            )}
          </>
        }
      />
      <ErrorNotice error={resource.error} retry={resource.reload} />
      <Panel>
        <div className="section-filters data-filters">
          <Field label="Поиск">
            <ControlInput
              type="search"
              aria-label="Поиск кластеров"
              value={search}
              placeholder="Название или описание"
              onChange={(event) => setSearch(event.target.value)}
            />
          </Field>
          <Field label="Тип">
            <ControlSelect
              aria-label="Тип кластера"
              value={engine}
              onChange={(event) => setEngine(event.target.value)}
            >
              <option value="">Все типы</option>
              <option value="postgresql">PostgreSQL</option>
              <option value="s3">S3</option>
              <option value="kv">KV</option>
            </ControlSelect>
          </Field>
        </div>
        {!resource.data && resource.loading ? (
          <Busy />
        ) : (
          <Table
            heads={[
              'Кластер',
              'Тип',
              'Профиль',
              'Статус',
              'Управление',
              ...(hasActions ? [''] : []),
            ]}
            rows={visible.map((c) => {
              const job = deactivations.find((j) => j.clusterId === c.id)
              const latest =
                job &&
                (responses[dataPath('data-infra-jobs', job.id)]?.data as
                  InfrastructureJob | undefined)
              const status = latest?.status ?? job?.status
              return [
                <div className="data-catalog-name">
                  {c.kind === 's3' ? (
                    <HardDrive size={16} aria-hidden="true" />
                  ) : (
                    <Database size={16} aria-hidden="true" />
                  )}
                  <span>
                    <Link className="text-link" to={clusterUrl(c.id)}>
                      {c.name}
                    </Link>
                    {c.description && <span className="secondary">{c.description}</span>}
                  </span>
                </div>,
                c.engine,
                c.profile,
                <Status value={c.phase} />,
                c.management === 'managed' ? 'Платформа' : 'Внешний',
                ...(hasActions
                  ? [
                      c.allowedActions.includes('data.cluster.delete') && (
                        <ControlButton
                          type="button"
                          className="btn desktop-control"
                          disabled={Boolean(
                            status && (jobActive(status) || status === 'outcome-unknown'),
                          )}
                          onClick={() => setSelected(c)}
                        >
                          {status && jobActive(status) ? 'Деактивация…' : 'Деактивировать'}
                        </ControlButton>
                      ),
                    ]
                  : []),
              ]
            })}
          />
        )}
      </Panel>
      {deactivations.length > 0 && (
        <Panel title="Задачи деактивации">
          {deactivations.map((job) => (
            <InfraReceipt key={job.id} initial={job} />
          ))}
        </Panel>
      )}
      {canDeactivate && selected && (
        <DeactivateCluster
          cluster={selected}
          onClose={() => setSelected(null)}
          onRefresh={() => {
            setSelected(null)
            void resource.reload()
          }}
        />
      )}
    </>
  )
}
export function DataClusterPage() {
  const { id = '', tab = '' } = useParams()
  return <ClusterCard key={id + '/' + tab} id={id} tab={tab} />
}
function ClusterCard({ id, tab }: { id: string; tab: string }) {
  const session = useUnit($session),
    path = dataPath('data-clusters', id),
    resource = useResource<DataCluster>(path, 15000)
  const canTargets =
    allows(session, 'data.backup-target.read', []) ||
    allows(session, 'data.backup-target.manage', [])
  const cluster = resource.data
  const usesPolicy = tab === 'backups' || tab === 'settings'
  const needsSetup =
    !tab &&
    cluster?.management === 'managed' &&
    ['draft', 'failed', 'stopped'].includes(cluster.phase)
  const targets = useResource<BackupTarget[]>(
    canTargets && (usesPolicy || needsSetup) ? '/backup-targets' : null,
  )
  const read =
    !!cluster &&
    allows(
      session,
      'data.backup.read',
      cluster.bindings.map((b) => b.projectId),
    )
  const policies = useResource<BackupPolicy[]>(
    read && usesPolicy ? path + '/backup-policy' : null,
    30000,
  )
  const policy = policies.data?.[0]
  const postgres = cluster?.kind === 'postgresql'
  const kinds = { postgresql: 'postgresql-database', s3: 's3-bucket', kv: 'kv-namespace' } as const
  const overviewKind = cluster && kinds[cluster.kind]
  const root = clusterUrl(id)
  const overview = !tab || tab === 'resources'
  const backups = tab === 'backups'
  const section = { backups: 'Бэкапы', settings: 'Расписание', metrics: 'Метрики' }[tab]
  if (!cluster)
    return (
      <>
        <ErrorNotice error={resource.error} retry={resource.reload} />
        {resource.loading && <Busy />}
      </>
    )
  return (
    <>
      <DataBreadcrumb
        items={[
          { label: 'Данные', to: '/data' },
          { label: cluster.name, to: tab && !overview ? root : undefined },
          ...(tab && !overview
            ? [
                {
                  label:
                    {
                      backups: 'Бэкапы',
                      resources: 'Ресурсы',
                      settings: 'Расписание',
                      metrics: 'Метрики',
                    }[tab] ?? 'Раздел',
                },
              ]
            : []),
        ]}
      />
      <Heading
        title={section ?? cluster.name}
        subtitle={
          overview ? `${postgres ? 'PostgreSQL' : cluster.engine} · ${cluster.profile}` : undefined
        }
        actions={<Status value={cluster.phase} />}
      />
      <ErrorNotice error={resource.error} retry={resource.reload} />
      {!tab &&
        cluster.management === 'managed' &&
        ['draft', 'failed', 'stopped'].includes(cluster.phase) &&
        allows(session, 'data.cluster.manage', []) && (
          <ClusterSetup cluster={cluster} targets={targets.data ?? []} />
        )}
      {overview && (
        <div className="data-cluster-overview">
          <Resources clusterId={id} kind={overviewKind} />
          <ClusterLinks cluster={cluster} canReadBackups={read} />
        </div>
      )}
      {backups &&
        (read ? (
          <>
            <ErrorNotice error={policies.error} retry={policies.reload} />
            <Warnings values={policy?.warnings} targets={targets.data ?? []} />
            <Backups cluster={cluster} policy={policy} targets={targets.data ?? []} />
          </>
        ) : (
          <Panel>
            <Empty>Нет доступа к бэкапам этого кластера.</Empty>
          </Panel>
        ))}
      {tab === 'settings' && (
        <>
          <Panel title="Ежедневные бэкапы">
            <ErrorNotice error={policies.error} retry={policies.reload} />
            {policies.loading && !policies.data ? (
              <Busy />
            ) : (
              <div>
                <KV label="Расписание">
                  {policy?.enabled
                    ? `Ежедневно в ${String(policy.hour).padStart(2, '0')}:00 · ${policy.timezone}`
                    : 'Отключено'}
                </KV>
                <KV label="Хранение">
                  {policy ? `Последние ${policy.keepLast} в каждом назначении` : 'Не настроено'}
                </KV>
                <KV label="Следующий запуск">{policy?.enabled ? date(policy.nextRunAt) : '—'}</KV>
                <KV label="Назначения">
                  {policy?.targetIds
                    .map((id) => targets.data?.find((target) => target.id === id)?.name ?? id)
                    .join(', ') || '—'}
                </KV>
                <Warnings values={policy?.warnings} targets={targets.data ?? []} />
              </div>
            )}
          </Panel>
          {allows(session, 'data.backup.manage', []) &&
            (canTargets ? (
              <PolicyForm
                key={policy?.id ?? 'new'}
                cluster={cluster}
                policy={policy}
                targets={targets.data ?? []}
              />
            ) : (
              <Panel>
                <p className="empty">Для выбора назначений требуется data.backup-target.manage.</p>
              </Panel>
            ))}
          <ErrorNotice error={targets.error} retry={targets.reload} />
        </>
      )}
      {tab === 'metrics' && <ResourceMetrics path={path + '/prometheus-metrics'} />}
      {tab && !['resources', 'settings', 'metrics', 'backups'].includes(tab) && (
        <Panel>
          <p className="empty">Раздел не найден.</p>
        </Panel>
      )}
      <ClusterJobs clusterId={id} />
    </>
  )
}
function ClusterLinks({
  cluster,
  canReadBackups,
}: {
  cluster: DataCluster
  canReadBackups: boolean
}) {
  const root = clusterUrl(cluster.id)
  const backups = useResource<BackupArtifact[]>(
    canReadBackups ? dataPath('data-clusters', cluster.id) + '/backups' : null,
  )
  const last = backups.data?.reduce<BackupArtifact | undefined>(
    (latest, backup) =>
      !latest || Date.parse(backup.createdAt) > Date.parse(latest.createdAt) ? backup : latest,
    undefined,
  )
  return (
    <div className="data-cluster-links">
      {canReadBackups && (
        <Panel title="Бэкапы">
          <ErrorNotice error={backups.error} retry={backups.reload} />
          {backups.loading && !backups.data ? (
            <Busy />
          ) : last ? (
            <div className="data-latest-backup">
              <span className="secondary">Последний бэкап</span>
              <strong>{date(last.createdAt)}</strong>
              <Status value={last.status} />
            </div>
          ) : (
            backups.data && <Empty>Бэкапов пока нет</Empty>
          )}
          <Link to={root + '/backups'} className="data-section-link">
            <History size={16} /> История бэкапов <ArrowRight size={15} />
          </Link>
          <Link to={root + '/settings'} className="data-section-link">
            <Settings2 size={16} /> Расписание <ArrowRight size={15} />
          </Link>
        </Panel>
      )}
      <Panel>
        <Link to={root + '/metrics'} className="data-section-link">
          <ChartNoAxesCombined size={16} /> Метрики кластера <ArrowRight size={15} />
        </Link>
      </Panel>
    </div>
  )
}

const canBrowse = (row: DataResource) =>
  row.status !== 'archived' &&
  row.allowedActions.some((right) =>
    ['data.content.read', 'data.sql.read', 'data.sql.write'].includes(right),
  )

const canOpenBucket = (row: DataResource, administrator: boolean) =>
  row.status !== 'archived' &&
  (row.allowedActions.includes('data.content.read') ||
    (administrator && Boolean(row.readConnectionId)))

function Resources({
  clusterId,
  kind,
}: {
  clusterId: string
  kind?: 'postgresql-database' | 's3-bucket' | 'kv-namespace'
}) {
  const resource = useResource<DataResource[]>(dataPath('data-clusters', clusterId) + '/resources')
  const session = useUnit($session)
  const administrator = session?.user.platformRole === 'administrator'
  const bucket = kind === 's3-bucket'
  const kv = kind === 'kv-namespace'
  const title = bucket ? 'Бакеты' : kv ? 'Пространства ключей' : 'Базы данных'
  const rows = (resource.data ?? []).filter((row) => row.kind === kind && row.status !== 'archived')
  const Icon = bucket ? HardDrive : kv ? KeyRound : Database
  return (
    <Panel title={title}>
      <ErrorNotice error={resource.error} retry={resource.reload} />
      {resource.loading && !resource.data && <Busy />}
      {resource.data &&
        (rows.length ? (
          <ul className="data-database-list">
            {rows.map((row) => (
              <li key={row.id}>
                <Icon size={17} aria-hidden="true" />
                <div className="data-resource-name">
                  {(bucket ? canOpenBucket(row, administrator) : canBrowse(row)) ? (
                    <Link to={resourceUrl(clusterId, row.id)}>{row.name}</Link>
                  ) : (
                    <span>{row.name}</span>
                  )}
                  {kv && <small className="secondary">Ключи и значения</small>}
                  {bucket && (
                    <small className={row.publicRead ? 'bucket-public' : 'secondary'}>
                      {row.publicRead ? 'Публичное чтение открыто' : 'Публичное чтение закрыто'}
                    </small>
                  )}
                </div>
                {kv ? (
                  <span className="data-resource-tail">
                    {kvAccessMessage(row) ? (
                      <span className="secondary data-resource-state">{kvAccessMessage(row)}</span>
                    ) : (
                      <Status value={row.status} />
                    )}
                    {canBrowse(row) && (
                      <Link
                        className="data-resource-open"
                        aria-label={'Открыть ключи «' + row.name + '»'}
                        to={resourceUrl(clusterId, row.id)}
                      >
                        <ChevronRight size={17} />
                      </Link>
                    )}
                  </span>
                ) : (
                  <Status value={row.status} />
                )}
              </li>
            ))}
          </ul>
        ) : (
          <Empty>Ресурсов пока нет.</Empty>
        ))}
    </Panel>
  )
}
function PolicyForm({
  cluster,
  policy,
  targets,
}: {
  cluster: DataCluster
  policy?: BackupPolicy
  targets: BackupTarget[]
}) {
  const bucketResources = useResource<DataResource[]>('/data-resources')
  const eligibleTargets = targets.filter(
    (t) =>
      t.kind === 'vps' ||
      bucketResources.data?.some((r) => r.id === t.resourceId && r.clusterId !== cluster.id),
  )
  const cmd = useCommand(),
    [selected, setSelected] = useState(policy?.targetIds ?? []),
    [editing, setEditing] = useState(false),
    [creating, setCreating] = useState(false)
  return (
    <>
      {!editing ? (
        <ControlButton
          className="btn desktop-control data-schedule-edit"
          onClick={() => {
            setSelected(policy?.targetIds ?? [])
            setEditing(true)
          }}
        >
          Изменить расписание
        </ControlButton>
      ) : (
        <Panel title="Расписание и назначения" className="desktop-control">
          <form
            className="form"
            onSubmit={async (e) => {
              const d = formData(e)
              const result = await cmd.run(
                dataPath('data-clusters', cluster.id) + '/backup-policy',
                {
                  method: 'PUT',
                  body: {
                    enabled: d.enabled === 'on',
                    hour: Number(d.hour),
                    timezone: d.timezone.trim(),
                    keepLast: Number(d.keepLast),
                    targetIds: selected,
                  },
                },
              )
              if (result) setEditing(false)
            }}
          >
            <ControlInput
              name="enabled"
              type="checkbox"
              defaultChecked={policy?.enabled ?? true}
              className="check-field"
            >
              Ежедневное резервное копирование
            </ControlInput>
            <div className="backup-sizing">
              <Field label="Час запуска">
                <ControlSelect name="hour" defaultValue={policy?.hour ?? 3}>
                  {Array.from({ length: 24 }, (_, h) => (
                    <option key={h} value={h}>
                      {String(h).padStart(2, '0')}:00
                    </option>
                  ))}
                </ControlSelect>
              </Field>
              <Field label="Часовой пояс">
                <TimezoneSelect initial={policy?.timezone} />
              </Field>
              <Field label="Хранить последних">
                <ControlSelect name="keepLast" defaultValue={policy?.keepLast ?? 3}>
                  <option value={2}>2 бэкапа</option>
                  <option value={3}>3 бэкапа</option>
                </ControlSelect>
              </Field>
            </div>
            <TargetChoices targets={eligibleTargets} value={selected} onChange={setSelected} />
            <p className="form-hint">
              Локальный диск разрешён, но не защищает от потери VPS. Несколько каталогов одной VPS
              не являются независимыми копиями.
            </p>
            <ErrorNotice error={cmd.error} />
            <div className="row-actions">
              <ControlButton
                className="btn primary"
                type="submit"
                disabled={cmd.busy || !selected.length}
              >
                {cmd.busy ? 'Сохранение…' : 'Сохранить расписание'}
              </ControlButton>
              <ControlButton
                className="btn"
                type="button"
                onClick={() => {
                  cmd.reset()
                  setEditing(false)
                  setSelected(policy?.targetIds ?? [])
                }}
              >
                Отмена
              </ControlButton>
              <ControlButton className="btn" type="button" onClick={() => setCreating(true)}>
                Создать назначение
              </ControlButton>
            </div>
          </form>
        </Panel>
      )}
      {creating && <TargetForm onClose={() => setCreating(false)} />}
    </>
  )
}
function Backups({
  cluster,
  policy,
  targets,
}: {
  cluster: DataCluster
  policy?: BackupPolicy
  targets: BackupTarget[]
}) {
  const session = useUnit($session),
    navigate = useNavigate(),
    path = dataPath('data-clusters', cluster.id)
  const query = useResource<BackupArtifact[]>(path + '/backups', 15000),
    request = useCommand()
  const [params, setParams] = useSearchParams()
  const selected = params.get('backup')
  const [restoringId, setRestoringId] = useState<string>()
  const current = query.data?.find((b) => b.id === selected)
  const canRequest = allows(
    session,
    'data.backup.request',
    cluster.bindings.map((b) => b.projectId),
  )
  const canManage = allows(session, 'data.backup.manage', []),
    canPlan = allows(session, 'data.restore', []) && allows(session, 'data.cluster.manage', [])
  return (
    <>
      {!selected && (
        <Panel
          title="Точки восстановления"
          action={
            canRequest && (
              <ControlButton
                className="btn primary desktop-control"
                disabled={
                  request.busy ||
                  !policy?.enabled ||
                  !['ready', 'degraded', 'registered'].includes(cluster.phase)
                }
                onClick={() => void request.run(path + '/backups', { method: 'POST' }, true)}
              >
                Создать бэкап
              </ControlButton>
            )
          }
        >
          <ErrorNotice error={request.error} />
          <ErrorNotice error={query.error} retry={query.reload} />
          {!policy?.enabled && (
            <p className="form-hint padded">
              Для ручного запуска включите{' '}
              <Link className="text-link" to={clusterUrl(cluster.id) + '/settings'}>
                расписание бэкапов
              </Link>
              .
            </p>
          )}
          {!query.data && query.loading ? (
            <Busy />
          ) : (
            <Table
              heads={['Точка восстановления', 'Статус', 'Копии', 'Проверен']}
              rows={(query.data ?? []).map((b) => [
                <>
                  <Link
                    className="text-link"
                    to={{ search: '?' + new URLSearchParams({ backup: b.id }) }}
                  >
                    {date(b.createdAt)}
                  </Link>
                  <span className="secondary">{b.id}</span>
                </>,
                <Status value={b.status} />,
                <div className="backup-copy-list">
                  {Object.entries(b.copies).map(([target, status]) => (
                    <div key={target}>
                      <span>{targets.find((t) => t.id === target)?.name ?? target}</span>
                      <Status value={status} />
                    </div>
                  ))}
                </div>,
                date(b.verifiedAt),
              ])}
            />
          )}
        </Panel>
      )}
      {selected && (
        <>
          <ErrorNotice error={query.error} retry={query.reload} />
          <ControlButton
            type="button"
            className="text-link backup-return"
            onClick={() => {
              setParams({})
              setRestoringId(undefined)
            }}
          >
            Все точки восстановления
          </ControlButton>
          {query.loading && !query.data && <Busy />}
          {query.data && !current && (
            <Panel>
              <Empty>Точка восстановления недоступна.</Empty>
            </Panel>
          )}
        </>
      )}
      {current && (
        <Panel title={date(current.createdAt)} action={<Status value={current.status} />}>
          <div>
            <KV label="ID">{current.id}</KV>
            <KV label="Согласованность">
              {current.consistency === 'consistent' ? 'Согласованный' : 'Best effort'}
            </KV>
            <KV label="Последнее восстановление">{date(current.lastRestoreAt)}</KV>
            <KV label="Проверен">{date(current.verifiedAt)}</KV>
            <KV label="Истекает">{date(current.expiresAt)}</KV>
          </div>
          <Copies key={current.id} backup={current} targets={targets} canManage={canManage} />
          <div className="form">
            {canPlan && canRestore(current) && (
              <ControlButton
                className="btn desktop-control"
                onClick={() => setRestoringId(current.id)}
              >
                Восстановить через план
              </ControlButton>
            )}
            <details>
              <summary>Manifest</summary>
              <JsonView value={current.manifest} />
            </details>
          </div>
        </Panel>
      )}
      {current && restoringId === current.id && (
        <RestoreForm
          key={current.id}
          backup={current}
          source={cluster}
          targets={targets}
          onClose={() => setRestoringId(undefined)}
          onApplied={(id) => navigate('/data/' + encodeURIComponent(id))}
        />
      )}
    </>
  )
}
function Copies({
  backup,
  targets,
  canManage,
}: {
  backup: BackupArtifact
  targets: BackupTarget[]
  canManage: boolean
}) {
  const [copyTo, setCopyTo] = useState(''),
    [deleting, setDeleting] = useState<string | null>(null),
    copy = useCommand(),
    remove = useCommand()
  const resources = useResource<DataResource[]>(canManage ? '/data-resources' : null)
  const last = !!deleting && deletingLastCopy(backup, deleting)
  const available = targets.filter(
    (t) =>
      t.status === 'active' &&
      backup.copies[t.id] !== 'verified' &&
      (t.kind === 'vps' ||
        resources.data?.some((r) => r.id === t.resourceId && r.clusterId !== backup.clusterId)),
  )
  return (
    <>
      <Table
        heads={['Назначение', 'Статус', '']}
        rows={Object.entries(backup.copies).map(([id, status]) => [
          targets.find((t) => t.id === id)?.name ?? id,
          <Status value={status} />,
          canManage && status === 'verified' && (
            <ControlButton
              className="text-link text-red desktop-control"
              onClick={() => {
                remove.reset()
                setDeleting(id)
              }}
            >
              Удалить копию
            </ControlButton>
          ),
        ])}
      />
      {canManage && canRestore(backup) && available.length > 0 && (
        <form
          className="form desktop-control"
          onSubmit={async (e) => {
            e.preventDefault()
            await copy.run(
              dataPath('backups', backup.id) + '/copies',
              { method: 'POST', body: { targetId: copyTo } },
              true,
            )
          }}
        >
          <Field label="Копировать в назначение">
            <ControlSelect
              value={copyTo}
              required
              onChange={(e) => {
                copy.reset()
                setCopyTo(e.target.value)
              }}
            >
              <option value="">Выберите назначение</option>
              {available.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.name} · {t.kind}
                </option>
              ))}
            </ControlSelect>
          </Field>
          <ErrorNotice error={copy.error} />
          <Submit busy={copy.busy}>Создать копию</Submit>
        </form>
      )}
      {deleting && (
        <form
          key={deleting + ':' + String(last)}
          className="form backup-delete desktop-control"
          onSubmit={async (e) => {
            const d = formData(e)
            const result = await remove.run(
              dataPath('backups', backup.id) + '/copies',
              {
                method: 'DELETE',
                body: { targetId: deleting, allowLast: d.allowLast === 'on' },
              },
              true,
            )
            if (result) setDeleting(null)
          }}
        >
          <strong>{last ? 'Удаляется последняя verified-копия' : 'Удалить копию бэкапа'}</strong>
          <p>{targets.find((t) => t.id === deleting)?.name ?? deleting}</p>
          <ControlInput name="confirm" type="checkbox" required className="check-field">
            Подтверждаю удаление копии без возможности отмены
          </ControlInput>
          {last && (
            <ControlInput name="allowLast" type="checkbox" required className="check-field">
              Подтверждаю удаление последней копии: восстановление этого бэкапа станет недоступно
            </ControlInput>
          )}
          <ErrorNotice error={remove.error} />
          <div className="row-actions">
            <Submit busy={remove.busy}>Удалить копию</Submit>
            <ControlButton type="button" className="btn" onClick={() => setDeleting(null)}>
              Отмена
            </ControlButton>
          </div>
        </form>
      )}
    </>
  )
}

function TimezoneSelect({ initial }: { initial?: string }) {
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
  const zones = [
    ...new Set([
      'UTC',
      local,
      ...(initial ? [initial] : []),
      ...Intl.supportedValuesOf('timeZone'),
    ]),
  ].sort()
  return (
    <ControlSelect name="timezone" defaultValue={initial ?? local}>
      {zones.map((zone) => (
        <option key={zone} value={zone}>
          {zone}
        </option>
      ))}
    </ControlSelect>
  )
}

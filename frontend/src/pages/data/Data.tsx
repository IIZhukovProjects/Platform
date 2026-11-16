import {
  ArrowRight,
  ChartNoAxesCombined,
  Database,
  History,
  HardDrive,
  Settings2,
} from 'lucide-react'
import { ResourceMetrics } from '../../shared/ui/Metrics'
import { useState } from 'react'
import { useNavigate, useParams, Link } from 'react-router-dom'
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
  Tabs,
  KV,
  JsonView,
  date,
  formData,
  useCommand,
} from '../../shared/ui'
import { TargetChoices, TargetForm } from './Targets'
import { RestoreForm } from './Restore'
import { DataBrowser } from './Browser'
import { clusterUrl, DataBreadcrumb, resourceUrl } from './Navigation'
import { ClusterJobs, InfraReceipt, Warnings } from './Shared'
import { ClusterSetup } from './ClusterSetup'
import { DeactivateCluster } from './DeactivateCluster'

export function DataPage() {
  const session = useUnit($session),
    resource = useResource<DataCluster[]>('/data-clusters')
  const [selected, setSelected] = useState<DataCluster | null>(null)
  const [jobs, responses] = useUnit([$backupJobs, $responses])
  const canDeactivate = allows(session, 'data.cluster.delete', [])
  const deactivations = canDeactivate ? jobs.filter((job) => job.action === 'decommission') : []
  const clusters = (resource.data ?? []).filter((cluster) => cluster.phase !== 'archived')
  const hasActions =
    canDeactivate && clusters.some((c) => c.allowedActions.includes('data.cluster.delete'))
  return (
    <>
      <Heading
        title="Данные"
        subtitle="Кластеры и резервные копии"
        actions={
          <>
            {(allows(session, 'data.backup-target.read', []) ||
              allows(session, 'data.backup-target.manage', [])) && (
              <Link className="btn" to="/data/targets">
                Назначения бэкапов
              </Link>
            )}
            {allows(session, 'data.cluster.create', []) && (
              <Link className="btn primary desktop-control" to="/data/new">
                Создать кластер
              </Link>
            )}
          </>
        }
      />
      <ErrorNotice error={resource.error} retry={resource.reload} />
      <Panel title="Кластеры">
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
            rows={clusters.map((c) => {
              const job = deactivations.find((j) => j.clusterId === c.id)
              const latest =
                job &&
                (responses[dataPath('data-infra-jobs', job.id)]?.data as
                  InfrastructureJob | undefined)
              const status = latest?.status ?? job?.status
              return [
                <>
                  <Link className="text-link" to={clusterUrl(c.id)}>
                    {c.name}
                  </Link>
                  <span className="secondary">{c.description}</span>
                </>,
                c.engine,
                c.profile,
                <Status value={c.phase} />,
                c.management === 'managed' ? 'Платформа' : 'Внешний',
                ...(hasActions
                  ? [
                      c.allowedActions.includes('data.cluster.delete') && (
                        <button
                          type="button"
                          className="btn desktop-control"
                          disabled={Boolean(
                            status && (jobActive(status) || status === 'outcome-unknown'),
                          )}
                          onClick={() => setSelected(c)}
                        >
                          {status && jobActive(status) ? 'Деактивация…' : 'Деактивировать'}
                        </button>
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
    resource = useResource<DataCluster>(path, 5000)
  const canTargets =
    allows(session, 'data.backup-target.read', []) ||
    allows(session, 'data.backup-target.manage', [])
  const targets = useResource<BackupTarget[]>(canTargets ? '/backup-targets' : null)
  const cluster = resource.data
  const read =
    !!cluster &&
    allows(
      session,
      'data.backup.read',
      cluster.bindings.map((b) => b.projectId),
    )
  const policies = useResource<BackupPolicy[]>(read ? path + '/backup-policy' : null, 10000)
  const policy = policies.data?.[0]
  const postgres = cluster?.kind === 'postgresql'
  const objectStorage = cluster?.kind === 's3'
  const overviewKind = postgres ? 'postgresql-database' : objectStorage ? 's3-bucket' : undefined
  const root = clusterUrl(id)
  const overview = overviewKind && (!tab || tab === 'resources')
  const backups = tab === 'backups' || (!tab && !overviewKind)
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
        title={cluster.name}
        subtitle={`${postgres ? 'PostgreSQL' : cluster.engine} · ${cluster.profile}`}
        actions={<Status value={cluster.phase} />}
      />
      <ErrorNotice error={resource.error} retry={resource.reload} />
      {!tab &&
        cluster.management === 'managed' &&
        ['draft', 'failed', 'stopped'].includes(cluster.phase) &&
        allows(session, 'data.cluster.manage', []) && (
          <ClusterSetup cluster={cluster} targets={targets.data ?? []} />
        )}
      {!overviewKind && (
        <Tabs
          items={[
            [root, 'Бэкапы'],
            [root + '/resources', 'Ресурсы'],
            [root + '/settings', 'Настройки'],
            [root + '/metrics', 'Метрики'],
          ]}
        />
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
              <div className="form">
                <KV label="Расписание">
                  {policy?.enabled
                    ? `Ежедневно в ${String(policy.hour).padStart(2, '0')}:00 · ${policy.timezone}`
                    : 'Отключено'}
                </KV>
                <KV label="Хранение">
                  {policy ? `Последние ${policy.keepLast} в каждом назначении` : 'Не настроено'}
                </KV>
                <KV label="Следующий запуск">{policy?.enabled ? date(policy.nextRunAt) : '—'}</KV>
                <div>
                  <strong>Назначения</strong>
                  <ul>
                    {policy?.targetIds.map((t) => (
                      <li key={t}>{targets.data?.find((v) => v.id === t)?.name ?? t}</li>
                    ))}
                  </ul>
                </div>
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
      {tab === 'resources' && !overviewKind && <Resources clusterId={id} />}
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
  kind?: 'postgresql-database' | 's3-bucket'
}) {
  const resource = useResource<DataResource[]>(dataPath('data-clusters', clusterId) + '/resources')
  const [selected, setSelected] = useState<string>()
  const session = useUnit($session)
  const administrator = session?.user.platformRole === 'administrator'
  const current = resource.data?.find((row) => row.id === selected)
  if (kind) {
    const bucket = kind === 's3-bucket'
    const rows = resource.data?.filter((row) => row.kind === kind) ?? []
    const Icon = bucket ? HardDrive : Database
    return (
      <Panel title={bucket ? 'Бакеты' : 'Базы данных'}>
        <ErrorNotice error={resource.error} retry={resource.reload} />
        {resource.loading && !resource.data && <Busy />}
        {resource.data && rows.length > 0 && (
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
                  {bucket && row.status !== 'archived' && (
                    <small className={row.publicRead ? 'bucket-public' : 'secondary'}>
                      {row.publicRead ? 'Публичное чтение открыто' : 'Публичное чтение закрыто'}
                    </small>
                  )}
                </div>
                <Status value={row.status} />
              </li>
            ))}
          </ul>
        )}
        {resource.data && !rows.length && (
          <Empty>{bucket ? 'Нет бакетов' : 'Нет баз данных'}</Empty>
        )}
      </Panel>
    )
  }
  if (current)
    return (
      <DataBrowser key={current.id} resource={current} onClose={() => setSelected(undefined)} />
    )
  return (
    <>
      <Panel title="Ресурсы кластера">
        <ErrorNotice error={resource.error} retry={resource.reload} />
        {!resource.data && resource.loading ? (
          <Busy />
        ) : (
          !resource.error && (
            <Table
              heads={['Название', 'Тип', 'Статус', '']}
              rows={(resource.data ?? []).map((row) => [
                row.name,
                row.kind,
                row.status,
                (row.kind === 's3-bucket' ? canOpenBucket(row, administrator) : canBrowse(row)) &&
                  (['postgresql-database', 's3-bucket'].includes(row.kind) ? (
                    <Link className="btn" to={resourceUrl(clusterId, row.id)}>
                      Открыть данные
                    </Link>
                  ) : (
                    <button type="button" className="btn" onClick={() => setSelected(row.id)}>
                      Открыть данные
                    </button>
                  )),
              ])}
            />
          )
        )}
      </Panel>
    </>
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
      <Panel
        title="Настроить расписание"
        className="desktop-control"
        action={
          !editing && (
            <button
              className="btn"
              onClick={() => {
                setSelected(policy?.targetIds ?? [])
                setEditing(true)
              }}
            >
              Изменить
            </button>
          )
        }
      >
        {editing ? (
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
            <label className="check-field">
              <input name="enabled" type="checkbox" defaultChecked={policy?.enabled ?? true} />
              Ежедневное резервное копирование
            </label>
            <div className="backup-sizing">
              <Field label="Час запуска">
                <select name="hour" defaultValue={policy?.hour ?? 3}>
                  {Array.from({ length: 24 }, (_, h) => (
                    <option key={h} value={h}>
                      {String(h).padStart(2, '0')}:00
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Часовой пояс">
                <TimezoneSelect initial={policy?.timezone} />
              </Field>
              <Field label="Хранить последних">
                <select name="keepLast" defaultValue={policy?.keepLast ?? 3}>
                  <option value={2}>2 бэкапа</option>
                  <option value={3}>3 бэкапа</option>
                </select>
              </Field>
            </div>
            <TargetChoices targets={eligibleTargets} value={selected} onChange={setSelected} />
            <p className="form-hint">
              Локальный диск разрешён, но не защищает от потери VPS. Несколько каталогов одной VPS
              не являются независимыми копиями.
            </p>
            <ErrorNotice error={cmd.error} />
            <div className="row-actions">
              <button className="btn primary" type="submit" disabled={cmd.busy || !selected.length}>
                {cmd.busy ? 'Сохранение…' : 'Сохранить расписание'}
              </button>
              <button
                className="btn"
                type="button"
                onClick={() => {
                  cmd.reset()
                  setEditing(false)
                  setSelected(policy?.targetIds ?? [])
                }}
              >
                Отмена
              </button>
              <button className="btn" type="button" onClick={() => setCreating(true)}>
                Создать назначение
              </button>
            </div>
          </form>
        ) : (
          <div className="form-hint padded">
            Расписание и ротация применяются сервером для каждого выбранного назначения.
          </div>
        )}
      </Panel>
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
  const query = useResource<BackupArtifact[]>(path + '/backups', 5000),
    request = useCommand()
  const [selected, setSelected] = useState<string | null>(null),
    [restoring, setRestoring] = useState(false)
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
      <Panel
        title="Бэкапы"
        action={
          canRequest && (
            <button
              className="btn primary desktop-control"
              disabled={
                request.busy ||
                !policy?.enabled ||
                !['ready', 'degraded', 'registered'].includes(cluster.phase)
              }
              onClick={() => void request.run(path + '/backups', { method: 'POST' }, true)}
            >
              Создать бэкап
            </button>
          )
        }
      >
        <ErrorNotice error={request.error} />
        <ErrorNotice error={query.error} retry={query.reload} />
        {!policy?.enabled && (
          <p className="form-hint padded">
            Для ручного запуска включите политику бэкапов в настройках.
          </p>
        )}
        {!query.data && query.loading ? (
          <Busy />
        ) : (
          <Table
            heads={['Точка восстановления', 'Статус', 'Копии', 'Проверен', '']}
            rows={(query.data ?? []).map((b) => [
              <>
                <button
                  className="text-link"
                  onClick={() => {
                    setSelected(b.id)
                    setRestoring(false)
                  }}
                >
                  {date(b.createdAt)}
                </button>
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
              <button
                className="text-link"
                onClick={() => {
                  setSelected(b.id)
                  setRestoring(false)
                }}
              >
                Открыть
              </button>,
            ])}
          />
        )}
      </Panel>
      {current && (
        <Panel
          title="Точка восстановления"
          action={
            <button
              className="btn"
              onClick={() => {
                setSelected(null)
                setRestoring(false)
              }}
            >
              Закрыть
            </button>
          }
        >
          <div className="form">
            <KV label="ID">{current.id}</KV>
            <KV label="Согласованность">
              {current.consistency === 'consistent' ? 'Согласованный' : 'Best effort'}
            </KV>
            <KV label="Последнее восстановление">{date(current.lastRestoreAt)}</KV>
            <KV label="Проверен">{date(current.verifiedAt)}</KV>
            <KV label="Истекает">{date(current.expiresAt)}</KV>
            <Status value={current.status} />
          </div>
          <Copies key={current.id} backup={current} targets={targets} canManage={canManage} />
          <div className="form">
            {canPlan && canRestore(current) && (
              <button className="btn desktop-control" onClick={() => setRestoring(true)}>
                Восстановить через план
              </button>
            )}
            <details>
              <summary>Manifest</summary>
              <JsonView value={current.manifest} />
            </details>
          </div>
        </Panel>
      )}
      {current && restoring && (
        <RestoreForm
          key={current.id}
          backup={current}
          source={cluster}
          targets={targets}
          onClose={() => setRestoring(false)}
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
            <button
              className="text-link text-red desktop-control"
              onClick={() => {
                remove.reset()
                setDeleting(id)
              }}
            >
              Удалить копию
            </button>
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
            <select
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
            </select>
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
          <label className="check-field">
            <input name="confirm" type="checkbox" required />
            Подтверждаю удаление копии без возможности отмены
          </label>
          {last && (
            <label className="check-field">
              <input name="allowLast" type="checkbox" required />
              Подтверждаю удаление последней копии: восстановление этого бэкапа станет недоступно
            </label>
          )}
          <ErrorNotice error={remove.error} />
          <div className="row-actions">
            <Submit busy={remove.busy}>Удалить копию</Submit>
            <button type="button" className="btn" onClick={() => setDeleting(null)}>
              Отмена
            </button>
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
    <select name="timezone" defaultValue={initial ?? local}>
      {zones.map((zone) => (
        <option key={zone} value={zone}>
          {zone}
        </option>
      ))}
    </select>
  )
}

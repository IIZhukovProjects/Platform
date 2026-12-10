import { DataTable } from '../../shared/ui/DataTable'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { Link, useNavigate } from 'react-router-dom'
import {
  Breadcrumbs,
  Button,
  Card,
  Dialog,
  Icon,
  Label,
  Loader,
  TextInput,
} from '@gravity-ui/uikit'
import {
  ArrowRight,
  ArrowUpRightFromSquare,
  ArrowsRotateRight,
  ChevronRight,
  CircleCheck,
  Code,
  CodeCommit,
  FileCode,
  Gear,
  Layers,
  Magnifier,
  Plus,
  Rocket,
} from '@gravity-ui/icons'
import { $session, allows } from '../../entities/session/model'
import {
  catalogPath,
  type Application,
  type Environment,
  type Project,
  type Repository,
  type Service,
  type SyncJob,
} from '../../entities/catalog/types'
import { environmentDeploymentLink } from '../../entities/delivery/types'
import { useResource } from '../../shared/api/model'
import { useCommand } from '../../shared/api/commands'
import { latestSync, syncActive, useSyncJob } from '../../features/repository-sync/model'
import { ErrorNotice, date } from '../../shared/ui'
import './gravity-application.css'

export function ApplicationOverview({ app }: { app: Application }) {
  const root = catalogPath('applications', app.id),
    session = useUnit($session),
    navigate = useNavigate()
  const project = useResource<Project>(catalogPath('projects', app.projectId))
  const environments = useResource<Environment[]>(root + '/environments')
  const services = useResource<Service[]>(root + '/services', 10000)
  const repo = useResource<Repository>(catalogPath('repositories', app.repositoryId), 10000)
  const history = useResource<SyncJob[]>(
    catalogPath('repositories', app.repositoryId) + '/syncs',
    10000,
  )
  const cmd = useCommand(),
    tracked = useSyncJob(latestSync(history.data ?? [], cmd.result as SyncJob | undefined))
  const [search, setSearch] = useState(''),
    [selected, setSelected] = useState<Service | null>(null)
  const visible =
    services.data?.filter((s) =>
      `${s.name} ${s.key}`.toLowerCase().includes(search.toLowerCase()),
    ) ?? []
  const syncing = cmd.busy || (!!tracked.job && syncActive(tracked.job))
  const canUpdate = allows(session, 'project.update', [app.projectId]),
    canSync = allows(session, 'project.sync', [app.projectId])
  return (
    <div className="ga-page">
      <Breadcrumbs aria-label="Навигация по проекту" onAction={(key) => navigate(String(key))}>
        <Breadcrumbs.Item id="/projects">Проекты</Breadcrumbs.Item>
        <Breadcrumbs.Item id={'/projects/' + app.projectId}>
          {project.data?.name ?? 'Проект'}
        </Breadcrumbs.Item>
        <Breadcrumbs.Item>{app.name}</Breadcrumbs.Item>
      </Breadcrumbs>
      <div className="ga-heading">
        <div className="ga-title">
          <div className="ga-app-symbol">
            <Icon data={Layers} size={24} />
          </div>
          <div>
            <div className="ga-eyebrow">ПРИЛОЖЕНИЕ</div>
            <h1>{app.name}</h1>
          </div>
        </div>
        <div className="ga-heading-actions">
          {canSync && (
            <Button
              size="l"
              view="action"
              loading={syncing}
              onClick={() =>
                void cmd.run(catalogPath('repositories', app.repositoryId) + '/sync', {
                  method: 'POST',
                  body: { force: false },
                })
              }
            >
              <Icon data={ArrowsRotateRight} size={16} />
              Обновить репозиторий
            </Button>
          )}
          {canUpdate && (
            <Button
              size="l"
              view="flat-secondary"
              aria-label="Настройки приложения"
              onClick={() => navigate(root + '/settings')}
            >
              <Icon data={Gear} size={18} />
            </Button>
          )}
        </div>
      </div>
      {app.description && <p className="ga-description">{app.description}</p>}
      {[project, environments, services, repo, history, tracked].map((q, i) => (
        <ErrorNotice key={i} error={q.error} retry={q.reload} />
      ))}
      <ErrorNotice error={cmd.error} />
      <div className="ga-layout">
        <div className="ga-primary">
          <div className="ga-section-heading">
            <h2>Окружения</h2>
            {environments.data && <span className="ga-count">{environments.data.length}</span>}
          </div>
          {environments.loading && !environments.data && <Loader size="s" />}
          <div className="ga-environments">
            {environments.data?.map((env) => (
              <Link
                key={env.id}
                className="ga-env-link"
                to={environmentDeploymentLink(app.projectId, app.id, env.id)}
              >
                <Card className="ga-env" view="outlined">
                  <div className="ga-env-top">
                    <span className={'ga-env-icon ' + env.kind}>
                      <Icon data={Rocket} size={18} />
                    </span>
                    <Icon data={ArrowRight} size={17} />
                  </div>
                  <h3>{env.kind === 'prod' ? 'Production' : 'Test'}</h3>
                  <div className="ga-env-bottom">
                    <span>{env.name}</span>
                    <span className="ga-inline-link">
                      Открыть деплой
                      <Icon data={ChevronRight} size={14} />
                    </span>
                  </div>
                </Card>
              </Link>
            ))}
          </div>
          {environments.data?.length === 0 && (
            <Card className="ga-empty" view="outlined">
              Окружений пока нет
            </Card>
          )}
          <Card className="ga-services" view="outlined">
            <div className="ga-card-heading">
              <div>
                <h2>Сервисы</h2>
                {services.data && <span className="ga-count">{services.data.length}</span>}
              </div>
              {canUpdate && (
                <Button view="flat" size="m" onClick={() => navigate(root + '/services')}>
                  <Icon data={Plus} size={16} />
                  Управление
                </Button>
              )}
            </div>
            <div className="ga-table-tools">
              <TextInput
                size="m"
                placeholder="Найти сервис"
                aria-label="Найти сервис"
                value={search}
                onUpdate={setSearch}
                hasClear
                startContent={<Icon data={Magnifier} size={16} />}
              />
            </div>
            {services.loading && !services.data ? (
              <div className="ga-empty">
                <Loader size="s" />
              </div>
            ) : (
              <DataTable
                data={visible}
                responsive={false}
                className="ga-table-scroll"
                emptyContent={search ? 'Сервисы не найдены' : 'Сервисов пока нет'}
                columns={[
                  {
                    id: 'name',
                    header: 'Сервис',
                    cell: ({ row: { original: s } }) => (
                      <Button
                        className="ga-service-open"
                        view="flat"
                        onClick={() => setSelected(s)}
                      >
                        <span className="ga-service-symbol">
                          <Icon data={s.source === 'manifest' ? FileCode : Code} size={18} />
                        </span>
                        <span>
                          {s.name}
                          <small>{s.sourcePath ?? s.key}</small>
                        </span>
                      </Button>
                    ),
                  },
                  {
                    id: 'source',
                    header: 'Источник',
                    cell: ({ row: { original: s } }) => (
                      <Label size="xs" theme="normal">
                        {s.source === 'manifest' ? 'service.yaml' : 'Ручной'}
                      </Label>
                    ),
                  },
                  {
                    id: 'status',
                    header: 'Состояние',
                    cell: ({ row: { original: s } }) => (
                      <Label
                        size="xs"
                        theme={s.discoveryStatus === 'missing' ? 'warning' : 'success'}
                      >
                        {s.discoveryStatus === 'missing' ? 'Не найден в YAML' : 'В каталоге'}
                      </Label>
                    ),
                  },
                  {
                    id: 'action',
                    header: '',
                    cell: ({ row: { original: s } }) => (
                      <Button
                        view="flat-secondary"
                        aria-label={'Открыть сервис ' + s.name}
                        onClick={() => setSelected(s)}
                      >
                        <Icon data={ChevronRight} size={16} />
                      </Button>
                    ),
                  },
                ]}
              />
            )}
            <div className="ga-table-footer">
              <Icon data={FileCode} size={14} />
              <span>YAML-сервисы обновляются из репозитория</span>
            </div>
          </Card>
        </div>
        <aside className="ga-secondary">
          <Card className="ga-repository" view="outlined">
            <div className="ga-card-heading">
              <h2>Репозиторий</h2>
              <Icon data={Code} size={18} />
            </div>
            {repo.data ? (
              <div className="ga-repo-body">
                <a className="ga-repo-url" href={repo.data.url} target="_blank" rel="noreferrer">
                  {repo.data.url.replace('https://github.com/', '')}
                  <Icon data={ArrowUpRightFromSquare} size={14} />
                </a>
                <dl>
                  <div>
                    <dt>Git ref</dt>
                    <dd className="ga-mono">{repo.data.ref ?? 'Default branch'}</dd>
                  </div>
                  <div>
                    <dt>Последний commit</dt>
                    <dd>
                      {repo.data.lastCommit ? (
                        <Label
                          type="copy"
                          copyText={repo.data.lastCommit}
                          size="xs"
                          icon={<Icon data={CodeCommit} size={14} />}
                        >
                          {repo.data.lastCommit.slice(0, 10)}
                        </Label>
                      ) : (
                        '—'
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt>Синхронизация</dt>
                    <dd>
                      <Label
                        size="xs"
                        theme={
                          repo.data.syncStatus === 'succeeded'
                            ? 'success'
                            : repo.data.syncStatus === 'failed'
                              ? 'danger'
                              : 'normal'
                        }
                        loading={syncing}
                      >
                        {syncing
                          ? 'Выполняется'
                          : repo.data.syncStatus === 'succeeded'
                            ? 'Обновлён'
                            : repo.data.syncStatus === 'failed'
                              ? 'Ошибка'
                              : 'Не синхронизирован'}
                      </Label>
                    </dd>
                  </div>
                  <div className="ga-repo-timestamp">
                    <dt>Последнее обновление</dt>
                    <dd>{date(repo.data.lastSyncedAt)}</dd>
                  </div>
                </dl>
                {repo.data.syncError && <p className="ga-sync-error">{repo.data.syncError}</p>}
                {repo.data.warnings.map((w, i) => (
                  <p key={i} className="ga-sync-error">
                    {w}
                  </p>
                ))}
                <p className="ga-repo-note">
                  <Icon data={CircleCheck} size={14} />
                  Автопроверка каждые 10 минут
                </p>
                <Button width="max" view="outlined" onClick={() => navigate(root + '/repository')}>
                  Репозиторий и история
                  <Icon data={ArrowRight} size={16} />
                </Button>
              </div>
            ) : (
              <div className="ga-empty">
                {repo.loading ? <Loader size="s" /> : 'Репозиторий недоступен'}
              </div>
            )}
          </Card>
          <Card className="ga-links" view="outlined">
            <Link to={root + '/settings'}>
              <Icon data={Gear} size={18} />
              <span>Настройки приложения</span>
              <Icon data={ChevronRight} size={15} />
            </Link>
            {allows(session, 'application.deploy', [app.projectId]) && (
              <Link to={root + '/observability'}>
                <Icon data={KeyIcon} size={18} />
                <span>Сервисные аккаунты</span>
                <Icon data={ChevronRight} size={15} />
              </Link>
            )}
          </Card>
          <div className="ga-app-id">
            <span>APP ID</span>
            <code>{app.id}</code>
          </div>
        </aside>
      </div>
      <Dialog
        open={!!selected}
        onOpenChange={(open) => {
          if (!open) setSelected(null)
        }}
        aria-labelledby="ga-service-title"
        maxWidth="m"
        fullWidth
      >
        <Dialog.Header caption={selected?.name ?? 'Сервис'} id="ga-service-title" />
        <Dialog.Body>
          {selected && (
            <div className="ga-service-detail">
              <Label theme={selected.discoveryStatus === 'missing' ? 'warning' : 'success'}>
                {selected.discoveryStatus === 'missing' ? 'Не найден в YAML' : 'В каталоге'}
              </Label>
              <dl>
                <div>
                  <dt>Ключ</dt>
                  <dd>{selected.key}</dd>
                </div>
                <div>
                  <dt>Источник</dt>
                  <dd>{selected.source === 'manifest' ? 'service.yaml' : 'Ручной сервис'}</dd>
                </div>
                <div>
                  <dt>Манифест</dt>
                  <dd>{selected.manifestPath ?? '—'}</dd>
                </div>
                <div>
                  <dt>Исходники</dt>
                  <dd>{selected.sourcePath ?? '—'}</dd>
                </div>
              </dl>
              {selected.description && <p>{selected.description}</p>}
              <h3>Определение сервиса</h3>
              <pre>{JSON.stringify(selected.definition, null, 2)}</pre>
            </div>
          )}
        </Dialog.Body>
        <Dialog.Footer textButtonCancel="Закрыть" onClickButtonCancel={() => setSelected(null)} />
      </Dialog>
    </div>
  )
}
import { Key as KeyIcon } from '@gravity-ui/icons'

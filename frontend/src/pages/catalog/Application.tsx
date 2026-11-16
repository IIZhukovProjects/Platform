import { DeliveryWorkspace } from '../../widgets/delivery/Workspace'
import { ObservabilityIdentities } from '../observability/Identities'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  Plus,
  FileCode2,
  Pencil,
  Trash2,
  ChevronRight,
  GitBranch,
  Rocket,
  Settings2,
  Activity,
} from 'lucide-react'
import { $session, allows } from '../../entities/session/model'
import {
  catalogPath,
  type Application,
  type Environment,
  type Project,
  type Repository,
  type Service,
} from '../../entities/catalog/types'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Busy,
  Empty,
  ErrorNotice,
  Status,
  KV,
  JsonView,
  useCommand,
  CommandFeedback,
} from '../../shared/ui'
import { ApplicationForm, ServiceForm } from './Forms'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { environmentDeploymentLink } from '../../entities/delivery/types'
import './catalog-navigation.css'
import { RepositoryPanel } from './RepositoryPanel'

export function ApplicationPage() {
  const { applicationId = '' } = useParams(),
    query = useResource<Application>(catalogPath('applications', applicationId))
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      {query.data ? (
        <ApplicationContent
          key={query.data.id}
          application={query.data}
          reload={() => void query.reload()}
        />
      ) : query.loading ? (
        <Busy />
      ) : (
        <Heading title="Приложение недоступно" />
      )}
    </>
  )
}
function ApplicationContent({
  application: app,
  reload,
}: {
  application: Application
  reload: () => void
}) {
  const { tab = '' } = useParams(),
    root = catalogPath('applications', app.id),
    session = useUnit($session),
    navigate = useNavigate(),
    cmd = useCommand()
  const project = useResource<Project>(catalogPath('projects', app.projectId)),
    environments = useResource<Environment[]>(root + '/environments')
  const [editing, setEditing] = useState<Application | null>(null)
  const canUpdate = allows(session, 'project.update', [app.projectId])
  const overview = !tab || tab === 'services'
  const section = (
    {
      repository: 'Репозиторий',
      environments: 'Окружения',
      delivery: 'Деплой',
      settings: 'Настройки приложения',
      observability: 'Сервисные аккаунты',
    } as Record<string, string>
  )[tab]
  const breadcrumbs = [
    { label: 'Проекты', to: '/projects' },
    { label: project.data?.name ?? 'Проект', to: catalogPath('projects', app.projectId) },
    ...(!overview ? [{ label: app.name, to: root }] : []),
  ]
  return (
    <>
      <PageBreadcrumb items={breadcrumbs} />
      <Heading
        title={overview ? app.name : (section ?? 'Приложение')}
        subtitle={overview ? app.description || undefined : undefined}
      />
      <ErrorNotice error={project.error} retry={project.reload} />
      <ErrorNotice error={environments.error} retry={environments.reload} />
      {overview ? (
        <div className="section-columns">
          <div>
            <Services application={app} />
          </div>
          <div>
            <ApplicationRepository application={app} />
            <ApplicationEnvironments
              application={app}
              environments={environments.data}
              loading={environments.loading}
            />
            <Panel>
              <Link className="catalog-section-link" to={root + '/settings'}>
                <Settings2 size={16} aria-hidden="true" /> Настройки приложения{' '}
                <ChevronRight size={14} aria-hidden="true" />
              </Link>
              {allows(session, 'application.deploy', [app.projectId]) && (
                <Link className="catalog-section-link" to={root + '/observability'}>
                  <Activity size={16} aria-hidden="true" /> Сервисные аккаунты наблюдаемости{' '}
                  <ChevronRight size={14} aria-hidden="true" />
                </Link>
              )}
            </Panel>
          </div>
        </div>
      ) : tab === 'repository' ? (
        <RepositoryPanel application={app} />
      ) : tab === 'environments' ? (
        <ApplicationEnvironments
          application={app}
          environments={environments.data}
          loading={environments.loading}
        />
      ) : tab === 'delivery' ? (
        <DeliveryWorkspace application={app} />
      ) : tab === 'observability' ? (
        <ObservabilityIdentities key={app.id} application={app} />
      ) : tab === 'settings' ? (
        <>
          <Panel
            title="Параметры приложения"
            action={
              canUpdate && (
                <button
                  className="btn desktop-control"
                  disabled={!environments.data || !!environments.error}
                  onClick={() => setEditing(app)}
                >
                  Изменить
                </button>
              )
            }
          >
            <KV label="Название">{app.name}</KV>
            <KV label="Slug">{app.slug}</KV>
            <KV label="Описание">{app.description || '—'}</KV>
            <KV label="ID">
              <code className="mono">{app.id}</code>
            </KV>
            <KV label="Окружения">{environments.data?.map((e) => e.kind).join(', ') || '—'}</KV>
            <KV label="Метки">
              {Object.entries(app.labels)
                .map(([k, v]) => k + '=' + v)
                .join(', ') || '—'}
            </KV>
            <KV label="Revision">{app.revision}</KV>
          </Panel>
          {editing && canUpdate && environments.data && (
            <ApplicationForm
              key={editing.id + ':' + editing.revision}
              record={editing}
              projectId={app.projectId}
              environments={environments.data}
              onSaved={() => setEditing(null)}
              onClose={() => setEditing(null)}
              onReload={() => {
                reload()
                void environments.reload()
                setEditing(null)
              }}
            />
          )}
          {canUpdate && (
            <Panel title="Удаление приложения" className="desktop-control">
              <div className="form">
                <p className="subtitle">
                  Будут удалены записи каталога и задачи синхронизации. GitHub-репозиторий
                  останется.
                </p>
                <button
                  className="btn danger"
                  disabled={cmd.busy}
                  onClick={async () => {
                    if (!window.confirm('Удалить приложение «' + app.name + '» из каталога?'))
                      return
                    if (await cmd.run(root, { method: 'DELETE', revision: app.revision }))
                      navigate(catalogPath('projects', app.projectId))
                  }}
                >
                  Удалить приложение
                </button>
                <CommandFeedback command={cmd} />
              </div>
            </Panel>
          )}
        </>
      ) : (
        <Empty>Раздел не найден.</Empty>
      )}
    </>
  )
}
function ApplicationRepository({ application }: { application: Application }) {
  const repo = useResource<Repository>(catalogPath('repositories', application.repositoryId), 10000)
  const path = catalogPath('applications', application.id) + '/repository'
  return (
    <Panel>
      <Link className="catalog-section-link" to={path}>
        <GitBranch size={16} aria-hidden="true" /> Репозиторий{' '}
        <ChevronRight size={14} aria-hidden="true" />
      </Link>
      <ErrorNotice error={repo.error} retry={repo.reload} />
      {repo.loading && !repo.data && <Busy />}
      {repo.data && (
        <div className="catalog-repo-summary">
          <strong>{repo.data.url.replace('https://github.com/', '')}</strong>
          <small className="secondary">
            {' '}
            {repo.data.ref ?? 'Основная ветка'}
            {repo.data.lastCommit && ' · ' + repo.data.lastCommit.slice(0, 10)}
          </small>
          <Status value={repo.data.syncStatus} />
          {repo.data.syncError && <p className="text-red">{repo.data.syncError}</p>}
        </div>
      )}
    </Panel>
  )
}

function ApplicationEnvironments({
  application,
  environments,
  loading,
}: {
  application: Application
  environments?: Environment[]
  loading: boolean
}) {
  return (
    <Panel title="Окружения">
      {environments ? (
        environments.length ? (
          <ul className="section-rows">
            {environments.map((environment) => (
              <li key={environment.id}>
                <Link
                  className="catalog-section-link"
                  to={environmentDeploymentLink(
                    application.projectId,
                    application.id,
                    environment.id,
                  )}
                >
                  <Rocket size={16} aria-hidden="true" />
                  <span>
                    {environment.name}{' '}
                    <small className={'env ' + (environment.kind === 'prod' ? 'prod' : '')}>
                      {environment.kind}
                    </small>
                  </span>
                  <ChevronRight size={14} aria-hidden="true" />
                </Link>
              </li>
            ))}
          </ul>
        ) : (
          <Empty>Нет окружений.</Empty>
        )
      ) : (
        loading && <Busy />
      )}
    </Panel>
  )
}

function Services({ application }: { application: Application }) {
  const session = useUnit($session),
    query = useResource<Service[]>(
      catalogPath('applications', application.id) + '/services',
      10000,
    ),
    cmd = useCommand()
  const [selected, setSelected] = useState(''),
    [editing, setEditing] = useState<Service | null>(null),
    [creating, setCreating] = useState(false)
  const canUpdate = allows(session, 'project.update', [application.projectId]),
    service = query.data?.find((s) => s.id === selected)
  return (
    <>
      <ErrorNotice error={query.error} retry={query.reload} />
      {creating && canUpdate && (
        <ServiceForm
          applicationId={application.id}
          onSaved={() => setCreating(false)}
          onClose={() => setCreating(false)}
          onReload={() => void query.reload()}
        />
      )}
      {editing && canUpdate && (
        <ServiceForm
          key={editing.id + ':' + editing.revision}
          applicationId={application.id}
          record={editing}
          onSaved={() => setEditing(null)}
          onClose={() => setEditing(null)}
          onReload={() => {
            void query.reload()
            setEditing(null)
          }}
        />
      )}
      <Panel
        title="Сервисы"
        action={
          <div className="row-actions">
            {query.data && <span className="pill">{query.data.length}</span>}
            {canUpdate && (
              <button
                className="btn desktop-control"
                onClick={() => {
                  setCreating(true)
                  setEditing(null)
                }}
              >
                <Plus />
                Ручной сервис
              </button>
            )}
          </div>
        }
      >
        {query.loading && !query.data ? (
          <Busy />
        ) : (
          <Table
            heads={['Сервис', 'Источник', 'Наличие', 'Файл / путь', '']}
            rows={(query.data ?? []).map((s) => [
              <button
                type="button"
                className="catalog-service-name"
                onClick={() => setSelected(selected === s.id ? '' : s.id)}
              >
                <span className="app-icon">
                  <FileCode2 />
                </span>
                <span className="name">
                  {s.name}
                  <span className="secondary mono">{s.key}</span>
                </span>
              </button>,
              <span className="pill">{s.source === 'manifest' ? 'service.yaml' : 'Ручной'}</span>,
              <Status value={s.discoveryStatus} />,
              <span className="mono catalog-path">{s.manifestPath ?? s.sourcePath ?? '—'}</span>,
              s.source === 'manual' && canUpdate ? (
                <div className="row-actions desktop-control">
                  <button
                    className="btn"
                    aria-label={'Изменить сервис ' + s.name}
                    onClick={() => {
                      setEditing(s)
                      setCreating(false)
                    }}
                  >
                    <Pencil />
                  </button>
                  <button
                    className="btn danger"
                    aria-label={'Удалить сервис ' + s.name}
                    disabled={cmd.busy}
                    onClick={async () => {
                      if (!window.confirm('Удалить ручной сервис «' + s.name + '»?')) return
                      const removed = await cmd.run(catalogPath('services', s.id), {
                        method: 'DELETE',
                        revision: s.revision,
                      })
                      if (removed) {
                        if (editing?.id === s.id) setEditing(null)
                        if (selected === s.id) setSelected('')
                      }
                    }}
                  >
                    <Trash2 />
                  </button>
                </div>
              ) : (
                <span className="secondary">
                  {s.source === 'manifest' ? 'Изменяется в Git' : ''}
                </span>
              ),
            ])}
          />
        )}
        <CommandFeedback command={cmd} />
      </Panel>
      {service && (
        <Panel
          title={service.name}
          action={
            <button className="btn" onClick={() => setSelected('')}>
              Закрыть
            </button>
          }
        >
          <KV label="Ключ">
            <code className="mono">{service.key}</code>
          </KV>
          <KV label="Источник">
            {service.source === 'manifest' ? 'Манифест service.yaml' : 'Ручной сервис'}
          </KV>
          <KV label="Наличие">
            <Status value={service.discoveryStatus} />
          </KV>
          {service.discoveryStatus === 'missing' && (
            <div className="notice">
              Сервис больше не найден в YAML. Сохранённое определение остаётся в каталоге.
            </div>
          )}
          <KV label="Описание">{service.description || '—'}</KV>
          <KV label="Манифест">
            <code className="mono catalog-path">{service.manifestPath ?? '—'}</code>
          </KV>
          <KV label="Путь исходников">
            <code className="mono catalog-path">{service.sourcePath ?? '—'}</code>
          </KV>
          <KV label="Метки">
            {Object.entries(service.labels)
              .map(([k, v]) => k + '=' + v)
              .join(', ') || '—'}
          </KV>
          <KV label="Revision">{service.revision}</KV>
          <div className="panel-head">
            <h2>Определение сервиса</h2>
          </div>
          <JsonView value={service.definition} />
        </Panel>
      )}
    </>
  )
}

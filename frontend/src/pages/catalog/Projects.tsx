import { projectDeploymentLink } from '../../entities/delivery/types'
import { ProjectObservability } from '../observability/Project'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { FolderKanban, Plus } from 'lucide-react'
import { $session, allows } from '../../entities/session/model'
import type { Project, Application, Repository } from '../../entities/catalog/types'
import { catalogPath } from '../../entities/catalog/types'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Tabs,
  Busy,
  Empty,
  ErrorNotice,
  Refresh,
  Status,
  KV,
  date,
  useCommand,
  CommandFeedback,
} from '../../shared/ui'
import { ProjectForm, ApplicationForm } from './Forms'

export function ProjectsPage() {
  const session = useUnit($session),
    navigate = useNavigate(),
    query = useResource<Project[]>('/projects')
  const [creating, setCreating] = useState(false),
    [q, setQ] = useState('')
  const projects = (query.data ?? []).filter((p) =>
    (p.name + ' ' + p.slug).toLocaleLowerCase().includes(q.toLocaleLowerCase()),
  )
  return (
    <>
      <Heading
        title="Проекты"
        subtitle="Приложения и репозитории"
        actions={
          <>
            <Refresh onClick={query.reload} />
            {allows(session, 'project.create', []) && (
              <button className="btn primary desktop-control" onClick={() => setCreating(true)}>
                <Plus />
                Создать проект
              </button>
            )}
          </>
        }
      />
      {creating && (
        <ProjectForm
          onClose={() => setCreating(false)}
          onReload={query.reload}
          onSaved={(p) => navigate(catalogPath('projects', p.id))}
        />
      )}
      <div className="filters">
        <input
          aria-label="Поиск проектов"
          placeholder="Найти проект"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
      </div>
      <Panel
        title="Все проекты"
        action={query.data && <span className="pill">{query.data.length}</span>}
      >
        <ErrorNotice error={query.error} retry={query.reload} />
        {query.error ? null : query.loading && !query.data ? (
          <Busy />
        ) : projects.length ? (
          <Table
            heads={['Проект', 'Описание', 'Обновлён']}
            rows={projects.map((p) => [
              <Link className="cell-title" to={catalogPath('projects', p.id)}>
                <span className="app-icon">
                  <FolderKanban />
                </span>
                <span className="name">
                  {p.name}
                  <span className="secondary mono">{p.slug}</span>
                </span>
              </Link>,
              <span className="catalog-description">{p.description || '—'}</span>,
              date(p.updatedAt),
            ])}
          />
        ) : (
          <Empty>{q ? 'Проекты не найдены.' : 'Пока нет доступных проектов.'}</Empty>
        )}
      </Panel>
    </>
  )
}
export function ApplicationsTable({
  apps,
  repositories,
}: {
  apps: Application[]
  repositories: Repository[]
}) {
  return (
    <Table
      heads={['Приложение', 'Репозиторий / ref', 'Синхронизация', 'Успешный commit']}
      rows={apps.map((app) => {
        const repo = repositories.find((r) => r.id === app.repositoryId)
        return [
          <Link to={catalogPath('applications', app.id)} className="cell-title">
            <span className="app-icon">{app.name.slice(0, 1).toUpperCase()}</span>
            <span className="name">
              {app.name}
              <span className="secondary">{app.description || app.slug}</span>
            </span>
          </Link>,
          repo ? (
            <span className="catalog-repository">
              {repo.url.replace('https://github.com/', '')}
              <span className="secondary mono">{repo.ref ?? 'Default branch'}</span>
            </span>
          ) : (
            '—'
          ),
          repo ? (
            <Link to={catalogPath('applications', app.id) + '/repository'}>
              <Status value={repo.syncStatus} />
              {repo.syncError && <span className="secondary text-red">Ошибка синхронизации</span>}
            </Link>
          ) : (
            '—'
          ),
          <code className="mono" title={repo?.lastCommit ?? undefined}>
            {repo?.lastCommit?.slice(0, 10) ?? '—'}
          </code>,
        ]
      })}
    />
  )
}
export function ProjectPage() {
  const { projectId = '' } = useParams()
  return <ProjectDetails key={projectId} projectId={projectId} />
}
function ProjectDetails({ projectId }: { projectId: string }) {
  const { tab = '' } = useParams(),
    root = catalogPath('projects', projectId),
    session = useUnit($session),
    navigate = useNavigate(),
    cmd = useCommand()
  const project = useResource<Project>(root),
    apps = useResource<Application[]>(project.data ? root + '/applications' : null),
    repos = useResource<Repository[]>(project.data ? root + '/repositories' : null, 10000)
  const [editing, setEditing] = useState<Project | null>(null),
    [adding, setAdding] = useState(false)
  const can = (action: string) => allows(session, action, [projectId])
  const reload = async () => {
    await project.reload()
    setEditing(null)
  }
  return (
    <>
      <Heading
        title={project.data?.name ?? 'Проект'}
        subtitle={project.data?.description || project.data?.slug}
        actions={
          <>
            <Refresh
              onClick={() => {
                void project.reload()
                void apps.reload()
                void repos.reload()
              }}
            />
            {project.data && can('application.read') && (
              <Link className="btn" to={projectDeploymentLink(projectId)}>
                Деплои
              </Link>
            )}
            {project.data && can('documentation.read') && (
              <Link className="btn" to={'/documentation?project=' + encodeURIComponent(projectId)}>
                Документация
              </Link>
            )}
            {can('project.update') && (
              <button className="btn primary desktop-control" onClick={() => setAdding(true)}>
                <Plus />
                Добавить приложение
              </button>
            )}
          </>
        }
      />
      <Link className="catalog-back" to="/projects">
        ← Все проекты
      </Link>
      <ErrorNotice error={project.error} retry={project.reload} />
      {project.loading && !project.data ? (
        <Busy />
      ) : (
        project.data && (
          <>
            <Tabs
              items={[
                [root, 'Приложения'],
                [root + '/repositories', 'Репозитории'],
                [root + '/settings', 'Настройки'],
                [root + '/observability', 'Observability'],
              ]}
            />
            {adding && can('project.update') && (
              <ApplicationForm
                projectId={projectId}
                onSaved={(app) => navigate(catalogPath('applications', app.id))}
                onClose={() => setAdding(false)}
                onReload={() => void project.reload()}
              />
            )}
            {!tab ? (
              <>
                <ErrorNotice error={apps.error} retry={apps.reload} />
                <ErrorNotice error={repos.error} retry={repos.reload} />
                <Panel
                  title="Приложения"
                  action={apps.data && <span className="pill">{apps.data.length}</span>}
                >
                  {apps.loading && !apps.data ? (
                    <Busy />
                  ) : apps.data?.length ? (
                    <ApplicationsTable apps={apps.data} repositories={repos.data ?? []} />
                  ) : (
                    <Empty>В проекте пока нет приложений.</Empty>
                  )}
                </Panel>
              </>
            ) : tab === 'repositories' ? (
              <>
                <ErrorNotice error={repos.error} retry={repos.reload} />
                <Panel title="Репозитории">
                  {repos.loading && !repos.data ? (
                    <Busy />
                  ) : (
                    <Table
                      heads={[
                        'Репозиторий',
                        'Приложение',
                        'Ref',
                        'Синхронизация',
                        'Последняя проверка',
                      ]}
                      rows={(repos.data ?? []).map((repo) => {
                        const app = apps.data?.find((a) => a.repositoryId === repo.id)
                        return [
                          <span className="catalog-repository">
                            {repo.url.replace('https://github.com/', '')}
                          </span>,
                          app ? (
                            <Link
                              className="text-link"
                              to={catalogPath('applications', app.id) + '/repository'}
                            >
                              {app.name} →
                            </Link>
                          ) : (
                            '—'
                          ),
                          repo.ref ?? 'Default branch',
                          <Status value={repo.syncStatus} />,
                          date(repo.lastCheckedAt),
                        ]
                      })}
                    />
                  )}
                </Panel>
              </>
            ) : tab === 'observability' ? (
              <ProjectObservability key={projectId} projectId={projectId} />
            ) : tab === 'settings' ? (
              <>
                <Panel
                  title="Параметры проекта"
                  action={
                    can('project.update') && (
                      <button
                        className="btn desktop-control"
                        onClick={() => setEditing(project.data!)}
                      >
                        Изменить
                      </button>
                    )
                  }
                >
                  <KV label="Название">{project.data.name}</KV>
                  <KV label="Slug">{project.data.slug}</KV>
                  <KV label="Описание">{project.data.description || '—'}</KV>
                  <KV label="ID проекта">
                    <code className="mono">{project.data.id}</code>
                  </KV>
                  <KV label="Метки">
                    {Object.entries(project.data.labels)
                      .map(([k, v]) => k + '=' + v)
                      .join(', ') || '—'}
                  </KV>
                  <KV label="Revision">{project.data.revision}</KV>
                </Panel>
                {editing && can('project.update') && (
                  <ProjectForm
                    key={editing.id + ':' + editing.revision}
                    record={editing}
                    onSaved={() => setEditing(null)}
                    onClose={() => setEditing(null)}
                    onReload={() => void reload()}
                  />
                )}{' '}
                {can('project.delete') && (
                  <Panel title="Удаление проекта" className="desktop-control">
                    <div className="form">
                      <p className="subtitle">Можно удалить только пустой проект.</p>
                      <button
                        className="btn danger"
                        disabled={cmd.busy || !apps.data || !!apps.error || !!apps.data.length}
                        onClick={async () => {
                          if (
                            !window.confirm('Удалить пустой проект «' + project.data!.name + '»?')
                          )
                            return
                          if (
                            await cmd.run(root, {
                              method: 'DELETE',
                              revision: project.data!.revision,
                            })
                          )
                            navigate('/projects')
                        }}
                      >
                        Удалить проект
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
      )}
    </>
  )
}
export function ApplicationsPage() {
  const session = useUnit($session),
    projects = useResource<Project[]>('/projects'),
    [params, setParams] = useSearchParams(),
    navigate = useNavigate(),
    [adding, setAdding] = useState(false)
  const selected = params.get('projectId'),
    project =
      projects.data?.find((p) => p.id === selected) ?? (!selected ? projects.data?.[0] : undefined)
  const root = project ? catalogPath('projects', project.id) : null,
    apps = useResource<Application[]>(root ? root + '/applications' : null),
    repos = useResource<Repository[]>(root ? root + '/repositories' : null, 10000)
  return (
    <>
      <Heading
        title="Приложения"
        subtitle="Репозитории, окружения и определения сервисов"
        actions={
          project &&
          allows(session, 'project.update', [project.id]) && (
            <button className="btn primary desktop-control" onClick={() => setAdding(true)}>
              <Plus />
              Добавить приложение
            </button>
          )
        }
      />
      <ErrorNotice error={projects.error} retry={projects.reload} />
      <div className="filters">
        <select
          aria-label="Проект"
          value={project?.id ?? ''}
          onChange={(e) => {
            setParams({ projectId: e.target.value })
            setAdding(false)
          }}
        >
          {!project && <option value="">Выберите проект</option>}
          {(projects.data ?? []).map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </select>
        {project && (
          <Link className="text-link" to={catalogPath('projects', project.id)}>
            Открыть проект →
          </Link>
        )}
      </div>
      {adding && project && allows(session, 'project.update', [project.id]) && (
        <ApplicationForm
          key={project.id}
          projectId={project.id}
          onSaved={(app) => navigate(catalogPath('applications', app.id))}
          onClose={() => setAdding(false)}
          onReload={() => void apps.reload()}
        />
      )}
      <ErrorNotice error={apps.error} retry={apps.reload} />
      <ErrorNotice error={repos.error} retry={repos.reload} />
      <Panel title={project?.name ?? 'Приложения'}>
        {(projects.loading && !projects.data) || (apps.loading && !apps.data) ? (
          <Busy />
        ) : project ? (
          <ApplicationsTable apps={apps.data ?? []} repositories={repos.data ?? []} />
        ) : (
          <Empty>{selected ? 'Проект не найден или недоступен.' : 'Нет доступных проектов.'}</Empty>
        )}
      </Panel>
    </>
  )
}

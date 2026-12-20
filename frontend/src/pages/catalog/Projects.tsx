import { Label, Skeleton, Tooltip } from '@gravity-ui/uikit'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ButtonLink, ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { projectDeploymentLink } from '../../entities/delivery/types'
import { projectMonitorRights } from '../../entities/observability/access'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { Link, Navigate, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { ChevronRight, Pencil, Plus, Settings2, Rocket, Activity, BookOpen } from 'lucide-react'
import { $session, allows } from '../../entities/session/model'
import type { Project, Application, Repository } from '../../entities/catalog/types'
import { catalogPath } from '../../entities/catalog/types'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Busy,
  Empty,
  ErrorNotice,
  Refresh,
  Status,
  date,
  useCommand,
  CommandFeedback,
} from '../../shared/ui'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import './catalog-navigation.css'
import { ProjectForm, ApplicationForm } from './Forms'
import { ProjectSettings } from './ProjectSettings'
import { ProjectLifecycle } from './ProjectLifecycle'

export function ProjectsPage() {
  const session = useUnit($session),
    navigate = useNavigate(),
    query = useResource<Project[]>('/projects')
  const [creating, setCreating] = useState(false),
    [q, setQ] = useState('')
  const [params, setParams] = useSearchParams()
  const activeFirst = params.get('activeFirst') !== 'false'
  const activity = useResource<string[]>(activeFirst ? '/project-delivery-activity' : null, 15000)
  const activeProjects = new Set(activity.data)
  const projects = (query.data ?? []).filter((p) =>
    (p.name + ' ' + p.slug).toLocaleLowerCase().includes(q.toLocaleLowerCase()),
  )
  if (activeFirst)
    projects.sort((a, b) => Number(activeProjects.has(b.id)) - Number(activeProjects.has(a.id)))
  return (
    <>
      <Heading
        title="Проекты"
        subtitle="Приложения и репозитории"
        actions={
          <>
            <Refresh onClick={query.reload} busy={query.loading} />
            {allows(session, 'project.create', []) && (
              <ControlButton
                className="btn primary desktop-control"
                onClick={() => setCreating(true)}
                iconOnly
              >
                <Plus />
                Создать проект
              </ControlButton>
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
      <div className="project-list-controls">
        <ControlInput
          type="search"
          aria-label="Поиск проектов"
          placeholder="Найти проект"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <ControlSelect
          aria-label="Сортировка проектов"
          value={activeFirst ? 'active' : 'catalog'}
          onChange={(event) => {
            const next = new URLSearchParams(params)
            if (event.target.value === 'active') next.delete('activeFirst')
            else next.set('activeFirst', 'false')
            setParams(next, { replace: true })
          }}
        >
          <option value="active">Активные сначала</option>
          <option value="catalog">Порядок каталога</option>
        </ControlSelect>
      </div>
      <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
      {query.error && !query.data ? null : query.loading && !query.data ? (
        <div className="project-card-grid" role="status" aria-label="Загрузка проектов">
          {[0, 1, 2, 3].map((key) => (
            <div className="project-card project-card-skeleton" key={key} aria-hidden="true">
              <Skeleton animation="pulse" width="55%" height={18} />
              <Skeleton animation="pulse" width="90%" height={12} />
              <Skeleton animation="pulse" width="70%" height={12} />
            </div>
          ))}
        </div>
      ) : projects.length ? (
        <div className="project-card-grid">
          {projects.map((p) => (
            <Link className="project-card" key={p.id} to={catalogPath('projects', p.id)}>
              <div className="project-card-heading">
                <h2>{p.name}</h2>
                <ChevronRight className="project-card-arrow" size={18} aria-hidden="true" />
              </div>
              <span className="secondary mono">{p.slug}</span>
              {p.description && <p className="project-card-description">{p.description}</p>}
            </Link>
          ))}
        </div>
      ) : (
        <Empty>{q ? 'Проекты не найдены.' : 'Пока нет доступных проектов.'}</Empty>
      )}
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
    <div className="project-app-list project-app-grid">
      {apps.map((app) => {
        const repo = repositories.find((r) => r.id === app.repositoryId)
        return (
          <article className="project-app-card" key={app.id}>
            <Link to={catalogPath('applications', app.id)} className="project-app-title">
              <h3>{app.name}</h3>
              <ChevronRight size={16} aria-hidden="true" />
            </Link>
            {app.description && <p className="project-app-description">{app.description}</p>}
            <div className="project-app-meta">
              <div>
                {repo ? (
                  <Link
                    className="text-link"
                    to={catalogPath('applications', app.id) + '/repository'}
                  >
                    {repo.url.replace('https://github.com/', '')}
                    <span className="secondary mono">{repo.ref ?? 'Default branch'}</span>
                  </Link>
                ) : (
                  <span>—</span>
                )}
              </div>
              <div>
                <span className="secondary">Синхронизация репозитория</span>
                {repo ? (
                  <Link to={catalogPath('applications', app.id) + '/repository'}>
                    <Status value={repo.syncStatus} />
                    {repo.syncError && (
                      <span className="secondary text-red">Ошибка синхронизации</span>
                    )}
                  </Link>
                ) : (
                  <span>—</span>
                )}
              </div>
            </div>
          </article>
        )
      })}
    </div>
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
    apps = useResource<Application[]>(
      project.data && tab !== 'settings' ? root + '/applications' : null,
    ),
    repos = useResource<Repository[]>(
      project.data && tab !== 'settings' ? root + '/repositories' : null,
      30000,
    )
  const [adding, setAdding] = useState(false),
    [appSearch, setAppSearch] = useState(''),
    [editingProject, setEditingProject] = useState<Project | null>(null)
  const can = (action: string) => allows(session, action, [projectId])
  const reload = async () => {
    await project.reload()
  }
  if (project.loading && !project.data) return <Busy page />
  return (
    <>
      <PageBreadcrumb
        items={[
          { label: 'Проекты', to: '/projects' },
          ...(project.data ? [{ label: project.data.name, to: root }] : []),
          ...(tab
            ? [
                {
                  label: tab === 'settings' ? 'Настройки проекта' : 'Репозитории',
                  to: root + '/' + tab,
                },
              ]
            : []),
        ]}
      />
      <div className="project-heading">
        <Heading
          title={
            tab === 'repositories'
              ? 'Репозитории'
              : tab === 'settings'
                ? 'Настройки проекта'
                : (project.data?.name ?? 'Проект')
          }
          subtitle={!tab ? project.data?.description || undefined : undefined}
          actions={
            <>
              <Refresh
                iconOnly
                busy={project.loading || apps.loading || repos.loading}
                onClick={() => {
                  void project.reload()
                  void apps.reload()
                  void repos.reload()
                }}
              />
              {project.data && !tab && can('project.update') && (
                <ControlButton
                  className="btn"
                  iconOnly
                  onClick={() => setEditingProject(project.data!)}
                >
                  <Pencil size={17} />
                  Редактировать проект
                </ControlButton>
              )}
              {project.data && tab !== 'settings' && (
                <Tooltip content="Настройки проекта" openDelay={150}>
                  <span className="project-action-anchor">
                    <ButtonLink
                      className="btn project-action-icon"
                      aria-label="Настройки проекта"
                      to={root + '/settings'}
                    >
                      <Settings2 size={17} />
                    </ButtonLink>
                  </span>
                </Tooltip>
              )}
              {project.data && can('application.read') && (
                <Tooltip content="Деплои" openDelay={150}>
                  <span className="project-action-anchor">
                    <ButtonLink
                      className="btn project-action-icon"
                      aria-label="Деплои"
                      to={projectDeploymentLink(projectId)}
                    >
                      <Rocket size={17} />
                    </ButtonLink>
                  </span>
                </Tooltip>
              )}
              {projectMonitorRights(session, projectId).readAlerts && (
                <Tooltip content="Наблюдаемость" openDelay={150}>
                  <span className="project-action-anchor">
                    <ButtonLink
                      className="btn project-action-icon"
                      aria-label="Наблюдаемость"
                      to={root + '/observability'}
                    >
                      <Activity size={17} />
                    </ButtonLink>
                  </span>
                </Tooltip>
              )}
              {project.data && can('documentation.read') && (
                <Tooltip content="Документация" openDelay={150}>
                  <span className="project-action-anchor">
                    <ButtonLink
                      className="btn project-action-icon"
                      aria-label="Документация"
                      to={'/documentation?project=' + encodeURIComponent(projectId)}
                    >
                      <BookOpen size={17} />
                    </ButtonLink>
                  </span>
                </Tooltip>
              )}
            </>
          }
        />
      </div>
      {editingProject && can('project.update') && (
        <ProjectForm
          record={editingProject}
          onClose={() => setEditingProject(null)}
          onSaved={() => {
            setEditingProject(null)
            void project.reload()
          }}
          onReload={() => {
            setEditingProject(null)
            void project.reload()
          }}
        />
      )}
      <ErrorNotice error={project.error} retry={project.reload} />
      {project.loading && !project.data ? (
        <Busy />
      ) : (
        project.data && (
          <>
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
                <section className="project-app-section" aria-labelledby="project-apps-title">
                  <div className="project-app-section-heading">
                    <h2 id="project-apps-title">
                      Приложения{' '}
                      {apps.data && (
                        <Label size="xs" theme="normal">
                          {apps.data.length}
                        </Label>
                      )}
                    </h2>
                    {can('project.update') && (
                      <ControlButton
                        className="btn primary desktop-control project-action-icon"
                        aria-label="Добавить приложение"
                        title="Добавить приложение"
                        onClick={() => setAdding(true)}
                      >
                        <Plus />
                      </ControlButton>
                    )}
                  </div>
                  <div className="filters">
                    <ControlInput
                      type="search"
                      aria-label="Поиск приложений"
                      placeholder="Найти приложение"
                      value={appSearch}
                      onChange={(e) => setAppSearch(e.target.value)}
                    />
                  </div>
                  {apps.loading && !apps.data ? (
                    <Busy />
                  ) : apps.data?.length &&
                    !apps.data.some((app) =>
                      (app.name + ' ' + app.slug + ' ' + (app.description ?? ''))
                        .toLocaleLowerCase()
                        .includes(appSearch.toLocaleLowerCase()),
                    ) ? (
                    <Empty>Приложения не найдены.</Empty>
                  ) : apps.data?.length ? (
                    <ApplicationsTable
                      apps={apps.data.filter((app) =>
                        (app.name + ' ' + app.slug + ' ' + (app.description ?? ''))
                          .toLocaleLowerCase()
                          .includes(appSearch.toLocaleLowerCase()),
                      )}
                      repositories={repos.data ?? []}
                    />
                  ) : (
                    <Empty>В проекте пока нет приложений.</Empty>
                  )}
                </section>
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
            ) : tab === 'settings' ? (
              <>
                <ProjectSettings
                  project={project.data}
                  canEdit={can('project.update')}
                  onReload={() => void reload()}
                />
                {session?.session.permissions.includes('*') && <ProjectLifecycle root={root} />}
                {can('project.delete') && (
                  <Panel title="Удаление проекта" className="desktop-control">
                    <div className="form">
                      <p className="subtitle">Можно удалить только пустой проект.</p>
                      <ControlButton
                        className="btn danger"
                        disabled={cmd.busy || !apps.data || !!apps.error || !!apps.data.length}
                        onClick={async () => {
                          if (
                            !(await confirmAction(
                              'Удалить пустой проект «' + project.data!.name + '»?',
                            ))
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
                      </ControlButton>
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
export function ApplicationsRedirect() {
  const [params] = useSearchParams()
  const projectId = params.get('projectId')
  return <Navigate to={projectId ? catalogPath('projects', projectId) : '/projects'} replace />
}

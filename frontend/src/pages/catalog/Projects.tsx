import { Label } from '@gravity-ui/uikit'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ButtonLink, ControlButton, ControlInput } from '../../shared/ui/controls'
import { projectDeploymentLink } from '../../entities/delivery/types'
import { projectMonitorRights } from '../../entities/observability/access'
import { useState } from 'react'
import { useUnit } from 'effector-react'
import { Link, Navigate, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { ChevronRight, FolderKanban, GitBranch, Plus, Settings2 } from 'lucide-react'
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
  KV,
  date,
  useCommand,
  CommandFeedback,
} from '../../shared/ui'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import './catalog-navigation.css'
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
            <Refresh onClick={query.reload} busy={query.loading} />
            {allows(session, 'project.create', []) && (
              <ControlButton
                className="btn primary desktop-control"
                onClick={() => setCreating(true)}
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
      <div className="filters">
        <ControlInput
          type="search"
          aria-label="Поиск проектов"
          placeholder="Найти проект"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
      </div>
      <Panel
        title="Все проекты"
        action={
          query.data && (
            <Label size="xs" theme="normal">
              {query.data.length}
            </Label>
          )
        }
      >
        <ErrorNotice error={query.error} retry={query.reload} stale={!!query.data} />
        {query.error && !query.data ? null : query.loading && !query.data ? (
          <Busy />
        ) : projects.length ? (
          <Table
            heads={['Проект', 'Описание', 'Обновлён']}
            rowKeys={projects.map((p) => p.id)}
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
      rowKeys={apps.map((app) => app.id)}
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
      <PageBreadcrumb
        items={[
          { label: 'Проекты', to: '/projects' },
          ...(tab && project.data ? [{ label: project.data.name, to: root }] : []),
        ]}
      />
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
              busy={project.loading || apps.loading || repos.loading}
              onClick={() => {
                void project.reload()
                void apps.reload()
                void repos.reload()
              }}
            />
            {project.data && can('application.read') && (
              <ButtonLink className="btn" to={projectDeploymentLink(projectId)}>
                Деплои
              </ButtonLink>
            )}
            {projectMonitorRights(session, projectId).readAlerts && (
              <ButtonLink className="btn" to={root + '/observability'}>
                Наблюдаемость
              </ButtonLink>
            )}
            {project.data && can('documentation.read') && (
              <ButtonLink
                className="btn"
                to={'/documentation?project=' + encodeURIComponent(projectId)}
              >
                Документация
              </ButtonLink>
            )}
            {!tab && can('project.update') && (
              <ControlButton
                className="btn primary desktop-control"
                onClick={() => setAdding(true)}
              >
                <Plus />
                Добавить приложение
              </ControlButton>
            )}
          </>
        }
      />
      <ErrorNotice error={project.error} retry={project.reload} />
      {project.loading && !project.data ? (
        <Busy />
      ) : (
        project.data && (
          <>
            {!tab && (
              <div className="catalog-project-links">
                <Link className="catalog-section-link" to={root + '/repositories'}>
                  <GitBranch size={16} aria-hidden="true" /> Репозитории{' '}
                  <ChevronRight size={14} aria-hidden="true" />
                </Link>
                <Link className="catalog-section-link" to={root + '/settings'}>
                  <Settings2 size={16} aria-hidden="true" /> Настройки проекта{' '}
                  <ChevronRight size={14} aria-hidden="true" />
                </Link>
              </div>
            )}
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
                  action={
                    apps.data && (
                      <Label size="xs" theme="normal">
                        {apps.data.length}
                      </Label>
                    )
                  }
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
            ) : tab === 'settings' ? (
              <>
                <Panel
                  title="Параметры проекта"
                  action={
                    can('project.update') && (
                      <ControlButton
                        className="btn desktop-control"
                        onClick={() => setEditing(project.data!)}
                      >
                        Изменить
                      </ControlButton>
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

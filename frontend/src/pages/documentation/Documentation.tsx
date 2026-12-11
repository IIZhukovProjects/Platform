import { EditorDialog } from '../../shared/ui/EditorDialog'
import type { ReactNode } from 'react'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ButtonLink, ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useEffect, useRef, useState } from 'react'
import {
  ArrowLeft,
  Ellipsis,
  FileCode,
  History,
  Settings2,
  ChevronRight,
  Download,
  RefreshCw,
  Plus,
} from 'lucide-react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import type { Project, Application } from '../../entities/catalog/types'
import {
  documentationPath,
  flattenPages,
  type DocumentationSource,
  type DocumentationBuild,
} from '../../entities/documentation/types'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Busy,
  Empty,
  ErrorNotice,
  Field,
  Submit,
  useCommand,
  CommandFeedback,
  date,
} from '../../shared/ui'
import { MobileContents, ReadingPane } from './ReadingPane'
import './documentation.css'

function SourceEditor({
  source,
  onClose,
  busy,
  children,
}: {
  source?: DocumentationSource
  onClose: () => void
  busy: boolean
  children: ReactNode
}) {
  return source ? (
    <Panel title="Настройки документации">{children}</Panel>
  ) : (
    <EditorDialog title="Подключить документацию" close={onClose} busy={busy}>
      {children}
    </EditorDialog>
  )
}
function SourceForm({
  source,
  initialProject,
  onClose,
}: {
  source?: DocumentationSource
  initialProject?: string
  onClose: () => void
}) {
  const session = useUnit($session),
    projects = useResource<Project[]>('/projects'),
    cmd = useCommand()
  const [revision] = useState(source?.revision)
  const [projectId, setProject] = useState(source?.projectId ?? initialProject ?? ''),
    [repositoryId, setRepository] = useState(source?.repositoryId ?? ''),
    [path, setPath] = useState(source?.path ?? 'docs'),
    [manifest, setManifest] = useState(source?.manifest ?? 'docs.yaml')
  const applications = useResource<Application[]>(
    projectId ? '/projects/' + encodeURIComponent(projectId) + '/applications' : null,
  )
  return (
    <SourceEditor source={source} onClose={onClose} busy={cmd.busy}>
      <form
        className="form"
        onSubmit={async (e) => {
          e.preventDefault()
          const body = { repositoryId, path, manifest }
          const result = await cmd.run(
            source ? documentationPath(source.id) : '/documentation/sources',
            {
              method: source ? 'PUT' : 'POST',
              body: source ? { revision, source: body } : body,
            },
          )
          if (result) onClose()
        }}
      >
        <Field label="Проект">
          <ControlSelect
            required
            disabled={!!source}
            value={projectId}
            onChange={(e) => {
              setProject(e.target.value)
              setRepository('')
            }}
          >
            <option value="">Выберите проект</option>
            {(projects.data ?? [])
              .filter((p) => allows(session, 'documentation.manage', [p.id]))
              .map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
          </ControlSelect>
        </Field>
        <Field label="Приложение / репозиторий">
          <ControlSelect
            required
            disabled={!!source}
            value={repositoryId}
            onChange={(e) => setRepository(e.target.value)}
          >
            <option value="">Выберите приложение</option>
            {(applications.data ?? []).map((a) => (
              <option key={a.id} value={a.repositoryId}>
                {a.name}
              </option>
            ))}
          </ControlSelect>
        </Field>
        <ErrorNotice error={projects.error || applications.error} />
        <Field label="Папка в репозитории">
          <ControlInput
            required
            value={path}
            onChange={(e) => setPath(e.target.value)}
            placeholder="docs или backend/docs"
          />
        </Field>
        <Field label="YAML-файл структуры">
          <ControlInput required value={manifest} onChange={(e) => setManifest(e.target.value)} />
        </Field>
        <p className="subtitle">
          Ветка main. Файл структуры находится в корне выбранной папки. После изменения пути
          обновите workflow в репозитории.
        </p>
        <CommandFeedback command={cmd} />
        <div className="actions">
          <Submit busy={cmd.busy} />
          <ControlButton className="btn" type="button" onClick={onClose}>
            Отмена
          </ControlButton>
        </div>
      </form>
    </SourceEditor>
  )
}

export function DocumentationListPage() {
  const session = useUnit($session)
  const sources = useResource<DocumentationSource[]>('/documentation/sources')
  const projects = useResource<Project[]>(allows(session, 'project.read') ? '/projects' : null)
  const [params] = useSearchParams()
  const projectFilter = params.get('project')
  const applications = useResource<Application[]>(
    projectFilter && allows(session, 'application.read', [projectFilter])
      ? '/projects/' + encodeURIComponent(projectFilter) + '/applications'
      : null,
  )
  const applicationById = new Map(applications.data?.map((app) => [app.id, app]))
  const [creating, setCreating] = useState(false)
  const [query, setQuery] = useState('')
  const search = query.trim().toLocaleLowerCase()
  const names = new Map(projects.data?.map((project) => [project.id, project.name]))
  const groups = new Map<string, DocumentationSource[]>()
  for (const source of sources.data ?? []) {
    if (projectFilter && source.projectId !== projectFilter) continue
    const name = names.get(source.projectId) ?? source.repositoryName
    if (
      !(
        name +
        ' ' +
        source.repositoryName +
        ' ' +
        (source.meta?.name ?? '') +
        ' ' +
        (source.meta?.description ?? '') +
        ' ' +
        (applicationById.get(source.applicationId)?.name ?? '')
      )
        .toLocaleLowerCase()
        .includes(search)
    )
      continue
    const group = groups.get(source.projectId) ?? []
    group.push(source)
    groups.set(source.projectId, group)
  }
  const applicationGroups = new Map<string, DocumentationSource[]>()
  if (projectFilter)
    for (const entries of groups.values())
      for (const source of entries) {
        const id = source.applicationId || source.id
        applicationGroups.set(id, [...(applicationGroups.get(id) ?? []), source])
      }
  const canManage = allows(
    session,
    'documentation.manage',
    projectFilter ? [projectFilter] : undefined,
  )
  const projectName = projectFilter
    ? (names.get(projectFilter) ?? groups.get(projectFilter)?.[0]?.repositoryName)
    : undefined

  return (
    <div className="docs-catalog">
      {projectFilter && (
        <nav className="docs-crumbs" aria-label="Путь к документации">
          <Link to="/documentation">Документация</Link>
          <ChevronRight size={13} aria-hidden="true" />
          <span aria-current="page">{projectName ?? 'Проект'}</span>
        </nav>
      )}
      <div className="docs-catalog-header">
        <h1>Документация</h1>
        <div className="row-actions">
          {canManage && (
            <ControlButton
              iconOnly
              className="btn primary docs-admin-action"
              onClick={() => setCreating(true)}
            >
              <Plus /> Подключить репозиторий
            </ControlButton>
          )}
        </div>
      </div>
      <div className="docs-search-row">
        {' '}
        <label className="documentation-search">
          <ControlInput
            aria-label="Поиск документации"
            placeholder={
              projectFilter ? 'Найти приложение или документацию' : 'Найти проект или документацию'
            }
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
      </div>
      {creating && canManage && (
        <SourceForm
          initialProject={projectFilter ?? undefined}
          onClose={() => setCreating(false)}
        />
      )}
      <ErrorNotice error={sources.error} retry={sources.reload} />
      {sources.loading && !sources.data ? (
        <Busy />
      ) : (
        !sources.error &&
        (groups.size ? (
          <div className="docs-project-grid">
            {projectFilter
              ? Array.from(applicationGroups, ([applicationId, entries]) => {
                  const app = applicationById.get(applicationId)
                  if (
                    (sources.data ?? []).filter(
                      (source) =>
                        source.projectId === projectFilter &&
                        (source.applicationId || source.id) === applicationId,
                    ).length === 1
                  ) {
                    const source = entries[0]
                    const title =
                      app?.name || source.meta?.name || source.repositoryName.split('/').at(-1)
                    const caption =
                      source.meta?.name && source.meta.name !== title ? source.meta.name : null
                    return (
                      <Link
                        className="docs-group-card docs-application-card"
                        key={applicationId}
                        to={sourceUrl(source.id)}
                      >
                        <div>
                          <h2>{title}</h2>
                          <ChevronRight size={17} />
                        </div>
                        {caption && <span>{caption}</span>}
                        {(source.meta?.description || app?.description) && (
                          <p>{source.meta?.description || app?.description}</p>
                        )}
                        {!source.latestBuildId && <small>Пока нет публикации</small>}
                      </Link>
                    )
                  }
                  return (
                    <article className="docs-group-card" key={applicationId}>
                      <header className="docs-group-heading">
                        <h2>{app?.name || entries[0].repositoryName.split('/').at(-1)}</h2>
                        <span className="docs-group-count">{entries.length}</span>
                      </header>
                      {app?.description && (
                        <p className="docs-group-description">{app.description}</p>
                      )}
                      <DocumentationLinks entries={entries} />
                    </article>
                  )
                })
              : Array.from(groups, ([id, entries]) => (
                  <article className="docs-group-card" key={id}>
                    <header className="docs-group-heading">
                      <Link to={projectDocs(id)}>
                        <h2>{names.get(id) ?? entries[0].repositoryName.split('/').at(-1)}</h2>
                        <ChevronRight size={17} />
                      </Link>
                      <span className="docs-group-count">{entries.length}</span>
                    </header>
                    <DocumentationLinks entries={entries} />
                  </article>
                ))}
          </div>
        ) : (
          <Panel>
            <Empty>{search ? 'Ничего не найдено' : 'Нет доступной документации'}</Empty>
          </Panel>
        ))
      )}
    </div>
  )
}

function DocumentationLinks({ entries }: { entries: DocumentationSource[] }) {
  return (
    <ul className="docs-source-links">
      {entries.map((source) => {
        const duplicate =
          entries.filter((entry) => entry.repositoryName === source.repositoryName).length > 1
        return (
          <li key={source.id}>
            <Link to={sourceUrl(source.id)}>
              <span>
                <strong>{source.meta?.name || source.repositoryName.split('/').at(-1)}</strong>
                {source.meta?.description && <small>{source.meta.description}</small>}
                {duplicate && !source.meta?.name && source.path && <small>{source.path}</small>}
                {!source.latestBuildId && <small>Пока нет публикации</small>}
              </span>
              <ChevronRight size={16} aria-hidden="true" />
            </Link>
          </li>
        )
      })}
    </ul>
  )
}

const sourceUrl = (id: string) => '/documentation/' + encodeURIComponent(id)
const projectDocs = (id: string) => '/documentation?project=' + encodeURIComponent(id)

export function DocumentationReaderPage() {
  const { sourceId = '', section } = useParams()
  return <DocumentationReader key={sourceId} sourceId={sourceId} section={section} />
}

function DocumentationReader({ sourceId, section }: { sourceId: string; section?: string }) {
  const navigate = useNavigate()
  const session = useUnit($session)
  const cmd = useCommand()
  const menu = useRef<HTMLDetailsElement>(null)
  const base = documentationPath(sourceId)
  const root = sourceUrl(sourceId)
  const [search] = useSearchParams()
  const view = section ?? search.get('view') ?? 'reader'
  const reading = view === 'reader'
  const historyVisible = view === 'history'
  const requestedPage = search.get('page')
  const pageSearch = requestedPage ? '?page=' + encodeURIComponent(requestedPage) : ''
  const articleUrl = root + pageSearch
  const [poll, setPoll] = useState(30000)
  const reader = useResource<{
    source: DocumentationSource
    build: DocumentationBuild | null
    page: { id: string; html: string; commit: string; buildId: string } | null
    requestedBuild: Omit<DocumentationBuild, 'navigation'> | null
  }>(
    reading
      ? base + '/reader' + (requestedPage ? '?pageId=' + encodeURIComponent(requestedPage) : '')
      : null,
    poll,
  )
  const cachedReader = useRef<{ sourceId: string; value: typeof reader.data } | null>(null)
  // Pending navigation retains the displayed document. Errors clear it permanently,
  // so a retry cannot resurrect content after a permission change.
  if (reader.error) cachedReader.current = null
  else if (reader.data) cachedReader.current = { sourceId, value: reader.data }
  const currentReader = reader.error
    ? undefined
    : (reader.data ??
      (cachedReader.current?.sourceId === sourceId ? cachedReader.current.value : undefined))
  const details = useResource<DocumentationSource>(reading ? null : base, 30000)
  const info = reading ? currentReader?.source : details.data
  const source = reading ? { ...reader, data: info } : details
  const project = useResource<Project>(
    info && allows(session, 'project.read', [info.projectId])
      ? '/projects/' + encodeURIComponent(info.projectId)
      : null,
  )
  const canManage = !!info && allows(session, 'documentation.manage', [info.projectId])
  const editing = view === 'settings' && canManage
  const workflowVisible = view === 'workflow' && canManage
  const nav = { ...reader, data: currentReader?.build }
  const pages = flattenPages(nav.data?.navigation ?? [])
  const selected =
    pages.find((page) => page.id === (currentReader?.page?.id ?? requestedPage)) ?? pages[0]
  const page = { ...reader, data: currentReader?.page }
  const history = useResource<DocumentationBuild[]>(
    info && historyVisible ? base + '/builds' : null,
    10000,
  )
  const latest = reading ? currentReader?.requestedBuild : history.data?.[0]
  const building = latest?.status === 'queued' || latest?.status === 'running'
  useEffect(() => setPoll(building ? 3000 : 30000), [building])
  const workflow = useResource<{ filename: string; content: string }>(
    workflowVisible ? base + '/workflow' : null,
  )
  const projectName = project.data?.name ?? info?.repositoryName
  const sectionName = historyVisible
    ? 'История сборок'
    : editing
      ? 'Настройки источника'
      : workflowVisible
        ? 'GitHub Actions'
        : 'Управление источником'

  if (!info)
    return (
      <>
        <ErrorNotice error={source.error} retry={source.reload} />
        {source.loading && <Busy />}
      </>
    )

  return (
    <div className="docs-source-view">
      <div className="docs-source-header">
        <nav className="docs-crumbs" aria-label="Путь к документации">
          <Link to="/documentation">Документация</Link>
          {projectName && (
            <>
              <ChevronRight size={13} aria-hidden="true" />
              <Link to={projectDocs(info.projectId)}>{projectName}</Link>
            </>
          )}
          {project.data && projectName !== info.repositoryName && (
            <>
              <ChevronRight size={13} aria-hidden="true" />
              <Link to={root}>{info.repositoryName}</Link>
            </>
          )}
          <ChevronRight size={13} aria-hidden="true" />
          <span aria-current="page">
            {reading ? (selected?.name ?? info.repositoryName) : sectionName}
          </span>
        </nav>
        {reading ? (
          <div className="docs-source-tools">
            {nav.data && (
              <MobileContents
                root={root}
                navigation={nav.data.navigation}
                selected={selected?.id}
              />
            )}
            <details className="docs-menu" ref={menu}>
              <summary className="btn" aria-label="Действия источника" title="Действия источника">
                <Ellipsis size={17} aria-hidden="true" />
              </summary>
              <div className="docs-menu-items">
                {canManage && (
                  <ControlButton
                    type="button"
                    disabled={cmd.busy || building}
                    onClick={() => {
                      menu.current?.removeAttribute('open')
                      void cmd.run(base + '/builds', { method: 'POST' })
                    }}
                  >
                    <RefreshCw size={15} /> Обновить из GitHub
                  </ControlButton>
                )}
                <Link to={root + '/history' + pageSearch}>
                  <History size={15} /> История сборок
                </Link>
                {canManage && (
                  <>
                    <Link to={root + '/settings' + pageSearch}>
                      <Settings2 size={15} /> Настройки источника
                    </Link>
                    <Link to={root + '/workflow' + pageSearch}>
                      <FileCode size={15} /> GitHub Actions
                    </Link>
                  </>
                )}
              </div>
            </details>
          </div>
        ) : (
          <ButtonLink className="btn" to={articleUrl}>
            <ArrowLeft size={15} /> К чтению
          </ButtonLink>
        )}
      </div>
      <ErrorNotice error={source.error} retry={source.reload} />
      <CommandFeedback command={cmd} />
      {reading && latest && (building || latest.status === 'failed') && (
        <div className="docs-publication" role="status">
          <span className={'documentation-build-status ' + latest.status}>
            <i className="dot" /> {buildLabel(latest.status)}
          </span>
          {latest.error && <span className="documentation-build-error">{latest.error}</span>}
          <Link className="text-link" to={root + '/history' + pageSearch}>
            История сборок
          </Link>
        </div>
      )}
      {reading && (
        <>
          <ErrorNotice error={nav.error} retry={nav.reload} />
          {!info.latestBuildId ? (
            <Panel>
              <Empty>Документация ещё не опубликована.</Empty>
            </Panel>
          ) : nav.loading && !nav.data ? (
            <Busy />
          ) : (
            nav.data && (
              <ReadingPane
                root={root}
                navigation={nav.data.navigation}
                pages={pages}
                selected={selected}
                html={page.data?.html}
                loading={page.loading}
                error={page.error}
                retry={page.reload}
              />
            )
          )}
        </>
      )}
      {!reading && <Heading title={sectionName} subtitle={info.repositoryName} />}
      {!reading && !editing && !workflowVisible && !historyVisible && (
        <Panel>
          <Empty>Раздел недоступен.</Empty>
        </Panel>
      )}
      {editing && (
        <>
          <SourceForm key={info.revision} source={info} onClose={() => navigate(articleUrl)} />
          <Panel title="Отключить документацию" className="documentation-settings">
            <p className="subtitle">
              Документация и история станут недоступны в платформе. Файлы в репозитории сохранятся.
            </p>
            <ControlButton
              className="btn danger"
              disabled={cmd.busy}
              onClick={async () => {
                if (!(await confirmAction('Отключить документацию этого репозитория?'))) return
                const result = await cmd.run(base, {
                  method: 'DELETE',
                  body: { revision: info.revision },
                })
                if (result) navigate(projectDocs(info.projectId))
              }}
            >
              Отключить
            </ControlButton>
          </Panel>
        </>
      )}
      {workflowVisible && (
        <Panel title=".github/workflows/platform-docs.yml" className="documentation-settings">
          <p className="subtitle">
            Сохраните файл в репозитории. Для GitHub App нужны права Contents read, а для GitHub
            Actions доступ к Platform по HTTPS.
          </p>
          <ErrorNotice error={workflow.error} retry={workflow.reload} />
          {workflow.data ? (
            <>
              <ControlButton
                className="btn"
                onClick={() => {
                  const url = URL.createObjectURL(
                    new Blob([workflow.data!.content], { type: 'text/yaml' }),
                  )
                  const link = document.createElement('a')
                  link.href = url
                  link.download = 'platform-docs.yml'
                  link.click()
                  window.setTimeout(() => URL.revokeObjectURL(url), 30000)
                }}
              >
                <Download /> Скачать workflow
              </ControlButton>
              <pre className="documentation-workflow">{workflow.data.content}</pre>
            </>
          ) : (
            workflow.loading && <Busy />
          )}
        </Panel>
      )}
      {historyVisible && (
        <Panel>
          <ErrorNotice error={history.error} retry={history.reload} />
          {history.loading && !history.data ? (
            <Busy />
          ) : (
            !history.error && (
              <Table
                heads={['Начало', 'Коммит', 'Статус', 'Ошибка']}
                rows={(history.data ?? []).map((b) => [
                  date(b.createdAt),
                  b.commit?.slice(0, 8) ?? '—',
                  <span className={'documentation-build-status ' + b.status}>
                    <i className="dot" /> {buildLabel(b.status)}
                  </span>,
                  b.error ?? '—',
                ])}
              />
            )
          )}
        </Panel>
      )}
    </div>
  )
}

function buildLabel(status: DocumentationBuild['status']) {
  return {
    queued: 'В очереди',
    running: 'Сборка',
    published: 'Опубликована',
    unchanged: 'Без изменений',
    failed: 'Ошибка сборки',
    superseded: 'Заменена',
  }[status]
}

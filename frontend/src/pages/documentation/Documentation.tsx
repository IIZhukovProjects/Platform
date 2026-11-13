import { useEffect, useRef, useState } from 'react'
import {
  BookOpen,
  Search,
  ArrowLeft,
  ArrowRight,
  GitBranch,
  GitCommitHorizontal,
  Folder,
  FileText,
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
  type DocumentationPage,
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
import './documentation.css'

function SourceForm({ source, onClose }: { source?: DocumentationSource; onClose: () => void }) {
  const session = useUnit($session),
    projects = useResource<Project[]>('/projects'),
    cmd = useCommand()
  const [revision] = useState(source?.revision)
  const [projectId, setProject] = useState(source?.projectId ?? ''),
    [repositoryId, setRepository] = useState(source?.repositoryId ?? ''),
    [path, setPath] = useState(source?.path ?? 'docs'),
    [manifest, setManifest] = useState(source?.manifest ?? 'docs.yaml')
  const applications = useResource<Application[]>(
    projectId ? '/projects/' + encodeURIComponent(projectId) + '/applications' : null,
  )
  return (
    <Panel title={source ? 'Настройки документации' : 'Подключить документацию'}>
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
          <select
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
          </select>
        </Field>
        <Field label="Приложение / репозиторий">
          <select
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
          </select>
        </Field>
        <ErrorNotice error={projects.error || applications.error} />
        <Field label="Папка в репозитории">
          <input
            required
            value={path}
            onChange={(e) => setPath(e.target.value)}
            placeholder="docs или backend/docs"
          />
        </Field>
        <Field label="YAML-файл структуры">
          <input required value={manifest} onChange={(e) => setManifest(e.target.value)} />
        </Field>
        <p className="subtitle">
          Ветка main. Файл структуры находится в корне выбранной папки. После изменения пути
          обновите workflow в репозитории.
        </p>
        <CommandFeedback command={cmd} />
        <div className="actions">
          <Submit busy={cmd.busy} />
          <button className="btn" type="button" onClick={onClose}>
            Отмена
          </button>
        </div>
      </form>
    </Panel>
  )
}

export function DocumentationListPage() {
  const sources = useResource<DocumentationSource[]>('/documentation/sources', 5000),
    session = useUnit($session),
    [creating, setCreating] = useState(false),
    [query, setQuery] = useState('')
  const canManage = allows(session, 'documentation.manage')
  const visible = (sources.data ?? []).filter((source) =>
    (source.repositoryName + ' ' + source.path)
      .toLocaleLowerCase()
      .includes(query.trim().toLocaleLowerCase()),
  )
  return (
    <>
      <Heading
        title="Документация"
        subtitle="Руководства и справочники проектов"
        actions={
          canManage && (
            <button className="btn primary desktop-control" onClick={() => setCreating(true)}>
              <Plus />
              Подключить репозиторий
            </button>
          )
        }
      />
      {creating && canManage && <SourceForm onClose={() => setCreating(false)} />}
      <ErrorNotice error={sources.error} retry={sources.reload} />
      <Panel className="documentation-library">
        <div className="documentation-library-head">
          <h2>
            Репозитории <span className="documentation-count">{sources.data?.length ?? '—'}</span>
          </h2>
          <label className="documentation-search">
            <Search />
            <input
              aria-label="Поиск документации"
              placeholder="Найти репозиторий"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              type="search"
            />
          </label>
        </div>
        {sources.loading && !sources.data ? (
          <Busy />
        ) : !visible.length ? (
          <Empty>{query ? 'Ничего не найдено' : 'Нет доступной документации'}</Empty>
        ) : (
          <div className="documentation-sources">
            {visible.map((source) => (
              <Link
                key={source.id}
                className="documentation-source"
                to={'/documentation/' + encodeURIComponent(source.id)}
              >
                <span className="documentation-book">
                  <BookOpen />
                </span>
                <div className="documentation-source-name">
                  <h3>{source.repositoryName}</h3>
                  <span>
                    <Folder />
                    {source.path}
                    <span className="documentation-separator">/</span>
                    {source.manifest}
                  </span>
                </div>
                <span className={'badge ' + (source.latestBuildId ? '' : 'gray')}>
                  <i className="dot" />
                  {source.latestBuildId ? 'Опубликована' : 'Нет публикации'}
                </span>
                <span className="documentation-branch">
                  <GitBranch />
                  {source.branch}
                </span>
                <ChevronRight className="documentation-source-arrow" />
              </Link>
            ))}
          </div>
        )}
      </Panel>
    </>
  )
}

function Navigation({
  pages,
  selected,
  query,
}: {
  pages: DocumentationPage[]
  selected: string
  query: string
}) {
  return (
    <ul>
      {pages
        .filter(
          (p) =>
            !query ||
            p.name.toLocaleLowerCase().includes(query) ||
            flattenPages(p.children).some((c) => c.name.toLocaleLowerCase().includes(query)),
        )
        .map((p) => (
          <li key={p.id}>
            {p.path ? (
              <Link
                aria-current={p.id === selected ? 'page' : undefined}
                to={'?page=' + encodeURIComponent(p.id)}
              >
                <FileText />
                {p.name}
              </Link>
            ) : (
              <strong>{p.name}</strong>
            )}
            {p.children.length > 0 && (
              <Navigation pages={p.children} selected={selected} query={query} />
            )}
          </li>
        ))}
    </ul>
  )
}

export function DocumentationReaderPage() {
  const { sourceId = '' } = useParams()
  return <DocumentationReader key={sourceId} sourceId={sourceId} />
}

function DocumentationReader({ sourceId }: { sourceId: string }) {
  const navigate = useNavigate()
  const article = useRef<HTMLElement>(null)
  const previousPage = useRef<string | null>(null)
  const base = documentationPath(sourceId),
    source = useResource<DocumentationSource>(base, 5000),
    session = useUnit($session),
    cmd = useCommand()
  const [search, setSearch] = useSearchParams(),
    [query, setQuery] = useState('')
  const canManage =
    !!source.data && allows(session, 'documentation.manage', [source.data.projectId])
  const view = search.get('view') ?? 'reader'
  const editing = view === 'settings' && canManage
  const workflowVisible = view === 'workflow' && canManage
  const setView = (value: string) => {
    const next = new URLSearchParams(search)
    if (value === 'reader') next.delete('view')
    else next.set('view', value)
    setSearch(next)
  }
  const nav = useResource<DocumentationBuild>(
    source.data?.latestBuildId ? base + '/navigation' : null,
    5000,
  )
  const pages = flattenPages(nav.data?.navigation ?? []),
    selected = search.get('page') ?? pages[0]?.id ?? ''
  const page = useResource<{ html: string; commit: string; buildId: string }>(
    nav.data && selected
      ? base +
          '/pages/' +
          encodeURIComponent(selected) +
          '?buildId=' +
          encodeURIComponent(nav.data.id)
      : null,
  )
  const history = useResource<DocumentationBuild[]>(source.data ? base + '/builds' : null, 4000)
  const latest = history.data?.[0]
  const building = latest?.status === 'queued' || latest?.status === 'running'
  const index = pages.findIndex((p) => p.id === selected)
  const reading = !editing && !workflowVisible && view !== 'history'
  const workflow = useResource<{ filename: string; content: string }>(
    canManage && workflowVisible ? base + '/workflow' : null,
  )
  useEffect(() => {
    if (pages.length && !pages.some((p) => p.id === search.get('page')))
      setSearch(
        (current) => {
          const next = new URLSearchParams(current)
          next.set('page', pages[0].id)
          return next
        },
        { replace: true },
      )
  }, [nav.data?.id])
  useEffect(() => {
    if (!page.data) return
    const changed = previousPage.current !== null && previousPage.current !== selected
    previousPage.current = selected
    let anchor = ''
    try {
      anchor = decodeURIComponent(window.location.hash.slice(1))
    } catch {
      return
    }
    if (!anchor && !changed) return
    const frame = requestAnimationFrame(() => {
      const target = anchor
        ? Array.from(article.current?.querySelectorAll('[id]') ?? []).find(
            (node) => node.id === anchor,
          )
        : article.current
      target?.scrollIntoView({ block: 'start' })
    })
    return () => cancelAnimationFrame(frame)
  }, [page.data, selected])

  return (
    <>
      <Link className="documentation-back" to="/documentation">
        <ArrowLeft />
        Документация
      </Link>
      <Heading
        title={source.data?.repositoryName ?? 'Документация'}
        subtitle={source.data ? source.data.path + ' · main' : undefined}
        actions={
          canManage && (
            <>
              <button
                className="btn primary desktop-control"
                disabled={cmd.busy || building}
                onClick={() => void cmd.run(base + '/builds', { method: 'POST' })}
              >
                <RefreshCw className={building ? 'spin' : undefined} />
                {building ? 'Идёт сборка' : 'Обновить из GitHub'}
              </button>
            </>
          )
        }
      />
      {source.loading && !source.data && <Busy />}
      <ErrorNotice error={source.error} retry={source.reload} />
      <CommandFeedback command={cmd} />
      {source.data && (
        <nav className="tabs documentation-tabs" aria-label="Разделы документации">
          {[
            ['reader', 'Страницы'],
            ['history', 'История сборок'],
            ...(canManage
              ? [
                  ['settings', 'Настройки'],
                  ['workflow', 'GitHub Actions'],
                ]
              : []),
          ].map(([value, label]) => (
            <button
              key={value}
              className={
                (['settings', 'workflow'].includes(value) ? 'tab desktop-control ' : 'tab ') +
                (view === value || (value === 'reader' && reading) ? 'active' : '')
              }
              aria-current={view === value || (value === 'reader' && reading) ? 'page' : undefined}
              onClick={() => setView(value)}
            >
              {label}
            </button>
          ))}
        </nav>
      )}
      {reading && latest && (
        <div className="documentation-publication">
          <span className={'documentation-build-status ' + latest.status}>
            <i className="dot" />
            {buildLabel(latest.status)}
          </span>
          <span>{date(latest.createdAt)}</span>
          {nav.data?.commit && (
            <span>
              <GitCommitHorizontal />
              <code>{nav.data.commit.slice(0, 8)}</code>
            </span>
          )}
          {latest.error && <span className="documentation-build-error">{latest.error}</span>}
        </div>
      )}
      {editing && source.data && (
        <>
          <SourceForm source={source.data} onClose={() => setView('reader')} />
          <Panel title="Отключить документацию" className="documentation-settings">
            <p className="subtitle">
              Документация и история станут недоступны в платформе. Файлы в репозитории сохранятся.
            </p>
            <button
              className="btn danger"
              disabled={cmd.busy}
              onClick={async () => {
                if (window.confirm('Отключить документацию этого репозитория?')) {
                  const result = await cmd.run(base, {
                    method: 'DELETE',
                    body: { revision: source.data!.revision },
                  })
                  if (result) navigate('/documentation')
                }
              }}
            >
              Отключить
            </button>
          </Panel>
        </>
      )}
      {workflowVisible && (
        <Panel title=".github/workflows/platform-docs.yml" className="documentation-settings">
          <p className="subtitle">
            Сохраните этот файл в репозитории. Платформа должна быть доступна GitHub Actions по
            HTTPS; права GitHub App: Contents read. Ключи S3 и платформы в GitHub не требуются.
          </p>
          <ErrorNotice error={workflow.error} />
          {workflow.data ? (
            <>
              <button
                className="btn"
                onClick={() => {
                  const url = URL.createObjectURL(
                      new Blob([workflow.data!.content], { type: 'text/yaml' }),
                    ),
                    link = document.createElement('a')
                  link.href = url
                  link.download = 'platform-docs.yml'
                  link.click()
                  URL.revokeObjectURL(url)
                }}
              >
                <Download />
                Скачать workflow
              </button>
              <pre className="documentation-workflow">{workflow.data.content}</pre>
            </>
          ) : workflow.loading ? (
            <Busy />
          ) : null}
        </Panel>
      )}
      {reading && source.data && !source.data.latestBuildId && (
        <Panel>
          <Empty>
            Документация ещё не опубликована. Добавьте docs.yaml и Markdown-файлы в репозиторий и
            запустите сборку.
          </Empty>
          <pre>{'docs:\n  overview:\n    name: Начало работы\n    path: index.md\n'}</pre>
        </Panel>
      )}
      <ErrorNotice
        error={nav.error || page.error}
        retry={() => {
          nav.reload()
          page.reload()
        }}
      />
      {reading && nav.loading && !nav.data && <Busy />}
      {reading && nav.data && (
        <div className="documentation-layout">
          <aside className="documentation-nav">
            <div className="documentation-nav-title">
              <BookOpen />
              Оглавление <span>{pages.length}</span>
            </div>
            <label className="documentation-search">
              <Search />
              <input
                aria-label="Поиск по оглавлению"
                placeholder="Найти страницу"
                value={query}
                onChange={(e) => setQuery(e.target.value.toLocaleLowerCase())}
              />
            </label>
            <div className="documentation-mobile-select">
              <select
                aria-label="Страница документации"
                value={selected}
                onChange={(e) => setSearch({ page: e.target.value })}
              >
                {pages.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
              </select>
            </div>
            <nav aria-label="Оглавление документации">
              <Navigation pages={nav.data.navigation} selected={selected} query={query} />
            </nav>
            {query && !pages.some((p) => p.name.toLocaleLowerCase().includes(query)) && (
              <Empty>Страницы не найдены</Empty>
            )}
          </aside>
          <Panel className="documentation-reader">
            <div className="documentation-meta">
              <span>
                <FileText />
                {pages.find((p) => p.id === selected)?.name}
              </span>
              <span>
                <GitBranch />
                main
              </span>
            </div>
            {page.loading && !page.data ? (
              <Busy />
            ) : page.data ? (
              <article
                ref={article}
                className="documentation-content"
                dangerouslySetInnerHTML={{ __html: page.data.html }}
              />
            ) : (
              !page.error && <Empty>Выберите страницу</Empty>
            )}
            <div className="documentation-pagination">
              {index > 0 ? (
                <Link to={'?page=' + encodeURIComponent(pages[index - 1].id)}>
                  <ArrowLeft />
                  <span>
                    <small>Предыдущая</small>
                    {pages[index - 1].name}
                  </span>
                </Link>
              ) : (
                <span />
              )}
              {index >= 0 && index < pages.length - 1 && (
                <Link to={'?page=' + encodeURIComponent(pages[index + 1].id)}>
                  <span>
                    <small>Следующая</small>
                    {pages[index + 1].name}
                  </span>
                  <ArrowRight />
                </Link>
              )}
            </div>
          </Panel>
        </div>
      )}
      {view === 'history' && (
        <Panel title="История сборок">
          <ErrorNotice error={history.error} retry={history.reload} />
          <Table
            heads={['Начало', 'Коммит', 'Статус', 'Ошибка']}
            rows={(history.data ?? []).map((b) => [
              date(b.createdAt),
              b.commit?.slice(0, 8) ?? '—',
              <span className={'documentation-build-status ' + b.status}>
                <i className="dot" />
                {buildLabel(b.status)}
              </span>,
              b.error ?? '—',
            ])}
          />
        </Panel>
      )}
    </>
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

import { UserReference } from '../../shared/ui/UserReference'
import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import { Label } from '@gravity-ui/uikit'
import { ModalSurface, type ModalHandle } from '../../shared/ui/ModalSurface'
import {
  ButtonLink,
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { ChevronRight, Eye, EyeOff, History, KeyRound, ListChecks, Plus } from 'lucide-react'
import type { Project } from '../../entities/catalog/types'
import { $session, allows } from '../../entities/session/model'
import type {
  Binding,
  ManagedSecret,
  SecretVersion,
  SecretAudit,
} from '../../entities/secret/types'
import { secretPath } from '../../entities/secret/types'
import { createSecretValue } from '../../features/secret-value/model'
import { isRevisionError, useResource } from '../../shared/api/model'
import type { Page } from '../../shared/api/types'
import { useCursorPages } from '../../shared/api/useCursorPages'
import { LoadMore } from '../../shared/ui/LoadMore'
import {
  Heading,
  Panel,
  Empty,
  Field,
  Submit,
  ErrorNotice,
  Busy,
  Table,
  KV,
  date,
  formData,
  useCommand,
} from '../../shared/ui'
import { BindingSummary, BindingsEditor } from './Bindings'
import './secrets.css'

function useVault() {
  const [vault] = useState(createSecretValue)
  const state = useUnit({
    value: vault.$value,
    error: vault.$error,
    pending: vault.$pending,
  })
  useEffect(() => {
    const hide = () => {
      if (document.hidden) vault.clear()
    }
    document.addEventListener('visibilitychange', hide)
    return () => {
      document.removeEventListener('visibilitychange', hide)
      vault.dispose()
    }
  }, [vault])
  return { ...state, vault }
}
function State({ value }: { value: ManagedSecret['status'] }) {
  return (
    <Label size="xs" theme={value === 'archived' ? 'normal' : 'success'}>
      {value === 'active' ? 'Активен' : 'В архиве'}
    </Label>
  )
}
function Rules({ bindings }: { bindings: Binding[] }) {
  const session = useUnit($session)
  return bindings.length ? (
    <div className="secret-binding-list">
      {bindings.map((b, i) => (
        <div key={i}>
          {i > 0 && <small className="secret-rule-join">ИЛИ</small>}
          <BindingSummary binding={b} />
        </div>
      ))}
    </div>
  ) : (
    <span className="secondary">
      {allows(session, 'secret.read', []) ? 'Только уровень платформы' : 'Нет видимых привязок'}
    </span>
  )
}

function decodeSecretsPage(response: unknown) {
  const page = response as (Page & { items: ManagedSecret[] }) | null
  if (!Array.isArray(page?.items)) throw new Error('API вернул ответ в неизвестном формате.')
  return { items: page.items, nextCursor: page.nextCursor, hasMore: page.hasMore }
}

export function SecretsPage() {
  const session = useUnit($session)
  const projects = useResource<Project[]>(allows(session, 'project.read') ? '/projects' : null)
  const [query, setQuery] = useState('')
  const [search, setSearch] = useState('')
  const [projectId, setProjectId] = useState('')
  const [status, setStatus] = useState('active')
  const searchInput = query.trim()
  const searchPending = searchInput !== search
  useEffect(() => {
    const timeout = setTimeout(() => setSearch(searchInput), 250)
    return () => clearTimeout(timeout)
  }, [searchInput])

  const selectedProject = projectId && allows(session, 'secret.read', [projectId]) ? projectId : ''
  const params = new URLSearchParams({ limit: '100' })
  if (search) params.set('search', search)
  if (status !== 'all') params.set('status', status)
  if (selectedProject) params.set('projectId', selectedProject)
  const resource = useCursorPages({
    path: session && !searchPending ? '/secrets/page?' + params : null,
    decode: decodeSecretsPage,
  })
  const names = new Map(projects.data?.map((project) => [project.id, project.name]))
  const entries = resource.items.map((secret) => ({
    secret,
    projectIds: [...new Set(secret.bindings.map((binding) => binding.projectId))],
  }))
  const label = (id: string) => names.get(id) ?? id
  const projectOptions = new Set([
    ...names.keys(),
    ...(session?.scopedPermissions ?? [])
      .filter((grant) => grant.scope === 'project' && grant.permissions.includes('secret.read'))
      .map((grant) => grant.projectId ?? ''),
    ...entries.flatMap((entry) => entry.projectIds),
    selectedProject,
  ])
  const options = [...projectOptions]
    .filter((id) => id && allows(session, 'secret.read', [id]))
    .sort((a, b) => label(a).localeCompare(label(b), 'ru'))
  const platformRead = allows(session, 'secret.read', [])
  return (
    <>
      <Heading
        title="Секреты"
        actions={
          allows(session, 'secret.create', []) && (
            <ButtonLink className="btn primary desktop-control" to="/secrets/new" iconOnly>
              <Plus />
              Создать секрет
            </ButtonLink>
          )
        }
      />
      <Panel className="secret-catalog">
        <div className="secret-filters">
          <Field label="Поиск">
            <ControlInput
              type="search"
              maxLength={128}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Название или описание"
            />
          </Field>
          <Field label="Проект">
            <ControlSelect
              aria-label="Проект"
              value={selectedProject}
              onChange={(e) => setProjectId(e.target.value)}
            >
              <option value="">Все проекты</option>
              {options.map((id) => (
                <option key={id} value={id}>
                  {label(id)}
                </option>
              ))}
            </ControlSelect>
          </Field>
          <Field label="Статус">
            <ControlSelect value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="active">Активные</option>
              <option value="archived">Архив</option>
              <option value="all">Все</option>
            </ControlSelect>
          </Field>
        </div>
        <ErrorNotice error={resource.error} retry={resource.retry} stale={entries.length > 0} />
        {!resource.ready && (resource.loading || searchPending) && <Busy />}
        {resource.ready &&
          (entries.length ? (
            <Table
              heads={['Секрет', 'Проекты', 'Версия', 'Статус', 'Обновлён']}
              rowKeys={entries.map(({ secret }) => secret.id)}
              rows={entries.map(({ secret, projectIds }) => {
                const names = (
                  selectedProject && projectIds.includes(selectedProject)
                    ? [selectedProject, ...projectIds.filter((id) => id !== selectedProject)]
                    : projectIds
                ).map(label)
                return [
                  <div className="secret-list-name">
                    <KeyRound size={16} aria-hidden="true" />
                    <div>
                      <Link className="text-link" to={secretPath(secret.id)}>
                        {secret.name}
                      </Link>
                      {secret.description && (
                        <span className="secondary">{secret.description}</span>
                      )}
                    </div>
                  </div>,
                  names.length ? (
                    <span className="secret-binding" title={names.join(', ')}>
                      {names.slice(0, 2).join(', ')}
                      {names.length > 2 && (
                        <span className="secondary secret-project-count"> +{names.length - 2}</span>
                      )}
                    </span>
                  ) : (
                    <span className="secondary">
                      {platformRead ? 'Уровень платформы' : 'Нет видимых привязок'}
                    </span>
                  ),
                  `v${secret.currentVersion}`,
                  <State value={secret.status} />,
                  date(secret.updatedAt),
                ]
              })}
            />
          ) : (
            <Empty>Секреты не найдены.</Empty>
          ))}
        {resource.hasMore && (
          <LoadMore
            load={resource.error ? resource.retry : resource.loadMore}
            busy={resource.loading}
            automatic={!resource.error}
          />
        )}
      </Panel>
    </>
  )
}
export function NewSecretPage() {
  const session = useUnit($session),
    navigate = useNavigate(),
    secure = useVault()
  const [bindings, setBindings] = useState<Binding[]>([])
  const canBind = allows(session, 'secret.bind', [])
  if (!allows(session, 'secret.create', []))
    return (
      <Panel>
        <p className="empty">Нет права на создание секретов.</p>
      </Panel>
    )
  return (
    <>
      <SecretBreadcrumb current={{ title: 'Новый секрет', path: '/secrets/new' }} />
      <Heading title="Новый секрет" />
      <Panel className="catalog-editor desktop-control">
        <form
          className="form"
          autoComplete="off"
          onSubmit={async (e) => {
            const form = e.currentTarget,
              d = formData(e)
            if (
              await secure.vault.save('/secrets', 'POST', {
                name: d.name,
                description: d.description,
                value: d.value,
                bindings,
              })
            ) {
              form.reset()
              navigate('/secrets')
            }
          }}
        >
          <MetadataFields />
          <ValueField label="Значение" />
          {canBind && <BindingsEditor value={bindings} onChange={setBindings} />}
          <ErrorNotice error={secure.error} />
          <div className="row-actions">
            <Submit busy={secure.pending}>Создать секрет</Submit>
            <ButtonLink className="btn" to="/secrets">
              Отмена
            </ButtonLink>
          </div>
        </form>
      </Panel>
      <p className="mobile-only subtitle">Создание секретов доступно на большом экране.</p>
    </>
  )
}
function MetadataFields({ record }: { record?: ManagedSecret }) {
  return (
    <>
      <Field label="Название" hint="Метаданные открыты. Не указывайте здесь чувствительные данные.">
        <ControlInput autoFocus required name="name" maxLength={128} defaultValue={record?.name} />
      </Field>
      <Field label="Описание">
        <ControlTextarea name="description" maxLength={4096} defaultValue={record?.description} />
      </Field>
    </>
  )
}
function ValueField({ label }: { label: string }) {
  return (
    <Field label={label}>
      <ControlTextarea
        className="secret-input"
        name="value"
        required
        minLength={1}
        maxLength={65536}
        rows={4}
        autoComplete="off"
        autoCorrect="off"
        autoCapitalize="off"
        spellCheck={false}
      />
    </Field>
  )
}

function SecretBreadcrumb({
  detail,
  current,
}: {
  detail?: { title: string; path: string }
  current: { title: string; path: string }
}) {
  return (
    <PageBreadcrumb
      items={[
        { label: 'Секреты', to: '/secrets' },
        ...(detail ? [{ label: detail.title, to: detail.path }] : []),
        { label: current.title, to: current.path },
      ]}
    />
  )
}

function SecretEditDialog({
  title,
  onClose,
  busy,
  children,
}: {
  title: string
  onClose: () => void
  busy: boolean
  children: ReactNode
}) {
  const dialog = useRef<ModalHandle>(null)
  useEffect(() => {
    const element = dialog.current
    element?.showModal()
    return () => element?.close()
  }, [])
  return (
    <ModalSurface
      ref={dialog}
      className="secret-editor-dialog"
      aria-labelledby="secret-editor-title"
      onCancel={(event) => {
        event.preventDefault()
        if (!busy) onClose()
      }}
    >
      <h2 id="secret-editor-title">{title}</h2>
      {children}
    </ModalSurface>
  )
}

export function SecretPage() {
  const { id = '', tab = '' } = useParams()
  return <SecretCard key={id + '/' + tab} id={id} tab={tab} />
}
function SecretCard({ id, tab }: { id: string; tab: string }) {
  const path = secretPath(id),
    resource = useResource<ManagedSecret>(path),
    session = useUnit($session)
  const secure = useVault(),
    cmd = useCommand()
  const [editor, setEditor] = useState<'metadata' | 'bindings' | 'value' | 'archive' | null>(null)
  // Freeze the editor snapshot: refreshes must never silently replace If-Match.
  const [snapshot, setSnapshot] = useState<ManagedSecret | null>(null)
  const [bindings, setBindings] = useState<Binding[]>([])
  const canAudit = allows(session, 'secret.audit.read', [])
  const versions = useResource<SecretVersion[]>(tab === 'versions' ? path + '/versions' : null)
  const audit = useResource<SecretAudit[]>(
    tab === 'audit' && canAudit ? path + '/audit-events' : null,
  )
  const record = resource.data
  const close = () => {
    secure.vault.clear()
    cmd.reset()
    setEditor(null)
    setSnapshot(null)
  }
  const reload = () => {
    close()
    void resource.reload()
  }
  // A session refresh can revoke access while the card remains mounted.
  const canReveal =
    !!record &&
    record.status === 'active' &&
    allows(
      session,
      'secret.reveal',
      record.bindings.map((b) => b.projectId),
    )
  useEffect(() => {
    secure.vault.clear()
  }, [session, canReveal, record?.status, secure.vault])
  if (!record)
    return (
      <>
        <ErrorNotice error={resource.error} retry={resource.reload} />
        {resource.loading && <Busy />}
      </>
    )
  const active = record.status === 'active',
    global = (permission: string) => allows(session, permission, [])
  const canBind =
    global('secret.bind') &&
    global('secret.read') &&
    record.bindings.every((b) => allows(session, 'project.update', [b.projectId]))
  const open = (kind: typeof editor) => {
    close()
    setSnapshot(structuredClone(record))
    setBindings(structuredClone(record.bindings))
    setEditor(kind)
  }
  const editorError = editor === 'value' ? secure.error : cmd.error
  const title = tab === 'versions' ? 'История версий' : tab === 'audit' ? 'Аудит' : record.name
  return (
    <>
      <SecretBreadcrumb
        detail={tab ? { title: record.name, path } : undefined}
        current={{ title, path: tab ? path + '/' + tab : path }}
      />
      <Heading
        title={title}
        subtitle={tab ? undefined : record.description}
        actions={!tab && <State value={record.status} />}
      />
      <ErrorNotice error={resource.error} retry={resource.reload} />
      {!tab && (
        <>
          <div className="secret-overview">
            <div>
              <Panel
                title="Значение"
                action={
                  canReveal && (
                    <ControlButton
                      className="btn"
                      disabled={secure.pending}
                      onClick={() =>
                        secure.value ? secure.vault.clear() : void secure.vault.reveal(path)
                      }
                    >
                      {secure.value ? <EyeOff /> : <Eye />}
                      {secure.value ? 'Скрыть' : 'Раскрыть значение'}
                    </ControlButton>
                  )
                }
              >
                <div className="secret-card-body">
                  {secure.value ? (
                    <>
                      <span className="secondary">Версия {secure.value.version}</span>
                      <pre className="secret-plaintext" aria-label="Раскрытое значение">
                        {secure.value.value}
                      </pre>
                    </>
                  ) : (
                    <p className="secret-mask" aria-label="Значение скрыто">
                      ••••••••••••••••
                    </p>
                  )}
                  {!canReveal && (
                    <p className="form-hint">
                      {active
                        ? 'Для раскрытия требуется право secret.reveal.'
                        : 'Архивный секрет нельзя раскрыть или изменить.'}
                    </p>
                  )}
                  {active && global('secret.update') && (
                    <ControlButton
                      disabled={secure.pending || cmd.busy}
                      className="text-link desktop-control"
                      onClick={() => open('value')}
                    >
                      Изменить значение
                    </ControlButton>
                  )}
                  {!editor && <ErrorNotice error={secure.error} />}
                </div>
              </Panel>
              <Panel
                title="Привязки"
                action={
                  active &&
                  canBind && (
                    <ControlButton
                      disabled={secure.pending || cmd.busy}
                      className="btn desktop-control"
                      onClick={() => open('bindings')}
                    >
                      Изменить привязки
                    </ControlButton>
                  )
                }
              >
                <div className="secret-card-body">
                  <Rules bindings={record.bindings} />
                  {global('secret.bind') && !global('secret.read') && (
                    <p className="form-hint">
                      Для безопасного редактирования всех правил требуется глобальное secret.read:
                      часть привязок может быть скрыта.
                    </p>
                  )}
                </div>
              </Panel>
            </div>
            <div>
              <Panel
                title="Метаданные"
                action={
                  active &&
                  global('secret.update') && (
                    <ControlButton
                      disabled={secure.pending || cmd.busy}
                      className="btn desktop-control"
                      onClick={() => open('metadata')}
                    >
                      Редактировать
                    </ControlButton>
                  )
                }
              >
                <div className="detail-body">
                  <KV label="Текущая версия">v{record.currentVersion}</KV>
                  <KV label="Создан">{date(record.createdAt)}</KV>
                  <KV label="Обновлён">{date(record.updatedAt)}</KV>
                  <KV label="Автор">
                    <UserReference id={record.createdBy} />
                  </KV>
                </div>
              </Panel>
              <Panel>
                <Link to={path + '/versions'} className="secret-section-link">
                  <History size={16} aria-hidden="true" />
                  <strong>История версий</strong>
                  <ChevronRight size={14} aria-hidden="true" />
                </Link>
                {canAudit && (
                  <Link to={path + '/audit'} className="secret-section-link">
                    <ListChecks size={16} aria-hidden="true" />
                    <strong>Аудит</strong>
                    <ChevronRight size={14} aria-hidden="true" />
                  </Link>
                )}
              </Panel>
              {active && global('secret.delete') && (
                <div className="row-actions desktop-control">
                  <ControlButton
                    disabled={secure.pending || cmd.busy}
                    className="btn danger"
                    onClick={() => open('archive')}
                  >
                    Архивировать секрет
                  </ControlButton>
                </div>
              )}
            </div>
          </div>
          {editor && snapshot && (
            <SecretEditDialog
              onClose={close}
              busy={secure.pending || cmd.busy}
              title={
                {
                  metadata: 'Изменить метаданные',
                  bindings: 'Изменить привязки',
                  value: 'Изменить общее значение',
                  archive: 'Архивировать секрет',
                }[editor]
              }
            >
              <form
                key={editor}
                className="form"
                autoComplete="off"
                onSubmit={async (e) => {
                  if (secure.pending || cmd.busy || isRevisionError(editorError)) {
                    e.preventDefault()
                    return
                  }
                  const form = e.currentTarget,
                    d = formData(e)
                  if (editor === 'value') {
                    if (
                      await secure.vault.save(path, 'PATCH', { value: d.value }, snapshot.revision)
                    ) {
                      form.reset()
                      close()
                    }
                  } else {
                    const result = await cmd.run(path, {
                      method: editor === 'archive' ? 'DELETE' : 'PATCH',
                      revision: snapshot.revision,
                      body:
                        editor === 'archive'
                          ? undefined
                          : editor === 'bindings'
                            ? { bindings }
                            : { name: d.name, description: d.description },
                    })
                    if (result) close()
                  }
                }}
              >
                {editor === 'metadata' && <MetadataFields record={snapshot} />}
                {editor === 'bindings' && (
                  <BindingsEditor value={bindings} onChange={setBindings} />
                )}
                {editor === 'value' && (
                  <>
                    <p>
                      Новое значение заменит общее значение для всех привязок и создаст версию{' '}
                      {snapshot.currentVersion + 1}.
                    </p>
                    <p className="form-hint">Использующие проекты по доступным вам привязкам:</p>
                    <ProjectImpact bindings={snapshot.bindings} />
                    {!global('secret.read') && (
                      <p className="form-hint">
                        Часть проектов может быть скрыта из-за прав доступа.
                      </p>
                    )}
                    <ValueField label="Новое значение" />
                    <ControlInput type="checkbox" required className="check-field">
                      Подтверждаю изменение общего значения
                    </ControlInput>
                  </>
                )}
                {editor === 'archive' && (
                  <>
                    <p>
                      Секрет «{snapshot.name}» станет недоступен для раскрытия и изменений. Версии и
                      аудит сохранятся.
                    </p>
                    <ControlInput type="checkbox" required className="check-field">
                      Подтверждаю архивирование
                    </ControlInput>
                  </>
                )}
                {editorError && (
                  <div role="alert" className="text-red">
                    {isRevisionError(editorError)
                      ? 'Секрет изменился. Обновите карточку и повторите правку.'
                      : editor === 'value'
                        ? 'Не удалось изменить значение.'
                        : editorError.message}
                  </div>
                )}
                {editor !== 'value' && <ErrorNotice error={editorError} widget={false} />}
                {isRevisionError(editorError) && (
                  <ControlButton type="button" className="text-link" onClick={reload}>
                    Обновить карточку
                  </ControlButton>
                )}
                <div className="row-actions">
                  <ControlButton
                    type="button"
                    className="btn"
                    onClick={close}
                    disabled={secure.pending || cmd.busy}
                  >
                    Отмена
                  </ControlButton>
                  {editor === 'archive' ? (
                    <ControlButton
                      type="submit"
                      className="btn danger"
                      disabled={cmd.busy || isRevisionError(editorError)}
                    >
                      Архивировать
                    </ControlButton>
                  ) : (
                    <Submit
                      busy={secure.pending || cmd.busy}
                      disabled={isRevisionError(editorError)}
                    />
                  )}
                </div>
              </form>
            </SecretEditDialog>
          )}
        </>
      )}
      {tab === 'versions' && (
        <Panel>
          <ErrorNotice error={versions.error} retry={versions.reload} />
          {!versions.data && versions.loading ? (
            <Busy />
          ) : (
            <Table
              heads={['Версия', 'Создана', 'Автор', 'Значение']}
              rows={(versions.data ?? []).map((v) => [
                <span>
                  v{v.version}
                  {v.version === record.currentVersion && (
                    <small className="secondary">Текущая</small>
                  )}
                </span>,
                date(v.createdAt),
                <UserReference id={v.createdBy} />,
                canReveal ? (
                  <ControlButton
                    className="btn"
                    disabled={secure.pending}
                    onClick={() => {
                      secure.vault.clear()
                      void secure.vault.reveal(path, v.version)
                    }}
                  >
                    Раскрыть v{v.version}
                  </ControlButton>
                ) : (
                  'Скрыто'
                ),
              ])}
            />
          )}
          {secure.value && (
            <div className="secret-card-body">
              <div className="row-actions">
                <strong>Версия {secure.value.version}</strong>
                <ControlButton className="btn" onClick={() => secure.vault.clear()}>
                  Скрыть
                </ControlButton>
              </div>
              <pre className="secret-plaintext" aria-label="Раскрытое значение">
                {secure.value.value}
              </pre>
            </div>
          )}
          <ErrorNotice error={secure.error} />
        </Panel>
      )}
      {tab === 'audit' &&
        (canAudit ? (
          <Panel>
            <ErrorNotice error={audit.error} retry={audit.reload} />
            {!audit.data && audit.loading ? (
              <Busy />
            ) : (
              <Table
                heads={['Время', 'Действие', 'Пользователь', 'Версия']}
                rows={(audit.data ?? []).map((a) => [
                  date(a.createdAt),
                  (
                    {
                      create: 'Создание',
                      'update-value': 'Изменение значения',
                      'update-metadata': 'Метаданные / привязки',
                      reveal: 'Раскрытие',
                      'reveal-runtime': 'Чтение сервисом',
                      archive: 'Архивирование',
                    } as Record<string, string>
                  )[a.action] ?? a.action,
                  <UserReference id={a.actorId} />,
                  `v${a.version}`,
                ])}
              />
            )}
          </Panel>
        ) : (
          <Panel>
            <p className="empty">Нет права на просмотр аудита.</p>
          </Panel>
        ))}
      {tab && !['versions', 'audit'].includes(tab) && (
        <Panel>
          <p className="empty">Раздел не найден.</p>
        </Panel>
      )}
    </>
  )
}
function ProjectImpact({ bindings }: { bindings: Binding[] }) {
  const unique = [...new Set(bindings.map((b) => b.projectId))]
  return unique.length ? (
    <ul>
      {unique.map((id) => (
        <li key={id}>
          <BindingSummary binding={{ projectId: id }} />
        </li>
      ))}
    </ul>
  ) : (
    <p>Нет видимых привязок к проектам; секрет может использоваться на уровне платформы.</p>
  )
}

import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { Eye, EyeOff, Plus } from 'lucide-react'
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
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Empty,
  Field,
  Submit,
  ErrorNotice,
  Busy,
  Table,
  Tabs,
  KV,
  date,
  formData,
  useCommand,
} from '../../shared/ui'
import { BindingSummary, BindingsEditor } from './Bindings'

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
    <span className={'badge ' + (value === 'archived' ? 'gray' : '')}>
      {value === 'active' ? 'Активен' : 'В архиве'}
    </span>
  )
}
function Rules({ bindings }: { bindings: Binding[] }) {
  const session = useUnit($session)
  return bindings.length ? (
    <div className="secret-binding-list">
      {bindings.map((b, i) => (
        <div key={i}>
          {i > 0 && <small className="secondary">ИЛИ </small>}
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

export function SecretsPage() {
  const session = useUnit($session),
    resource = useResource<ManagedSecret[]>('/secrets')
  const projects = useResource<Project[]>(allows(session, 'project.read') ? '/projects' : null)
  const [query, setQuery] = useState(''),
    [projectId, setProjectId] = useState(''),
    [status, setStatus] = useState('active')
  const names = new Map(projects.data?.map((project) => [project.id, project.name]))
  const entries = (resource.data ?? []).map((secret) => ({
    secret,
    projectIds: [...new Set(secret.bindings.map((binding) => binding.projectId))],
  }))
  const label = (id: string) => names.get(id) ?? id
  const options = [...new Set(entries.flatMap((entry) => entry.projectIds))].sort((a, b) =>
    label(a).localeCompare(label(b), 'ru'),
  )
  const selectedProject = options.includes(projectId) ? projectId : ''
  const search = query.trim().toLocaleLowerCase('ru')
  const visible = entries.filter(
    ({ secret, projectIds }) =>
      (status === 'all' || secret.status === status) &&
      (!selectedProject || projectIds.includes(selectedProject)) &&
      (secret.name + ' ' + secret.description).toLocaleLowerCase('ru').includes(search),
  )
  const platformRead = allows(session, 'secret.read', [])
  return (
    <>
      <Heading
        title="Секреты"
        actions={
          allows(session, 'secret.create', []) && (
            <Link className="btn primary desktop-control" to="/secrets/new">
              <Plus />
              Создать секрет
            </Link>
          )
        }
      />
      <Panel>
        <div className="secret-filters">
          <Field label="Поиск">
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Название или описание"
            />
          </Field>
          <Field label="Проект">
            <select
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
            </select>
          </Field>
          <Field label="Статус">
            <select value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="active">Активные</option>
              <option value="archived">Архив</option>
              <option value="all">Все</option>
            </select>
          </Field>
        </div>
        <ErrorNotice error={resource.error} retry={resource.reload} />
        {!resource.data && resource.loading ? (
          <Busy />
        ) : (
          resource.data &&
          (visible.length ? (
            <Table
              heads={['Секрет', 'Проекты', 'Версия', 'Статус', 'Обновлён']}
              rows={visible.map(({ secret, projectIds }) => {
                const names = (
                  selectedProject
                    ? [selectedProject, ...projectIds.filter((id) => id !== selectedProject)]
                    : projectIds
                ).map(label)
                return [
                  <>
                    <Link className="text-link" to={secretPath(secret.id)}>
                      {secret.name}
                    </Link>
                    {secret.description && <span className="secondary">{secret.description}</span>}
                  </>,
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
          ))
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
      <Heading
        title="Новый секрет"
        actions={
          <Link className="btn" to="/secrets">
            Закрыть
          </Link>
        }
      />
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
          <Submit busy={secure.pending}>Создать секрет</Submit>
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
        <input autoFocus required name="name" maxLength={128} defaultValue={record?.name} />
      </Field>
      <Field label="Описание">
        <textarea name="description" maxLength={4096} defaultValue={record?.description} />
      </Field>
    </>
  )
}
function ValueField({ label }: { label: string }) {
  return (
    <Field label={label}>
      <textarea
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
  return (
    <>
      <div className="back-link">
        <Link className="text-link" to="/secrets">
          ← Все секреты
        </Link>
      </div>
      <Heading
        title={record.name}
        subtitle={record.description}
        actions={
          <>
            <State value={record.status} />
            <Link className="btn" to="/secrets">
              Закрыть карточку
            </Link>
          </>
        }
      />
      <ErrorNotice error={resource.error} retry={resource.reload} />
      <Tabs
        items={[
          [path, 'Секрет'],
          [path + '/versions', 'Версии'],
          ...(canAudit ? [[path + '/audit', 'Аудит'] as [string, string]] : []),
        ]}
      />
      {!tab && (
        <>
          <Panel
            title="Значение"
            action={
              canReveal && (
                <button
                  className="btn"
                  disabled={secure.pending}
                  onClick={() =>
                    secure.value ? secure.vault.clear() : void secure.vault.reveal(path)
                  }
                >
                  {secure.value ? <EyeOff /> : <Eye />}
                  {secure.value ? 'Скрыть' : 'Раскрыть значение'}
                </button>
              )
            }
          >
            <div className="form">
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
                <button
                  disabled={secure.pending || cmd.busy}
                  className="btn desktop-control"
                  onClick={() => open('value')}
                >
                  Изменить значение
                </button>
              )}
              {!editor && <ErrorNotice error={secure.error} />}
            </div>
          </Panel>
          <Panel
            title="Метаданные"
            action={
              active &&
              global('secret.update') && (
                <button
                  disabled={secure.pending || cmd.busy}
                  className="btn desktop-control"
                  onClick={() => open('metadata')}
                >
                  Изменить метаданные
                </button>
              )
            }
          >
            <div className="detail-body">
              <KV label="Текущая версия">v{record.currentVersion}</KV>
              <KV label="Создан">{date(record.createdAt)}</KV>
              <KV label="Обновлён">{date(record.updatedAt)}</KV>
              <KV label="Автор">{record.createdBy}</KV>
              <KV label="Revision">{record.revision}</KV>
            </div>
          </Panel>
          <Panel
            title="Правила доступности"
            action={
              active &&
              canBind && (
                <button
                  disabled={secure.pending || cmd.busy}
                  className="btn desktop-control"
                  onClick={() => open('bindings')}
                >
                  Изменить привязки
                </button>
              )
            }
          >
            <div className="form">
              <Rules bindings={record.bindings} />
              {global('secret.bind') && !global('secret.read') && (
                <p className="form-hint">
                  Для безопасного редактирования всех правил требуется глобальное secret.read: часть
                  привязок может быть скрыта.
                </p>
              )}
              <p className="form-hint">
                Все условия внутри правила действуют вместе; разные правила — альтернативы. Видны
                только привязки к проектам с правом чтения секретов.
              </p>
            </div>
          </Panel>
          {active && global('secret.delete') && (
            <div className="row-actions desktop-control">
              <button
                disabled={secure.pending || cmd.busy}
                className="btn danger"
                onClick={() => open('archive')}
              >
                Архивировать секрет
              </button>
            </div>
          )}
          {editor && snapshot && (
            <Panel
              className="catalog-editor desktop-control"
              title={
                {
                  metadata: 'Изменить метаданные',
                  bindings: 'Изменить привязки',
                  value: 'Изменить общее значение',
                  archive: 'Архивировать секрет',
                }[editor]
              }
              action={
                <button className="btn" onClick={close}>
                  Отмена
                </button>
              }
            >
              <form
                key={editor}
                className="form"
                autoComplete="off"
                onSubmit={async (e) => {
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
                    <p className="form-hint">
                      При ограниченных правах чтения часть проектов может быть скрыта сервером.
                    </p>
                    <ValueField label="Новое значение" />
                    <label className="check-field">
                      <input type="checkbox" required />
                      Подтверждаю изменение общего значения
                    </label>
                  </>
                )}
                {editor === 'archive' && (
                  <>
                    <p>
                      Секрет «{snapshot.name}» станет недоступен для раскрытия и изменений. Версии и
                      аудит сохранятся.
                    </p>
                    <label className="check-field">
                      <input type="checkbox" required />
                      Подтверждаю архивирование
                    </label>
                  </>
                )}
                <ErrorNotice
                  error={editor === 'value' ? secure.error : cmd.error}
                  retry={reload}
                  widget={false}
                />
                <Submit busy={secure.pending || cmd.busy}>
                  {editor === 'archive' ? 'Архивировать' : 'Сохранить'}
                </Submit>
              </form>
            </Panel>
          )}
        </>
      )}
      {tab === 'versions' && (
        <Panel title="История версий">
          <div className="form-hint padded">
            Исторические значения раскрываются отдельной кнопкой с проверкой права.
          </div>
          <ErrorNotice error={versions.error} retry={versions.reload} />
          {!versions.data && versions.loading ? (
            <Busy />
          ) : (
            <Table
              heads={['Версия', 'Создана', 'Автор', 'Значение']}
              rows={(versions.data ?? []).map((v) => [
                `v${v.version}`,
                date(v.createdAt),
                v.createdBy,
                canReveal ? (
                  <button
                    className="btn"
                    disabled={secure.pending}
                    onClick={() => {
                      secure.vault.clear()
                      void secure.vault.reveal(path, v.version)
                    }}
                  >
                    Раскрыть v{v.version}
                  </button>
                ) : (
                  'Скрыто'
                ),
              ])}
            />
          )}
          {secure.value && (
            <div className="form">
              <div className="row-actions">
                <strong>Версия {secure.value.version}</strong>
                <button className="btn" onClick={() => secure.vault.clear()}>
                  Скрыть
                </button>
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
          <Panel title="Аудит">
            <p className="form-hint padded">
              Успешные изменения и раскрытия. Значения и неудачные попытки не включаются.
            </p>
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
                      archive: 'Архивирование',
                    } as Record<string, string>
                  )[a.action] ?? a.action,
                  a.actorId,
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

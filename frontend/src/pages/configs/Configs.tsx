import { UserReference } from '../../shared/ui/UserReference'
import { JsonCode, JsonEditor } from '../../shared/ui/JsonCode'
import { EditorDialog } from '../../shared/ui/EditorDialog'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ButtonLink, ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useState, type FormEvent } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { ChevronRight, Pencil, History, SlidersHorizontal, Trash2 } from 'lucide-react'
import { Label } from '@gravity-ui/uikit'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { isRevisionError, useResource } from '../../shared/api/model'
import {
  Busy,
  ErrorNotice,
  Empty,
  KV,
  Field,
  Heading,
  Panel,
  Submit,
  Table,
  date,
  useCommand,
} from '../../shared/ui'

import { PageBreadcrumb } from '../../shared/ui/PageBreadcrumb'
import './configs.css'

import {
  isObject,
  jsonEqual,
  readConfig,
  schemaHint,
  validateConfig,
  withDefaults,
  type Schema,
  type Values,
} from './schema'

type ConfigUsage = {
  status?: 'active' | 'unused'
  canDelete?: boolean
}
type Summary = ConfigUsage & {
  id: string
  projectId: string
  applicationName: string
  environmentName: string
  serviceName: string
  schemaVersion: string
  revision: number
}
type Revision = {
  revision: number
  values: Values
  createdAt: string
  createdBy: string
  restoredFrom?: number
}
type Detail = ConfigUsage & {
  id: string
  projectId: string
  schemaVersion: string
  schema: Schema
  published: Revision | null
}

export function ConfigListPage() {
  const session = useUnit($session)
  const permitted = allows(session, 'config.read')
  const configs = useResource<Summary[]>(permitted ? '/configurations' : null)
  const [query, setQuery] = useState('')
  const [environment, setEnvironment] = useState('')
  const all = (configs.data ?? []).filter((item) =>
    allows(session, 'config.read', [item.projectId]),
  )
  const environments = [...new Set(all.map((item) => item.environmentName))].sort()
  const search = query.trim().toLocaleLowerCase('ru')
  const filtered = all.filter(
    (item) =>
      (!environment || item.environmentName === environment) &&
      [item.serviceName, item.applicationName].some((name) =>
        name.toLocaleLowerCase('ru').includes(search),
      ),
  )
  return (
    <>
      <Heading title="Конфигурации" />
      {!permitted ? (
        <Panel>
          <Empty>У вас нет доступа к конфигурациям.</Empty>
        </Panel>
      ) : (
        <Panel>
          <div className="section-filters config-filters">
            <Field label="Поиск">
              <ControlInput
                type="search"
                aria-label="Поиск конфигураций"
                placeholder="Сервис или приложение"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </Field>
            <Field label="Окружение">
              <ControlSelect
                aria-label="Окружение"
                value={environment}
                onChange={(event) => setEnvironment(event.target.value)}
              >
                <option value="">Все окружения</option>
                {environments.map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </ControlSelect>
            </Field>
          </div>
          <ErrorNotice error={configs.error} retry={configs.reload} />
          {!configs.data && configs.loading ? (
            <Busy />
          ) : (
            configs.data &&
            (filtered.length ? (
              <Table
                heads={['Сервис', 'Окружение', 'Ревизия', 'Статус', '']}
                rowKeys={filtered.map((item) => item.id)}
                rows={filtered.map((item) => [
                  <div className="config-list-name">
                    <SlidersHorizontal size={16} aria-hidden="true" />
                    <div>
                      <Link className="text-link" to={configUrl(item.id)}>
                        {item.serviceName}
                      </Link>
                      <span className="secondary">{item.applicationName}</span>
                    </div>
                  </div>,
                  item.environmentName,
                  item.revision ? `v${item.revision}` : 'Не опубликована',
                  <ConfigStatus status={item.status} />,
                  !configs.error &&
                    item.status === 'unused' &&
                    item.canDelete &&
                    allows(session, 'config.schema.manage', [item.projectId]) && (
                      <DeleteConfig
                        name={item.serviceName}
                        path={configUrl(item.id)}
                        revision={item.revision}
                        refresh={configs.reload}
                      />
                    ),
                ])}
              />
            ) : (
              <Empty>Конфигурации не найдены.</Empty>
            ))
          )}
        </Panel>
      )}
    </>
  )
}

const configUrl = (id: string) => '/configurations/' + encodeURIComponent(id)

function ConfigStatus({ status }: { status?: ConfigUsage['status'] }) {
  return (
    <Label size="s" theme={status === 'active' ? 'success' : 'normal'}>
      {status === 'active' ? 'Активная' : status === 'unused' ? 'Неактивная' : 'Не определён'}
    </Label>
  )
}

function DeleteConfig({
  name,
  path,
  revision,
  refresh,
  onDeleted,
}: {
  name: string
  path: string
  revision: number
  refresh: () => void
  onDeleted?: () => void
}) {
  const remove = useCommand()
  return (
    <div>
      <ControlButton
        className="btn danger"
        iconOnly
        disabled={remove.busy}
        onClick={async () => {
          if (!(await confirmAction(`Удалить конфигурацию «${name}»?`))) return
          if (await remove.run(path, { method: 'DELETE', revision })) onDeleted?.()
          else refresh()
        }}
      >
        <Trash2 size={16} aria-hidden="true" />
        Удалить конфигурацию
      </ControlButton>
      <ErrorNotice
        error={remove.error}
        retry={() => {
          remove.reset()
          refresh()
        }}
      />
    </div>
  )
}

function SchemaFields({ schema, prefix = '' }: { schema: Schema; prefix?: string }) {
  return (
    <ul className="config-schema">
      {Object.entries(schema.properties ?? {}).map(([name, field]) => {
        const key = prefix + name
        const details = typeof field === 'object' ? field : undefined
        const items = typeof details?.items === 'object' ? details.items : undefined
        return (
          <li key={name}>
            <code>{key}</code>
            {schema.required?.includes(name) && <small>Обязательное</small>}
            {details?.title && <p>{details.title}</p>}
            <p className="secondary">{schemaHint(field)}</p>
            {items && <p className="secondary">Элементы: {schemaHint(items)}</p>}
            {details && Object.hasOwn(details, 'default') && (
              <p>
                По умолчанию <code>{JSON.stringify(details.default)}</code>
              </p>
            )}
            {details?.description && <p className="secondary">{details.description}</p>}
            {details?.properties && <SchemaFields schema={details} prefix={key + '.'} />}
            {items?.properties && <SchemaFields schema={items} prefix={key + '[].'} />}
          </li>
        )
      })}
    </ul>
  )
}

function ConfigEditor({
  detail,
  path,
  reload,
}: {
  detail: Detail
  path: string
  reload: () => void
}) {
  const navigate = useNavigate()
  const [text, setText] = useState(() =>
    JSON.stringify(
      detail.published?.values ??
        withDefaults(isObject(detail.schema.default) ? detail.schema.default : {}, detail.schema),
      null,
      2,
    ),
  )
  const [errors, setErrors] = useState<string[]>([])
  const [preview, setPreview] = useState<Values>()
  const command = useCommand()
  const expectedRevision = detail.published?.revision ?? 0
  const conflict = isRevisionError(command.error)
  const unchanged = expectedRevision > 0 && jsonEqual(preview, detail.published?.values)

  function prepare(mode: 'preview' | 'format' | 'defaults') {
    setPreview(undefined)
    setErrors([])
    const parsed = readConfig(text)
    if (!parsed.values) {
      setErrors([parsed.error ?? 'Введите JSON-объект.'])
      return
    }
    const values =
      mode === 'format'
        ? parsed.values
        : (withDefaults(parsed.values, detail.schema, mode === 'preview') as Values)
    if (mode !== 'preview' || !jsonEqual(parsed.values, values))
      setText(JSON.stringify(values, null, 2))
    if (mode === 'preview') {
      const issues = validateConfig(values, detail.schema)
      setErrors(issues)
      if (!issues.length) {
        command.reset()
        setPreview(values)
      }
    }
  }

  return (
    <form
      className="section-columns config-editor"
      onSubmit={(event: FormEvent) => {
        event.preventDefault()
        if (!command.busy && !conflict) prepare('preview')
      }}
    >
      <div>
        <Panel title="JSON">
          <div className="form">
            <JsonEditor
              className="config-json-input"
              aria-label="Конфигурация JSON"
              aria-invalid={errors.length > 0}
              aria-describedby={errors.length ? 'config-json-errors' : undefined}
              value={text}
              disabled={command.busy}
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              onChange={(event) => {
                setText(event.target.value)
                setPreview(undefined)
                setErrors([])
              }}
            />
            {errors.length > 0 && (
              <ul id="config-json-errors" role="alert" className="config-json-errors text-red">
                {errors.slice(0, 10).map((error, index) => (
                  <li key={index}>{error}</li>
                ))}
                {errors.length > 10 && <li>Других ошибок: {errors.length - 10}</li>}
              </ul>
            )}
            {conflict && (
              <div className="row-actions">
                <span className="text-red" role="alert">
                  Ревизия конфигурации изменилась.
                </span>
                <ControlButton type="button" className="btn" onClick={reload}>
                  Загрузить текущую ревизию
                </ControlButton>
              </div>
            )}
            <div className="row-actions">
              <Submit busy={command.busy} disabled={conflict}>
                Предпросмотр
              </Submit>
              <ControlButton
                type="button"
                className="btn"
                disabled={command.busy}
                onClick={() => prepare('format')}
              >
                Форматировать
              </ControlButton>
              <ControlButton
                type="button"
                className="btn"
                disabled={command.busy}
                onClick={() => prepare('defaults')}
              >
                Заполнить по умолчанию
              </ControlButton>
              <ButtonLink className="btn" to={path}>
                Отмена
              </ButtonLink>
            </div>
          </div>
        </Panel>
        {preview && (
          <Panel title="JSON к публикации">
            <JsonCode className="config-values" value={preview} />
            <div className="config-publish">
              {command.error && !conflict && (
                <p className="text-red" role="alert">
                  {command.error.message}
                </p>
              )}
              {unchanged ? (
                <p className="secondary">Изменений нет.</p>
              ) : (
                <ControlButton
                  type="button"
                  className="btn primary"
                  disabled={command.busy || conflict}
                  onClick={async () => {
                    if (
                      await command.run(path + '/revisions', {
                        method: 'POST',
                        body: { values: preview, expectedRevision },
                      })
                    )
                      navigate(path)
                  }}
                >
                  Опубликовать
                </ControlButton>
              )}
            </div>
          </Panel>
        )}
      </div>
      <Panel title="Подсказки по схеме">
        <KV label="Текущая ревизия">{expectedRevision ? `v${expectedRevision}` : 'Ещё нет'}</KV>
        <SchemaFields schema={detail.schema} />
      </Panel>
    </form>
  )
}

function ConfigHistory({
  detail,
  path,
  canPublish,
  reload,
}: {
  detail: Detail
  path: string
  canPublish: boolean
  reload: () => void
}) {
  const history = useResource<Revision[]>(path + '/revisions')
  const rollback = useCommand()
  const [revisionNumber, setRevisionNumber] = useState<number | null>(null)
  const selectedRevision = history.data?.find((row) => row.revision === revisionNumber)
  return (
    <Panel>
      <ErrorNotice error={history.error} retry={history.reload} />
      <ErrorNotice
        error={rollback.error}
        widget={false}
        retry={() => {
          rollback.reset()
          reload()
          void history.reload()
        }}
      />
      {history.loading && !history.data && <Busy />}
      {history.data && (
        <Table
          heads={['Ревизия', 'Дата', 'Изменил', 'Значения', '']}
          rows={(history.data ?? []).map((row) => [
            <span>
              v{row.revision}
              {row.revision === detail.published?.revision && (
                <small className="secondary">Текущая</small>
              )}
              {row.restoredFrom && <small className="secondary">Из v{row.restoredFrom}</small>}
            </span>,
            date(row.createdAt),
            <UserReference id={row.createdBy} />,
            <ControlButton
              type="button"
              className="btn"
              aria-label={'Посмотреть v' + row.revision}
              onClick={() => setRevisionNumber(row.revision)}
            >
              Посмотреть
            </ControlButton>,
            canPublish && row.revision !== detail.published?.revision && (
              <ControlButton
                type="button"
                className="btn"
                disabled={rollback.busy}
                onClick={async () => {
                  if (await confirmAction(`Восстановить значения из ревизии ${row.revision}?`)) {
                    void rollback.run(path + '/rollback', {
                      method: 'POST',
                      body: {
                        revision: row.revision,
                        expectedRevision: detail.published?.revision ?? 0,
                      },
                    })
                  }
                }}
              >
                Восстановить
              </ControlButton>
            ),
          ])}
        />
      )}
      {selectedRevision && !history.error && (
        <EditorDialog
          title={'Конфигурация · v' + selectedRevision.revision}
          close={() => setRevisionNumber(null)}
        >
          <JsonCode className="config-values" value={selectedRevision.values} />
        </EditorDialog>
      )}
    </Panel>
  )
}

export function ConfigPage() {
  const { id = '', view } = useParams()
  const navigate = useNavigate()
  const session = useUnit($session)
  const permitted = allows(session, 'config.read')
  const path = configUrl(id)
  const resource = useResource<Detail>(permitted ? path : null)
  const summaries = useResource<Summary[]>(permitted ? '/configurations' : null)
  const summary = summaries.data?.find(
    (item) => item.id === id && allows(session, 'config.read', [item.projectId]),
  )
  const detail =
    resource.data && allows(session, 'config.read', [resource.data.projectId])
      ? resource.data
      : undefined
  const canPublish = !!detail && allows(session, 'config.publish', [detail.projectId])
  const title = summary?.serviceName ?? 'Конфигурация'
  return (
    <>
      <PageBreadcrumb
        items={[
          { label: 'Конфигурации', to: '/configurations' },
          { label: title, to: path },
          ...(view
            ? [
                {
                  label: view === 'history' ? 'История ревизий' : 'Редактирование',
                  to: path + '/' + view,
                },
              ]
            : []),
        ]}
      />
      <Heading
        title={view === 'history' ? 'История ревизий' : view === 'edit' ? 'Редактирование' : title}
        subtitle={
          summary && !view ? summary.applicationName + ' · ' + summary.environmentName : undefined
        }
        actions={
          !view && (
            <div className="row-actions">
              {canPublish && (
                <ButtonLink iconOnly className="btn primary" to={path + '/edit'}>
                  <Pencil />
                  Редактировать
                </ButtonLink>
              )}
              {!resource.error &&
                detail?.status === 'unused' &&
                detail.canDelete &&
                allows(session, 'config.schema.manage', [detail.projectId]) && (
                  <DeleteConfig
                    key={detail.id}
                    name={title}
                    path={path}
                    revision={detail.published?.revision ?? 0}
                    refresh={resource.reload}
                    onDeleted={() => navigate('/configurations', { replace: true })}
                  />
                )}
            </div>
          )
        }
      />
      {!permitted && (
        <Panel>
          <Empty>У вас нет доступа к конфигурациям.</Empty>
        </Panel>
      )}
      <ErrorNotice error={resource.error} retry={resource.reload} />
      {!detail && resource.loading && <Busy />}
      {permitted &&
        detail &&
        allows(session, 'config.read', [detail.projectId]) &&
        (view === 'history' ? (
          <ConfigHistory
            key={detail.id}
            detail={detail}
            path={path}
            canPublish={canPublish}
            reload={resource.reload}
          />
        ) : view === 'edit' ? (
          canPublish ? (
            <ConfigEditor
              key={`${detail.id}:${detail.published?.revision ?? 0}`}
              detail={detail}
              path={path}
              reload={resource.reload}
            />
          ) : (
            <Panel>
              <Empty>Нет права на публикацию конфигурации.</Empty>
            </Panel>
          )
        ) : !view ? (
          <div className="section-columns">
            <Panel title="Опубликованные значения">
              {detail.published ? (
                <JsonCode className="config-values" value={detail.published.values} />
              ) : (
                <Empty>Конфигурация ещё не опубликована.</Empty>
              )}
            </Panel>
            <div>
              <Panel title="Ревизия">
                <KV label="Статус">
                  <ConfigStatus status={detail.status} />
                </KV>
                <KV label="Версия">{detail.published ? `v${detail.published.revision}` : '—'}</KV>
                <KV label="Опубликована">{date(detail.published?.createdAt)}</KV>
                <KV label="Схема">
                  <code title={detail.schemaVersion}>{detail.schemaVersion.slice(0, 12)}</code>
                </KV>
              </Panel>
              <Panel>
                <Link className="config-section-link" to={path + '/history'}>
                  <History size={16} aria-hidden="true" />
                  <strong>История ревизий</strong>
                  <ChevronRight size={14} aria-hidden="true" />
                </Link>
              </Panel>
            </div>
          </div>
        ) : (
          <Panel>
            <Empty>Раздел не найден.</Empty>
          </Panel>
        ))}
    </>
  )
}

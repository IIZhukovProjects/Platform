import { useState, type FormEvent } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { ChevronRight, History, SlidersHorizontal } from 'lucide-react'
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

type Values = Record<string, unknown>
type Schema = {
  type?: string
  title?: string
  description?: string
  default?: unknown
  enum?: unknown[]
  minimum?: number
  maximum?: number
  minLength?: number
  maxLength?: number
  properties?: Record<string, Schema | boolean>
  required?: string[]
  additionalProperties?: boolean | Schema
}
type Summary = {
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
type Detail = {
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
  const all = configs.data ?? []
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
              <input
                type="search"
                aria-label="Поиск конфигураций"
                placeholder="Сервис или приложение"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </Field>
            <Field label="Окружение">
              <select
                aria-label="Окружение"
                value={environment}
                onChange={(event) => setEnvironment(event.target.value)}
              >
                <option value="">Все окружения</option>
                {environments.map((name) => (
                  <option key={name}>{name}</option>
                ))}
              </select>
            </Field>
          </div>
          <ErrorNotice error={configs.error} retry={configs.reload} />
          {!configs.data && configs.loading ? (
            <Busy />
          ) : (
            configs.data &&
            (filtered.length ? (
              <Table
                heads={['Сервис', 'Окружение', 'Ревизия']}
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

function inputValue(value: unknown, field: Schema) {
  if (value === undefined) return ''
  if (field.enum)
    return String(
      field.enum.findIndex((option) => JSON.stringify(option) === JSON.stringify(value)),
    )
  if (['string', 'number', 'integer', 'boolean'].includes(field.type ?? '')) return String(value)
  return JSON.stringify(value, null, 2)
}

function ConfigField({
  name,
  field,
  value,
  set,
  required,
}: {
  name: string
  field: Schema
  value: string
  set: (value: string) => void
  required: boolean
}) {
  return (
    <Field label={(field.title || name) + (required ? ' *' : '')}>
      {field.description && <small className="secondary">{field.description}</small>}
      {field.enum ? (
        <select
          name={name}
          data-field-path={'values.' + name}
          value={value}
          onChange={(e) => set(e.target.value)}
          required={required}
        >
          <option value="">Не задано</option>
          {field.enum.map((option, i) => (
            <option key={i} value={i}>
              {JSON.stringify(option)}
            </option>
          ))}
        </select>
      ) : field.type === 'boolean' ? (
        <select
          name={name}
          data-field-path={'values.' + name}
          value={value}
          onChange={(e) => set(e.target.value)}
          required={required}
        >
          <option value="">Не задано</option>
          <option value="true">Да</option>
          <option value="false">Нет</option>
        </select>
      ) : field.type === 'string' ? (
        <input
          name={name}
          data-field-path={'values.' + name}
          value={value}
          onChange={(e) => set(e.target.value)}
          required={required && (field.minLength ?? 0) > 0}
          minLength={field.minLength}
          maxLength={field.maxLength}
        />
      ) : field.type === 'integer' || field.type === 'number' ? (
        <input
          name={name}
          data-field-path={'values.' + name}
          type="number"
          value={value}
          onChange={(e) => set(e.target.value)}
          required={required}
          min={field.minimum}
          max={field.maximum}
          step={field.type === 'integer' ? 1 : 'any'}
        />
      ) : (
        <textarea
          name={name}
          data-field-path={'values.' + name}
          rows={3}
          placeholder="JSON"
          value={value}
          onChange={(e) => {
            const control = e.currentTarget
            try {
              if (control.value.trim()) {
                const parsed = JSON.parse(control.value)
                if (field.type === 'array' && !Array.isArray(parsed)) throw new Error()
                if (
                  field.type === 'object' &&
                  (!parsed || typeof parsed !== 'object' || Array.isArray(parsed))
                )
                  throw new Error()
              }
              control.setCustomValidity('')
            } catch {
              control.setCustomValidity(
                field.type === 'array'
                  ? 'Введите JSON-массив.'
                  : field.type === 'object'
                    ? 'Введите JSON-объект.'
                    : 'Введите корректный JSON.',
              )
            }
            set(control.value)
          }}
          required={required}
        />
      )}
    </Field>
  )
}

function schemaDefaults(schema: Schema): unknown {
  if (schema.default !== undefined) return schema.default
  if (!schema.properties) return undefined
  return Object.fromEntries(
    Object.entries(schema.properties).flatMap(([name, field]) => {
      const value = typeof field === 'object' ? schemaDefaults(field) : undefined
      return value === undefined ? [] : [[name, value]]
    }),
  )
}

function formFields(
  schema: Schema,
  parent: string[] = [],
): {
  path: string[]
  field: Schema
  required: boolean
}[] {
  return Object.entries(schema.properties ?? {}).flatMap(([name, definition]) => {
    const field = typeof definition === 'object' ? definition : {}
    const path = [...parent, name]
    if (field.type === 'object' && field.additionalProperties === false && field.properties)
      return formFields(field, path)
    return [{ path, field, required: schema.required?.includes(name) ?? false }]
  })
}

function asValues(value: unknown): Values {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Values) : {}
}

function valueAt(values: Values, path: string[]): unknown {
  return path.reduce<unknown>((value, name) => {
    const object = asValues(value)
    return Object.hasOwn(object, name) ? object[name] : undefined
  }, values)
}

function replaceValue(values: Values, [name, ...tail]: string[], value: unknown): Values {
  if (!tail.length && value === undefined)
    return Object.fromEntries(Object.entries(values).filter(([key]) => key !== name))
  return {
    ...values,
    [name]: tail.length ? replaceValue(asValues(valueAt(values, [name])), tail, value) : value,
  }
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
  const fields = formFields(detail.schema)
  const baseline = detail.published?.values ?? asValues(schemaDefaults(detail.schema))
  const [edits, setEdits] = useState<Record<string, string | null>>({})
  const [validationError, setValidationError] = useState<Error>()
  const command = useCommand()
  const expectedRevision = detail.published?.revision ?? 0

  const [preview, setPreview] = useState<Values>()

  function prepare(event: FormEvent) {
    event.preventDefault()
    let values = baseline
    setValidationError(undefined)
    for (const { path, field } of fields) {
      const key = JSON.stringify(path)
      if (!Object.hasOwn(edits, key)) continue
      const value = edits[key]
      if (value === null || (value === '' && (field.enum || field.type !== 'string'))) {
        values = replaceValue(values, path, undefined)
        continue
      }
      try {
        const parsed = field.enum
          ? field.enum[Number(value)]
          : field.type === 'string'
            ? value
            : JSON.parse(value)
        values = replaceValue(values, path, parsed)
      } catch {
        setValidationError(
          new Error(`Поле «${field.title || path.join('.')}» содержит некорректное значение.`),
        )
        return
      }
    }
    setPreview(values)
  }

  const changes = preview
    ? fields.flatMap(({ path }) => {
        const before = JSON.stringify(valueAt(detail.published?.values ?? {}, path))
        const after = JSON.stringify(valueAt(preview, path))
        return before === after
          ? []
          : [[path.join('.'), <code>{before ?? '—'}</code>, <code>{after ?? '—'}</code>]]
      })
    : []
  const conflict = isRevisionError(command.error)
  return (
    <form className="section-columns config-editor" onSubmit={prepare}>
      <Panel title="Параметры">
        <div className="form">
          {fields.map(({ path, field, required }) => {
            const key = JSON.stringify(path)
            const value = Object.hasOwn(edits, key)
              ? (edits[key] ?? '')
              : inputValue(valueAt(baseline, path), field)
            return (
              <div key={key}>
                <ConfigField
                  name={path.join('.')}
                  field={field}
                  value={value}
                  required={required}
                  set={(next) => {
                    setPreview(undefined)
                    setEdits({ ...edits, [key]: next })
                  }}
                />
                {!required && field.type === 'string' && !field.enum && (
                  <button
                    className="btn small"
                    type="button"
                    onClick={() => {
                      setPreview(undefined)
                      setEdits({ ...edits, [key]: null })
                    }}
                  >
                    Снять значение
                  </button>
                )}
              </div>
            )
          })}
          <ErrorNotice error={validationError} />
          <div className="row-actions">
            <Submit busy={command.busy} disabled={conflict}>
              Предпросмотр
            </Submit>
            <Link className="btn" to={path}>
              Отмена
            </Link>
          </div>
        </div>
      </Panel>
      <Panel title="Публикация">
        <KV label="Текущая ревизия">{expectedRevision ? `v${expectedRevision}` : 'Ещё нет'}</KV>
        {preview ? (
          <>
            {changes.length ? (
              <Table heads={['Поле', 'Сейчас', 'После публикации']} rows={changes} />
            ) : (
              <Empty>
                {expectedRevision ? 'Изменений нет.' : 'Будут опубликованы значения по умолчанию.'}
              </Empty>
            )}
            <div className="config-publish">
              <ErrorNotice error={command.error} />
              {command.error && (
                <p className="text-red" role="alert">
                  {command.error.message}
                </p>
              )}
              {conflict ? (
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    command.reset()
                    setPreview(undefined)
                    reload()
                  }}
                >
                  Загрузить текущую ревизию
                </button>
              ) : (
                <button
                  className="btn primary"
                  type="button"
                  disabled={command.busy || (expectedRevision > 0 && changes.length === 0)}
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
                </button>
              )}
            </div>
          </>
        ) : (
          <Empty>Рассчитайте предпросмотр, чтобы сравнить значения.</Empty>
        )}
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
            row.createdBy,
            <details>
              <summary>Посмотреть</summary>
              <pre className="config-values">{JSON.stringify(row.values, null, 2)}</pre>
            </details>,
            canPublish && row.revision !== detail.published?.revision && (
              <button
                type="button"
                className="btn"
                disabled={rollback.busy}
                onClick={() => {
                  if (window.confirm(`Восстановить значения из ревизии ${row.revision}?`)) {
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
              </button>
            ),
          ])}
        />
      )}
    </Panel>
  )
}

export function ConfigPage() {
  const { id = '', view } = useParams()
  const session = useUnit($session)
  const permitted = allows(session, 'config.read')
  const path = configUrl(id)
  const resource = useResource<Detail>(permitted ? path : null)
  const summaries = useResource<Summary[]>(permitted ? '/configurations' : null)
  const summary = summaries.data?.find((item) => item.id === id)
  const detail = resource.data
  const canPublish = !!detail && allows(session, 'config.publish', [detail.projectId])
  const title = summary?.serviceName ?? 'Конфигурация'
  return (
    <>
      <PageBreadcrumb
        items={[
          { label: 'Конфигурации', to: '/configurations' },
          ...(view ? [{ label: title, to: path }] : []),
        ]}
      />
      <Heading
        title={view === 'history' ? 'История ревизий' : view === 'edit' ? 'Редактирование' : title}
        subtitle={
          summary && !view ? summary.applicationName + ' · ' + summary.environmentName : undefined
        }
        actions={
          !view &&
          canPublish && (
            <Link className="btn primary" to={path + '/edit'}>
              Редактировать
            </Link>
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
                <pre className="config-values">
                  {JSON.stringify(detail.published.values, null, 2)}
                </pre>
              ) : (
                <Empty>Конфигурация ещё не опубликована.</Empty>
              )}
            </Panel>
            <div>
              <Panel title="Ревизия">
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

import { useState, type FormEvent } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useUnit } from 'effector-react'
import { $session, allows } from '../../entities/session/model'
import { useResource } from '../../shared/api/model'
import {
  Busy,
  ErrorNotice,
  Field,
  Heading,
  Panel,
  Submit,
  Table,
  date,
  useCommand,
} from '../../shared/ui'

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
  return (
    <>
      <Heading title="Динамические конфигурации" />
      {!permitted ? (
        <Panel>У вас нет доступа к конфигурациям.</Panel>
      ) : (
        <Panel>
          <ErrorNotice error={configs.error} retry={configs.reload} />
          {!configs.data && configs.loading ? (
            <Busy />
          ) : (
            !configs.error && (
              <Table
                heads={['Сервис', 'Приложение', 'Окружение', 'Схема', 'Ревизия']}
                rows={(configs.data ?? []).map((item) => [
                  <Link className="text-link" to={'/configurations/' + encodeURIComponent(item.id)}>
                    {item.serviceName}
                  </Link>,
                  item.applicationName,
                  item.environmentName,
                  <code title={item.schemaVersion}>{item.schemaVersion.slice(0, 12)}</code>,
                  item.revision || 'Не опубликовано',
                ])}
              />
            )
          )}
        </Panel>
      )}
    </>
  )
}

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
  canPublish,
}: {
  detail: Detail
  path: string
  canPublish: boolean
}) {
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

  return (
    <Panel
      title={expectedRevision ? `Опубликована ревизия ${expectedRevision}` : 'Первая публикация'}
    >
      {!canPublish ? (
        <pre>{JSON.stringify(baseline, null, 2)}</pre>
      ) : (
        <form className="form" onSubmit={prepare}>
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
          <ErrorNotice error={validationError ?? command.error} />
          <Submit busy={command.busy}>Предпросмотр</Submit>
          {preview && (
            <div>
              <Table
                heads={['Поле', 'Опубликовано', 'Будет опубликовано']}
                rows={fields.flatMap(({ path }) => {
                  const before = JSON.stringify(valueAt(detail.published?.values ?? {}, path))
                  const after = JSON.stringify(valueAt(preview, path))
                  return before === after ? [] : [[path.join('.'), before ?? '—', after ?? '—']]
                })}
              />
              <button
                className="btn primary"
                type="button"
                disabled={command.busy}
                onClick={() => {
                  void command.run(path + '/revisions', {
                    method: 'POST',
                    body: { values: preview, expectedRevision },
                  })
                }}
              >
                Опубликовать
              </button>
            </div>
          )}
        </form>
      )}
    </Panel>
  )
}

function ConfigHistory({
  detail,
  path,
  canPublish,
}: {
  detail: Detail
  path: string
  canPublish: boolean
}) {
  const history = useResource<Revision[]>(path + '/revisions')
  const rollback = useCommand()
  return (
    <Panel title="История">
      <ErrorNotice error={history.error ?? rollback.error} retry={history.reload} />
      <Table
        heads={['Ревизия', 'Дата', 'Изменил', 'Значения', '']}
        rows={(history.data ?? []).map((row) => [
          row.restoredFrom ? `${row.revision} · откат к ${row.restoredFrom}` : row.revision,
          date(row.createdAt),
          row.createdBy,
          <details>
            <summary>Посмотреть</summary>
            <pre>{JSON.stringify(row.values, null, 2)}</pre>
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
    </Panel>
  )
}

export function ConfigPage() {
  const { id } = useParams()
  const session = useUnit($session)
  const permitted = allows(session, 'config.read')
  const path = '/configurations/' + encodeURIComponent(id ?? '')
  const resource = useResource<Detail>(permitted ? path : null)
  const summaries = useResource<Summary[]>(permitted ? '/configurations' : null)
  const summary = summaries.data?.find((item) => item.id === id)
  const detail = resource.data
  const canPublish = !!detail && allows(session, 'config.publish', [detail.projectId])
  return (
    <>
      <Heading
        title={summary?.serviceName ?? 'Конфигурация'}
        subtitle={
          summary &&
          `${summary.applicationName} · ${summary.environmentName} · схема ${summary.schemaVersion.slice(0, 12)}`
        }
        actions={
          <Link className="btn" to="/configurations">
            Все конфигурации
          </Link>
        }
      />
      {!permitted && <Panel>У вас нет доступа к конфигурациям.</Panel>}
      <ErrorNotice error={resource.error} retry={resource.reload} />
      {!detail && resource.loading && <Busy />}
      {permitted && detail && allows(session, 'config.read', [detail.projectId]) && (
        <>
          <ConfigEditor
            key={`${detail.id}:${detail.published?.revision ?? 0}`}
            detail={detail}
            path={path}
            canPublish={canPublish}
          />
          <ConfigHistory key={detail.id} detail={detail} path={path} canPublish={canPublish} />
        </>
      )}
    </>
  )
}

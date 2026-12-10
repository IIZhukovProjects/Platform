import { confirmAction } from '../../shared/ui/Confirmations'
import { ModalSurface, type ModalHandle } from '../../shared/ui/ModalSurface'
import {
  ButtonLink,
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { ArrowLeft, List, Pencil, Plus, RefreshCw, Table2, Terminal, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { Link, Navigate, useSearchParams } from 'react-router-dom'
import type { DataCluster, DataResource } from '../../entities/data/types'
import { Empty, Field, Panel, Submit, formData } from '../../shared/ui'
import { Grid, JobState, json, render, useJob, type Result } from './BrowserShared'
import { clusterUrl, DataBreadcrumb, resourceUrl } from './Navigation'

type TableName = { schema: string; name: string }
const delimited = (name: string) => '"' + name.replaceAll('"', '""') + '"'
const tableQuery = (table?: TableName) =>
  table
    ? `SELECT * FROM ${delimited(table.schema)}.${delimited(table.name)}\nLIMIT 100;`
    : 'SELECT 1;'

const tableSearch = ({ schema, name }: TableName) =>
  '?' + new URLSearchParams({ schema, table: name })

export function PostgreSQL({
  cluster,
  resource,
  view,
}: {
  cluster: DataCluster
  resource: DataResource
  view?: string
}) {
  const [params] = useSearchParams()
  const schema = params.get('schema')
  const name = params.get('table')
  const table = schema && name ? { schema, name } : undefined
  const root = resourceUrl(cluster.id, resource.id)
  const tableUrl = table && root + '/table' + tableSearch(table)
  const canRead = resource.allowedActions.includes('data.content.read')
  const canQuery = resource.allowedActions.includes('data.sql.read')
  const canExecute = resource.allowedActions.includes('data.sql.write')
  const canSql = canQuery || canExecute
  const sql = view === 'sql'
  const detail = view === 'table'
  const label = table && table.schema + '.' + table.name

  if (!view && !canRead && canSql) return <Navigate to={root + '/sql'} replace />

  return (
    <div className="postgres-page">
      <DataBreadcrumb
        items={[
          { label: 'Данные', to: '/data' },
          { label: cluster.name, to: clusterUrl(cluster.id) },
          { label: resource.name, to: view ? root : undefined },
          ...(sql ? [{ label: 'SQL' }] : detail ? [{ label: label ?? 'Таблица' }] : []),
        ]}
      />
      {sql ? (
        canSql ? (
          <>
            <div className="postgres-titlebar">
              <h1>SQL</h1>
              {canRead && (
                <ButtonLink className="btn" to={tableUrl || root} title={label}>
                  <ArrowLeft size={15} /> {label ? 'К таблице' : 'Таблицы'}
                </ButtonLink>
              )}
            </div>
            <SQLConsole
              key={table && tableSearch(table)}
              resource={resource}
              table={table}
              canQuery={canQuery}
              canExecute={canExecute}
            />
          </>
        ) : (
          <Empty>Нет доступа к SQL в этой базе.</Empty>
        )
      ) : !canRead ? (
        <Empty>Нет доступа к просмотру таблиц.</Empty>
      ) : view && (!detail || !table) ? (
        <Panel>
          <Empty>
            <Link to={root}>Перейти к списку таблиц</Link>
          </Empty>
        </Panel>
      ) : (
        <>
          <div className="postgres-titlebar">
            <h1>{label ?? resource.name}</h1>
            <div className="row-actions">
              {table && (
                <ButtonLink className="btn postgres-mobile-tables" to={root}>
                  <List size={15} /> Таблицы
                </ButtonLink>
              )}
              {canSql && (
                <ButtonLink className="btn" to={root + '/sql' + (table ? tableSearch(table) : '')}>
                  <Terminal size={15} /> SQL
                </ButtonLink>
              )}
            </div>
          </div>
          <div className={table ? 'database-workspace' : undefined}>
            <div className={table ? 'postgres-sidebar' : undefined}>
              <TableList resource={resource} root={root} active={table} />
            </div>
            {table && (
              <TableRows
                key={tableSearch(table)}
                resource={resource}
                table={table}
                canSql={canSql}
              />
            )}
          </div>
        </>
      )}
    </div>
  )
}

function TableList({
  resource,
  root,
  active,
}: {
  resource: DataResource
  root: string
  active?: TableName
}) {
  const schema = useJob(resource, 1000)
  const load = schema.run
  const [filter, setFilter] = useState('')
  useEffect(() => {
    void load('introspections', { tablesOnly: true })
  }, [load])
  const groups = new Map<string, Set<string>>()
  for (const [value, label] of schema.data?.rows ?? []) {
    const namespace = String(value)
    const name = String(label)
    if (!`${namespace}.${name}`.toLocaleLowerCase().includes(filter.trim().toLocaleLowerCase()))
      continue
    if (!groups.has(namespace)) groups.set(namespace, new Set())
    groups.get(namespace)?.add(name)
  }
  return (
    <Panel
      title="Таблицы"
      className="postgres-catalog"
      action={
        <ControlButton
          type="button"
          className="btn postgres-icon-button"
          aria-label="Обновить список таблиц"
          title="Обновить список таблиц"
          disabled={schema.busy}
          onClick={() => void load('introspections', { tablesOnly: true })}
        >
          <RefreshCw size={15} />
        </ControlButton>
      }
    >
      <div className="postgres-search">
        <ControlInput
          type="search"
          aria-label="Поиск по таблицам"
          placeholder="Поиск по таблицам"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
        />
      </div>
      <JobState job={schema} />
      {schema.data && !groups.size && (
        <Empty>{filter ? 'Таблицы не найдены' : 'Нет доступных таблиц'}</Empty>
      )}
      {groups.size > 0 && (
        <div className="postgres-table-list" aria-label="Таблицы PostgreSQL">
          {Array.from(groups, ([namespace, names]) => (
            <div className="postgres-schema" key={namespace}>
              <h3>{namespace}</h3>
              <ul>
                {Array.from(names, (name) => (
                  <li key={name}>
                    <Link
                      to={root + '/table' + tableSearch({ schema: namespace, name })}
                      aria-current={
                        active?.schema === namespace && active.name === name ? 'page' : undefined
                      }
                    >
                      <Table2 size={15} aria-hidden="true" /> <span>{name}</span>
                    </Link>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
      {schema.data?.truncated && (
        <p className="postgres-list-note">Показаны первые 1 000 таблиц.</p>
      )}
    </Panel>
  )
}

function TableRows({
  resource,
  table,
  canSql,
}: {
  resource: DataResource
  table: TableName
  canSql: boolean
}) {
  const rows = useJob(resource)
  const mutate = useJob(resource)
  const resetMutation = mutate.reset
  const load = rows.run
  const [record, setRecord] = useState<{ values: unknown[]; index: number } | 'new'>()
  const [editing, setEditing] = useState(false)
  const [cursors, setCursors] = useState<NonNullable<Result['nextKey']>[]>([])
  const { schema: schemaName, name: tableName } = table
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const displayed = rows.busy ? undefined : rows.data
  const dialog = useRef<ModalHandle>(null)
  const limit = 100
  useEffect(() => {
    void load('rows', { schema: schemaName, table: tableName, limit })
  }, [load, schemaName, tableName])
  useEffect(() => {
    if (record && dialog.current && !dialog.current.open) dialog.current.showModal()
  }, [record])
  const openPage = (page: typeof cursors) => {
    setCursors(page)
    void load('rows', {
      schema: schemaName,
      table: tableName,
      limit,
      after: page.at(-1) ?? null,
    })
  }
  const refresh = mutate.status === 'succeeded' && !mutate.busy
  useEffect(() => {
    if (!refresh) return
    dialog.current?.close()
    resetMutation()
    void load('rows', {
      schema: schemaName,
      table: tableName,
      limit,
      after: cursors.at(-1) ?? null,
    })
  }, [refresh, load, schemaName, tableName, cursors, resetMutation])
  const isNew = record === 'new'
  const values = record && record !== 'new' ? record.values : undefined
  const canEditRecord = canWrite && (isNew || Boolean(displayed?.editable && values))
  const hasPages = cursors.length > 0 || Boolean(displayed?.nextKey)
  return (
    <div className="postgres-result">
      <Panel
        title="Строки"
        className="postgres-rows"
        action={
          <div className="row-actions">
            {canWrite && (
              <ControlButton
                type="button"
                className="btn"
                onClick={() => {
                  setEditing(true)
                  setRecord('new')
                }}
                iconOnly
              >
                <Plus size={15} /> Добавить строку
              </ControlButton>
            )}
            <ControlButton
              className="btn postgres-icon-button"
              type="button"
              aria-label="Обновить строки"
              title="Обновить строки"
              disabled={rows.busy}
              onClick={() => openPage(cursors)}
            >
              <RefreshCw size={15} />
            </ControlButton>
          </div>
        }
      >
        <JobState job={rows} />
        {displayed && (
          <Grid
            data={displayed}
            compact
            onRowClick={(values, index) => {
              setEditing(false)
              setRecord({ values, index })
            }}
          />
        )}
        {displayed && (
          <div className="postgres-row-footer">
            <span>Строк на странице: {displayed.rows.length}</span>
            {hasPages && (
              <div className="row-actions">
                <ControlButton
                  type="button"
                  className="btn"
                  disabled={!cursors.length}
                  onClick={() => openPage(cursors.slice(0, -1))}
                >
                  Назад
                </ControlButton>
                <ControlButton
                  type="button"
                  className="btn"
                  disabled={!displayed.nextKey}
                  onClick={() => {
                    if (displayed.nextKey) openPage([...cursors, displayed.nextKey])
                  }}
                >
                  Далее
                </ControlButton>
              </div>
            )}
          </div>
        )}
        {displayed?.truncated && !displayed.nextKey && (
          <p className="postgres-list-note">
            Показана часть строк.
            {canSql && ' Для другой выборки используйте SQL.'}
          </p>
        )}
      </Panel>
      {record && (
        <ModalSurface
          className="postgres-record"
          ref={dialog}
          aria-labelledby="postgres-record-title"
          onCancel={(event) => {
            if (mutate.busy) event.preventDefault()
          }}
          onClose={() => {
            setRecord(undefined)
            resetMutation()
          }}
        >
          <div className="postgres-record-tools">
            {canEditRecord && !isNew && !editing && (
              <ControlButton iconOnly className="btn" onClick={() => setEditing(true)}>
                <Pencil />
                Изменить строку
              </ControlButton>
            )}
            <ControlButton
              iconOnly
              className="btn"
              disabled={mutate.busy}
              onClick={() => dialog.current?.close()}
            >
              <X />
              Закрыть запись
            </ControlButton>
          </div>
          <span id="postgres-record-title" className="sr-only">
            {isNew ? 'Новая строка' : 'Запись ' + (record.index + 1)}
          </span>
          <form
            className="form postgres-record-form"
            onSubmit={(event) => {
              event.preventDefault()
              const form = event.currentTarget
              const meta =
                values && displayed
                  ? Object.fromEntries(displayed.columns.map(({ name }, i) => [name, values[i]]))
                  : {}
              const key =
                values && displayed
                  ? Object.fromEntries(displayed.primaryKey.map((name) => [name, meta[name]]))
                  : undefined
              let changes: Record<string, unknown> = {}
              if (isNew) {
                const parsed = json(
                  form.elements.namedItem('values') as HTMLTextAreaElement,
                  'object',
                )
                if (parsed === undefined) return
                changes = parsed
              } else if (values && displayed) {
                for (const [index, column] of displayed.columns.entries()) {
                  const input = form.elements.namedItem('column-' + index) as HTMLInputElement
                  const raw = input.value
                  try {
                    const value = typeof values[index] === 'string' ? raw : JSON.parse(raw)
                    if (JSON.stringify(value) !== JSON.stringify(values[index]))
                      changes[column.name] = value
                  } catch {
                    input.setCustomValidity('Введите значение в формате JSON для этого типа.')
                    input.reportValidity()
                    return
                  }
                }
              }
              if (!isNew && !Object.keys(changes).length) {
                setEditing(false)
                return
              }
              void mutate.run('row-mutations', {
                schema: schemaName,
                table: tableName,
                changes: [
                  { operation: isNew ? 'insert' : 'update', values: changes, key, expected: meta },
                ],
              })
            }}
          >
            {isNew ? (
              <Field label="Значения (JSON)">
                <ControlTextarea name="values" defaultValue="{}" />
              </Field>
            ) : (
              <dl className="postgres-record-fields">
                {displayed?.columns.map(({ name }, index) => (
                  <div key={name}>
                    <dt>{name}</dt>
                    <dd>
                      {editing ? (
                        <ControlTextarea
                          name={'column-' + index}
                          defaultValue={
                            typeof values?.[index] === 'string'
                              ? String(values[index])
                              : JSON.stringify(values?.[index] ?? null, null, 2)
                          }
                          rows={
                            typeof values?.[index] === 'object' && values?.[index] !== null ? 4 : 1
                          }
                          disabled={mutate.busy}
                          onInput={(event) => event.currentTarget.setCustomValidity('')}
                        />
                      ) : (
                        <pre>
                          {values?.[index] == null
                            ? 'NULL'
                            : typeof values[index] === 'object'
                              ? JSON.stringify(values[index], null, 2)
                              : render(values[index])}
                        </pre>
                      )}
                    </dd>
                  </div>
                ))}
              </dl>
            )}
            {(editing || isNew) && (
              <div className="row-actions">
                {!isNew && canDelete && (
                  <ControlButton
                    type="button"
                    className="btn danger"
                    disabled={mutate.busy}
                    onClick={async () => {
                      if (
                        !values ||
                        !displayed ||
                        !(await confirmAction('Удалить выбранную строку?'))
                      )
                        return
                      const meta = Object.fromEntries(
                        displayed.columns.map(({ name }, i) => [name, values[i]]),
                      )
                      void mutate.run('row-mutations', {
                        schema: schemaName,
                        table: tableName,
                        changes: [
                          {
                            operation: 'delete',
                            values: {},
                            key: Object.fromEntries(
                              displayed.primaryKey.map((name) => [name, meta[name]]),
                            ),
                            expected: meta,
                          },
                        ],
                      })
                    }}
                  >
                    Удалить
                  </ControlButton>
                )}
                {!isNew && (
                  <ControlButton
                    type="button"
                    className="btn"
                    disabled={mutate.busy}
                    onClick={() => setEditing(false)}
                  >
                    Отмена
                  </ControlButton>
                )}
                <Submit busy={mutate.busy}>Сохранить</Submit>
              </div>
            )}
            <JobState job={mutate} />
          </form>
        </ModalSurface>
      )}
    </div>
  )
}

function SQLConsole({
  resource,
  table,
  canQuery,
  canExecute,
}: {
  resource: DataResource
  table?: TableName
  canQuery: boolean
  canExecute: boolean
}) {
  const sql = useJob(resource)
  const [query, setQuery] = useState(() => tableQuery(table))
  return (
    <Panel
      title="Редактор запроса"
      className="postgres-sql"
      action={
        table && (
          <ControlButton className="btn" type="button" onClick={() => setQuery(tableQuery(table))}>
            SELECT из выбранной таблицы
          </ControlButton>
        )
      }
    >
      <form
        className="form"
        onSubmit={async (event) => {
          const form = event.currentTarget
          const data = formData(event)
          const params = json(form.elements.namedItem('parameters') as HTMLTextAreaElement, 'array')
          if (params === undefined) return
          const write = canExecute && (!canQuery || data.mode === 'write')
          if (write && !(await confirmAction('Разрешить SQL-запросу изменить данные?'))) return
          void sql.run('queries', { sql: query, params, limit: Number(data.limit), write })
        }}
      >
        <Field label="Запрос" hint="Ctrl / ⌘ + Enter для выполнения">
          <ControlTextarea
            name="query"
            className="sql-editor"
            value={query}
            required
            maxLength={65536}
            spellCheck={false}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !sql.busy) {
                event.preventDefault()
                event.currentTarget.form?.requestSubmit()
              }
            }}
          />
        </Field>
        {canQuery && canExecute && (
          <Field label="Режим">
            <ControlSelect name="mode">
              <option value="read">Чтение</option>
              <option value="write">Изменение данных</option>
            </ControlSelect>
          </Field>
        )}
        <details className="sql-options">
          <summary>Параметры запроса</summary>
          <Field label="Параметры (JSON)">
            <ControlTextarea
              name="parameters"
              defaultValue="[]"
              onInput={(event) => event.currentTarget.setCustomValidity('')}
            />
          </Field>
          <Field label="Предел строк">
            <ControlInput
              name="limit"
              type="number"
              min={1}
              max={1000}
              required
              defaultValue={200}
            />
          </Field>
        </details>
        <Submit busy={sql.busy}>Выполнить</Submit>
        <JobState job={sql} />
      </form>
      {sql.data && <Grid data={sql.data} />}
      {sql.data?.truncated && <p className="padded secondary">Достигнут предел результата.</p>}
      {sql.data?.nextOffset != null && (
        <div className="padded">
          <ControlButton
            type="button"
            className="btn"
            onClick={() => sql.setOffset(sql.data!.nextOffset!)}
          >
            Следующая страница
          </ControlButton>
        </div>
      )}
    </Panel>
  )
}

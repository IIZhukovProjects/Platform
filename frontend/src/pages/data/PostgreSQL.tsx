import { JsonCode, JsonEditor } from '../../shared/ui/JsonCode'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ModalSurface, type ModalHandle } from '../../shared/ui/ModalSurface'
import { LoadMore } from '../../shared/ui/LoadMore'
import { isPageAccessError, usePaginationSession } from '../../shared/api/useCursorPages'
import { ButtonLink, ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import {
  ArrowLeft,
  Eye,
  List,
  Pencil,
  Plus,
  RefreshCw,
  Table2,
  Terminal,
  Trash2,
  X,
} from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, Navigate, useSearchParams } from 'react-router-dom'
import type { DataCluster, DataResource } from '../../entities/data/types'
import { Busy, Empty, ErrorNotice, Field, Panel, Submit, formData } from '../../shared/ui'
import { Grid, JobState, json, pending, render, useJob, type Result } from './BrowserShared'
import { clusterUrl, DataBreadcrumb, resourceUrl } from './Navigation'
import { PostgresSqlEditor } from './PostgresSqlEditor'
import type { SqlCompletionTable } from './postgres-completion'
import { usePostgresRows } from './usePostgresRows'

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
  const session = usePaginationSession()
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
            {table && session && (
              <TableRows
                key={JSON.stringify([tableSearch(table), resource.revision, session])}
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

type RowSnapshot = Pick<Result, 'columns' | 'primaryKey' | 'editable'> & {
  values: unknown[]
  index: number
}

function TableRowsPanel({
  resource,
  table,
  canSql,
  restart,
  denyAccess,
  addRow,
  openRow,
}: {
  resource: DataResource
  table: TableName
  canSql: boolean
  restart: () => void
  denyAccess: () => void
  addRow?: () => void
  openRow: (record: RowSnapshot) => void
}) {
  const rows = usePostgresRows({
    resource,
    schema: table.schema,
    table: table.name,
    restart,
    denyAccess,
  })
  const data = rows.data
  const showRow = (values: unknown[], index: number) => {
    if (!data) return
    openRow({
      values,
      index,
      columns: data.columns,
      primaryKey: data.primaryKey,
      editable: data.editable,
    })
  }
  return (
    <Panel
      title="Строки"
      className="postgres-rows"
      action={
        <div className="row-actions">
          {addRow && !isPageAccessError(rows.error) && (
            <ControlButton type="button" className="btn" onClick={addRow} iconOnly>
              <Plus size={15} /> Добавить строку
            </ControlButton>
          )}
          <ControlButton
            className="btn postgres-icon-button"
            type="button"
            aria-label="Обновить строки"
            title="Обновить строки"
            onClick={restart}
          >
            <RefreshCw size={15} />
          </ControlButton>
        </div>
      }
    >
      <ErrorNotice error={rows.error} retry={rows.retry} stale={!!data} />
      {rows.loading && !data && <Busy />}
      {data && (
        <>
          <Grid
            data={data}
            compact
            onRowClick={showRow}
            action={(values, index) => (
              <ControlButton
                type="button"
                className="btn postgres-icon-button"
                iconOnly
                aria-label={'Открыть строку ' + (index + 1)}
                onClick={() => showRow(values, index)}
              >
                <Eye size={15} />
              </ControlButton>
            )}
            footer={
              rows.hasMore && (
                <LoadMore
                  load={rows.error ? rows.retry : rows.loadMore}
                  busy={rows.loading}
                  automatic={!rows.error}
                />
              )
            }
          />
          <div className="postgres-row-footer">
            <span>Загружено строк: {data.rows.length}</span>
          </div>
          {data.truncated && !rows.hasMore && (
            <p className="postgres-list-note">
              {data.paginationReason === 'no_primary_key'
                ? 'Дальнейшая загрузка недоступна для таблицы без первичного ключа.'
                : 'Показана часть строк.'}
              {canSql && ' Для другой выборки используйте SQL.'}
            </p>
          )}
        </>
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
  const mutate = useJob(resource, undefined, { pauseOnAccessError: true })
  const resetMutation = mutate.reset
  const [record, setRecord] = useState<RowSnapshot | 'new'>()
  const [editing, setEditing] = useState(false)
  const [generation, setGeneration] = useState(0)
  const [mutationLocked, setMutationLocked] = useState(false)
  const mutationInFlight = useRef(false)
  const invalidatedMutation = useRef(false)
  const { schema: schemaName, name: tableName } = table
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const dialog = useRef<ModalHandle>(null)
  const restart = useCallback(() => {
    setGeneration((current) => current + 1)
  }, [])
  const denyAccess = useCallback(() => {
    setRecord(undefined)
  }, [])
  useEffect(() => {
    if (record && dialog.current && !dialog.current.open) dialog.current.showModal()
  }, [record])
  useEffect(() => {
    if (isPageAccessError(mutate.error) && !invalidatedMutation.current) {
      invalidatedMutation.current = true
      denyAccess()
      restart()
    }
  }, [denyAccess, mutate.error, restart])
  const settled =
    !mutate.busy && ((!mutate.id && !!mutate.error) || (!!mutate.status && !pending(mutate.status)))
  useEffect(() => {
    if (!settled) return
    mutationInFlight.current = false
    setMutationLocked(false)
  }, [settled])
  const refresh = mutate.status === 'succeeded' && !mutate.busy && !isPageAccessError(mutate.error)
  useEffect(() => {
    if (!refresh) return
    dialog.current?.close()
    resetMutation()
    restart()
  }, [refresh, restart, resetMutation])
  const isNew = record === 'new'
  const snapshot = record && record !== 'new' ? record : undefined
  const values = snapshot?.values
  const mutationBusy = mutate.busy || mutationLocked
  const identified = Boolean(
    snapshot?.primaryKey.length &&
    snapshot.primaryKey.every((key) => {
      const index = snapshot.columns.findIndex((column) => column.name === key)
      const value = snapshot.values[index]
      return (
        index >= 0 &&
        value != null &&
        !(typeof value === 'number' && Number.isInteger(value) && !Number.isSafeInteger(value))
      )
    }),
  )
  const canEditRecord =
    canWrite && (isNew || Boolean(snapshot?.editable && identified && (editing || !mutationBusy)))
  const readOnlyReason = !canWrite
    ? resource.writeConnectionId
      ? 'Нет доступа на изменение данных в этой базе.'
      : 'В этой базе не настроено подключение для записи.'
    : !snapshot?.editable || !snapshot.primaryKey.length
      ? 'Редактирование и удаление доступны для таблиц с первичным ключом.'
      : !identified
        ? 'Не удалось точно определить ключ этой строки.'
        : undefined
  const removeRow = async () => {
    if (
      !canDelete ||
      !canEditRecord ||
      !values ||
      !snapshot ||
      mutationBusy ||
      !(await confirmAction('Удалить выбранную строку?'))
    )
      return
    const meta = Object.fromEntries(snapshot.columns.map(({ name }, i) => [name, values[i]]))
    changeRows([
      {
        operation: 'delete',
        values: {},
        key: Object.fromEntries(snapshot.primaryKey.map((name) => [name, meta[name]])),
        expected: meta,
      },
    ])
  }
  const changeRows = (changes: unknown[]) => {
    if (!canEditRecord || !dialog.current?.open || mutationInFlight.current) return
    mutationInFlight.current = true
    invalidatedMutation.current = false
    setMutationLocked(true)
    void mutate.run('row-mutations', { schema: schemaName, table: tableName, changes })
  }
  return (
    <div className="postgres-result">
      {!record && <JobState job={mutate} />}
      <TableRowsPanel
        key={generation}
        resource={resource}
        table={table}
        canSql={canSql}
        restart={restart}
        denyAccess={denyAccess}
        addRow={
          canWrite && !mutationBusy
            ? () => {
                setEditing(true)
                setRecord('new')
              }
            : undefined
        }
        openRow={(row) => {
          setEditing(false)
          setRecord(row)
        }}
      />
      {record && (
        <ModalSurface
          className="postgres-record"
          ref={dialog}
          aria-labelledby="postgres-record-title"
          onClose={() => {
            setRecord(undefined)
            if (!mutationInFlight.current) resetMutation()
          }}
        >
          <div className="postgres-record-tools">
            {canEditRecord && !isNew && !editing && (
              <ControlButton iconOnly className="btn" onClick={() => setEditing(true)}>
                <Pencil />
                Изменить строку
              </ControlButton>
            )}
            {!isNew && canDelete && canEditRecord && (
              <ControlButton
                type="button"
                iconOnly
                className="btn danger"
                disabled={mutationBusy}
                onClick={() => void removeRow()}
              >
                <Trash2 size={16} /> Удалить
              </ControlButton>
            )}
            <ControlButton iconOnly className="btn" onClick={() => dialog.current?.close()}>
              <X />
              Закрыть запись
            </ControlButton>
          </div>
          <span id="postgres-record-title" className="sr-only">
            {isNew ? 'Новая строка' : 'Запись ' + (record.index + 1)}
          </span>
          {!isNew && readOnlyReason && (
            <p className="postgres-record-readonly" role="note">
              {readOnlyReason}
            </p>
          )}
          <form
            className="form postgres-record-form"
            onSubmit={(event) => {
              event.preventDefault()
              if (!canEditRecord || mutationInFlight.current) return
              const form = event.currentTarget
              const meta =
                values && snapshot
                  ? Object.fromEntries(snapshot.columns.map(({ name }, i) => [name, values[i]]))
                  : {}
              const key =
                values && snapshot
                  ? Object.fromEntries(snapshot.primaryKey.map((name) => [name, meta[name]]))
                  : undefined
              let changes: Record<string, unknown> = {}
              if (isNew) {
                const parsed = json(
                  form.elements.namedItem('values') as HTMLTextAreaElement,
                  'object',
                )
                if (parsed === undefined) return
                changes = parsed
              } else if (values && snapshot) {
                for (const [index, column] of snapshot.columns.entries()) {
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
              changeRows([
                { operation: isNew ? 'insert' : 'update', values: changes, key, expected: meta },
              ])
            }}
          >
            {isNew ? (
              <Field label="Значения (JSON)">
                <JsonEditor name="values" defaultValue="{}" />
              </Field>
            ) : (
              <dl className="postgres-record-fields">
                {snapshot?.columns.map(({ name }, index) => (
                  <div key={name}>
                    <dt>{name}</dt>
                    <dd>
                      {editing ? (
                        <JsonEditor
                          aria-label={name}
                          name={'column-' + index}
                          defaultValue={
                            typeof values?.[index] === 'string'
                              ? String(values[index])
                              : JSON.stringify(values?.[index] ?? null, null, 2)
                          }
                          rows={
                            typeof values?.[index] === 'object' && values?.[index] !== null ? 4 : 1
                          }
                          disabled={mutationBusy}
                          onInput={(event) => event.currentTarget.setCustomValidity('')}
                        />
                      ) : values?.[index] !== null && typeof values?.[index] === 'object' ? (
                        <JsonCode className="" value={values[index]} />
                      ) : (
                        <pre>{values?.[index] == null ? 'NULL' : render(values[index])}</pre>
                      )}
                    </dd>
                  </div>
                ))}
              </dl>
            )}
            {(editing || isNew) && (
              <div className="row-actions">
                {!isNew && (
                  <ControlButton
                    type="button"
                    className="btn"
                    disabled={mutationBusy}
                    onClick={() => setEditing(false)}
                  >
                    Отмена
                  </ControlButton>
                )}
                <Submit busy={mutationBusy} disabled={mutationBusy}>
                  Сохранить
                </Submit>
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
  const names = useJob(resource, 1000, { pauseOnAccessError: true })
  const metadata = useJob(resource, 1000, { pauseOnAccessError: true })
  const loadNames = names.run,
    loadMetadata = metadata.run
  const canIntrospect = resource.allowedActions.includes('data.content.read')
  const refreshSchema = useCallback(() => {
    if (!canIntrospect) return
    void loadNames('introspections', { tablesOnly: true })
    void loadMetadata('introspections', { tablesOnly: false })
  }, [canIntrospect, loadNames, loadMetadata])
  useEffect(refreshSchema, [refreshSchema])
  const tables = useMemo(() => {
    const result = new Map<string, SqlCompletionTable>()
    const add = (schema: string, name: string) => {
      const key = schema + '\0' + name
      if (!result.has(key)) result.set(key, { schema, name, columns: [] })
      return result.get(key)!
    }
    for (const [schema, name] of names.data?.rows ?? [])
      if (typeof schema === 'string' && typeof name === 'string') add(schema, name)
    for (const [schema, name, column] of metadata.data?.rows ?? []) {
      if (typeof schema !== 'string' || typeof name !== 'string' || typeof column !== 'string')
        continue
      const item = add(schema, name)
      if (!item.columns!.includes(column)) item.columns!.push(column)
    }
    if (table) add(table.schema, table.name)
    return [...result.values()]
  }, [names.data, metadata.data, table?.schema, table?.name])
  const columns = tables.find(
    (item) => item.schema === table?.schema && item.name === table?.name,
  )?.columns
  const [query, setQuery] = useState(() => tableQuery(table))
  const columnWidths = sql.data?.columns.map(({ name, typeOid }) =>
    typeOid === 2950 || /(?:^id$|_id$|uuid$)/i.test(name) || name.endsWith('Id') ? 336 : 176,
  )
  return (
    <Panel
      title="Редактор запроса"
      className="postgres-sql"
      action={
        <div className="row-actions">
          {table && (
            <ControlButton
              className="btn"
              type="button"
              onClick={() => setQuery(tableQuery(table))}
            >
              SELECT из выбранной таблицы
            </ControlButton>
          )}
          {canIntrospect && (
            <ControlButton
              className="btn"
              iconOnly
              type="button"
              aria-label="Обновить подсказки схемы"
              disabled={names.busy || metadata.busy}
              onClick={refreshSchema}
            >
              <RefreshCw size={15} />
            </ControlButton>
          )}
        </div>
      }
    >
      <form
        className="form"
        onSubmit={async (event) => {
          const data = formData(event)
          if (sql.busy) return
          const write = canExecute && (!canQuery || data.mode === 'write')
          if (write && !(await confirmAction('Разрешить SQL-запросу изменить данные?'))) return
          void sql.run('queries', { sql: query, write })
        }}
      >
        <Field label="Запрос" hint="Ctrl / ⌘ + Enter — выполнить · Ctrl + Space — подсказки">
          <PostgresSqlEditor
            value={query}
            onChange={setQuery}
            busy={sql.busy}
            tables={tables}
            columns={columns?.length ? columns : sql.data?.columns.map(({ name }) => name)}
          />
        </Field>
        {(names.error || metadata.error) && (
          <p className="secondary" role="note">
            Не удалось загрузить часть подсказок схемы.{' '}
            <ControlButton type="button" onClick={refreshSchema}>
              Повторить
            </ControlButton>
          </p>
        )}
        {metadata.data?.truncated && (
          <p className="secondary" role="note">
            Подсказки колонок доступны для первых 1 000 полей схемы.
          </p>
        )}
        {canQuery && canExecute && (
          <Field label="Режим">
            <ControlSelect name="mode">
              <option value="read">Чтение</option>
              <option value="write">Изменение данных</option>
            </ControlSelect>
          </Field>
        )}
        <Submit busy={sql.busy} disabled={sql.busy}>
          Выполнить
        </Submit>
        <JobState job={sql} />
      </form>
      {sql.data && (
        <div
          className="postgres-sql-result"
          role="region"
          aria-label="Результат запроса"
          tabIndex={sql.data.rows.length ? 0 : undefined}
        >
          <Grid data={sql.data} columnWidths={columnWidths} />
        </div>
      )}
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

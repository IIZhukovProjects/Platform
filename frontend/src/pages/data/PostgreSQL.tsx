import { useEffect, useState } from 'react'
import type { DataResource } from '../../entities/data/types'
import { Empty, Field, JsonView, Panel, Submit, formData } from '../../shared/ui'
import { Grid, JobState, json, useJob, type Result } from './BrowserShared'

type TableName = { schema: string; name: string }
const delimited = (name: string) => '"' + name.replaceAll('"', '""') + '"'
const tableQuery = (table?: TableName) =>
  table
    ? `SELECT * FROM ${delimited(table.schema)}.${delimited(table.name)}\nLIMIT 100;`
    : 'SELECT 1;'

export function PostgreSQL({ resource }: { resource: DataResource }) {
  const schema = useJob(resource, 1000)
  const loadSchema = schema.run
  const [table, setTable] = useState<TableName>()
  const [filter, setFilter] = useState('')
  const [tab, setTab] = useState<'rows' | 'sql'>('rows')
  const canRead = resource.allowedActions.includes('data.content.read')
  const canQuery = resource.allowedActions.includes('data.sql.read')
  const canExecute = resource.allowedActions.includes('data.sql.write')
  const showSql = !canRead || tab === 'sql'
  useEffect(() => {
    if (canRead) void loadSchema('introspections', { tablesOnly: true })
  }, [canRead, loadSchema])
  const tables = new Map<string, TableName>()
  for (const [name, label] of schema.data?.rows ?? []) {
    const entry = { schema: String(name), name: String(label) }
    tables.set(JSON.stringify(entry), entry)
  }
  const visible = Array.from(tables.entries()).filter(([, entry]) =>
    `${entry.schema}.${entry.name}`.toLocaleLowerCase().includes(filter.toLocaleLowerCase()),
  )
  return (
    <div className={canRead ? 'database-workspace' : undefined}>
      {canRead && (
        <Panel
          title="Таблицы"
          action={
            <button
              type="button"
              className="btn"
              disabled={schema.busy}
              onClick={() => void loadSchema('introspections', { tablesOnly: true })}
            >
              Обновить
            </button>
          }
        >
          <div className="database-table-picker padded">
            <input
              aria-label="Фильтр таблиц"
              placeholder="Поиск по таблицам"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            />
            <JobState job={schema} />
            {schema.data && !visible.length && (
              <Empty>{filter ? 'Таблицы не найдены' : 'Нет доступных таблиц'}</Empty>
            )}
            {visible.length > 0 && (
              <ul className="database-table-list" aria-label="Таблицы PostgreSQL">
                {visible.map(([id, entry]) => (
                  <li key={id}>
                    <button
                      type="button"
                      aria-pressed={table?.schema === entry.schema && table?.name === entry.name}
                      onClick={() => {
                        setTable(entry)
                        setTab('rows')
                      }}
                    >
                      <span>{entry.name}</span>
                      <small>{entry.schema}</small>
                    </button>
                  </li>
                ))}
              </ul>
            )}
            {schema.data?.truncated && <small>Показаны первые 1 000 таблиц.</small>}
          </div>
        </Panel>
      )}
      <div className="database-result">
        {canRead && (canQuery || canExecute) && (
          <div className="tabs" role="group" aria-label="Режим просмотра PostgreSQL">
            <button
              type="button"
              aria-pressed={!showSql}
              className={'tab' + (showSql ? '' : ' active')}
              onClick={() => setTab('rows')}
            >
              Строки таблицы
            </button>
            <button
              type="button"
              aria-pressed={showSql}
              className={'tab' + (showSql ? ' active' : '')}
              onClick={() => setTab('sql')}
            >
              SQL
            </button>
          </div>
        )}
        <div hidden={showSql}>
          {table ? (
            <TableRows key={JSON.stringify(table)} resource={resource} table={table} />
          ) : (
            <Panel>
              <Empty>Выберите таблицу для просмотра строк.</Empty>
            </Panel>
          )}
        </div>
        {(canQuery || canExecute) && (
          <div hidden={!showSql}>
            <SQLConsole
              resource={resource}
              table={table}
              canQuery={canQuery}
              canExecute={canExecute}
            />
          </div>
        )}
      </div>
    </div>
  )
}

function TableRows({ resource, table }: { resource: DataResource; table: TableName }) {
  const rows = useJob(resource)
  const mutate = useJob(resource)
  const resetMutation = mutate.reset
  const load = rows.run
  const [selected, setSelected] = useState<unknown[]>()
  const [cursors, setCursors] = useState<NonNullable<Result['nextKey']>[]>([])
  const { schema: schemaName, name: tableName } = table
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const displayed = rows.busy ? undefined : rows.data
  const limit = 100
  useEffect(() => {
    void load('rows', { schema: schemaName, table: tableName, limit })
  }, [load, schemaName, tableName])
  const openPage = (page: typeof cursors) => {
    setSelected(undefined)
    setCursors(page)
    void load('rows', { schema: schemaName, table: tableName, limit, after: page.at(-1) ?? null })
  }
  const refresh = mutate.status === 'succeeded' && !mutate.busy
  useEffect(() => {
    if (!refresh) return
    resetMutation()
    void load('rows', {
      schema: schemaName,
      table: tableName,
      limit,
      after: cursors.at(-1) ?? null,
    })
  }, [refresh, load, schemaName, tableName, cursors, resetMutation])
  return (
    <Panel
      title={schemaName + '.' + tableName}
      action={
        <button
          className="btn"
          type="button"
          disabled={rows.busy}
          onClick={() => openPage(cursors)}
        >
          Обновить строки
        </button>
      }
    >
      <div className="padded">
        <JobState job={rows} />
      </div>
      {displayed && (
        <Grid
          data={displayed}
          action={
            canWrite && displayed.editable
              ? (row) => (
                  <button type="button" className="btn" onClick={() => setSelected(row)}>
                    Изменить
                  </button>
                )
              : undefined
          }
        />
      )}
      {displayed && (cursors.length > 0 || displayed.nextKey || displayed.truncated) && (
        <div className="padded row-actions">
          {cursors.length > 0 && (
            <button type="button" className="btn" onClick={() => openPage(cursors.slice(0, -1))}>
              Назад
            </button>
          )}
          {displayed.nextKey ? (
            <button
              type="button"
              className="btn"
              onClick={() => openPage([...cursors, displayed.nextKey!])}
            >
              Далее
            </button>
          ) : (
            displayed.truncated && (
              <small>Показана часть строк. Для другой выборки используйте SQL.</small>
            )
          )}
        </div>
      )}
      {canWrite && (
        <form
          key={JSON.stringify(selected)}
          className="form"
          onSubmit={async (event) => {
            const form = event.currentTarget
            const data = formData(event)
            const meta =
              displayed && selected
                ? Object.fromEntries(displayed.columns.map(({ name }, i) => [name, selected[i]]))
                : {}
            const key =
              displayed && selected
                ? Object.fromEntries(displayed.primaryKey.map((name) => [name, meta[name]]))
                : undefined
            const operation = data.operation
            if (operation === 'delete' && !window.confirm('Удалить выбранную строку?')) return
            const values =
              operation === 'delete'
                ? {}
                : json(form.elements.namedItem('values') as HTMLTextAreaElement, 'object')
            if (values === undefined) return
            if (
              await mutate.run('row-mutations', {
                schema: schemaName,
                table: tableName,
                changes: [{ operation, values, key, expected: selected ? meta : {} }],
              })
            )
              setSelected(undefined)
          }}
        >
          {selected && displayed && (
            <JsonView
              value={Object.fromEntries(
                displayed!.columns.map(({ name }, i) => [name, selected[i]]),
              )}
            />
          )}
          <Field label="Действие">
            <select name="operation" defaultValue={selected ? 'update' : 'insert'}>
              {selected ? (
                <>
                  <option value="update">Изменить строку</option>
                  {canDelete && <option value="delete">Удалить строку</option>}
                </>
              ) : (
                <option value="insert">Добавить строку</option>
              )}
            </select>
          </Field>
          <Field label="Значения (JSON)" hint="Укажите только изменяемые столбцы.">
            <textarea
              name="values"
              defaultValue="{}"
              onInput={(event) => event.currentTarget.setCustomValidity('')}
            />
          </Field>
          <Submit busy={mutate.busy}>Применить к таблице</Submit>
          <JobState job={mutate} />
        </form>
      )}
    </Panel>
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
      title="SQL"
      action={
        table && (
          <button className="btn" type="button" onClick={() => setQuery(tableQuery(table))}>
            SELECT из выбранной таблицы
          </button>
        )
      }
    >
      <form
        className="form"
        onSubmit={(event) => {
          const form = event.currentTarget
          const data = formData(event)
          const params = json(form.elements.namedItem('parameters') as HTMLTextAreaElement, 'array')
          if (params === undefined) return
          const write = canExecute && (!canQuery || data.mode === 'write')
          if (write && !window.confirm('Разрешить SQL-запросу изменить данные?')) return
          void sql.run('queries', { sql: query, params, limit: Number(data.limit), write })
        }}
      >
        <Field label="Запрос" hint="Ctrl / ⌘ + Enter для выполнения">
          <textarea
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
            <select name="mode">
              <option value="read">Чтение</option>
              <option value="write">Изменение данных</option>
            </select>
          </Field>
        )}
        <details className="sql-options">
          <summary>Параметры запроса</summary>
          <Field label="Параметры (JSON)">
            <textarea
              name="parameters"
              defaultValue="[]"
              onInput={(event) => event.currentTarget.setCustomValidity('')}
            />
          </Field>
          <Field label="Предел строк">
            <input name="limit" type="number" min={1} max={1000} required defaultValue={200} />
          </Field>
        </details>
        <Submit busy={sql.busy}>Выполнить</Submit>
        <JobState job={sql} />
      </form>
      {sql.data && <Grid data={sql.data} />}
      {sql.data?.truncated && <p className="padded secondary">Достигнут предел результата.</p>}
      {sql.data?.nextOffset != null && (
        <div className="padded">
          <button
            type="button"
            className="btn"
            onClick={() => sql.setOffset(sql.data!.nextOffset!)}
          >
            Следующая страница
          </button>
        </div>
      )}
    </Panel>
  )
}

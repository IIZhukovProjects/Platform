import { useEffect, useState, type ReactNode } from 'react'
import { dataPath, type DataResource } from '../../entities/data/types'
import { request } from '../../shared/api/client'
import { discardResponse, useResource } from '../../shared/api/model'
import {
  Busy,
  Empty,
  ErrorNotice,
  Field,
  JsonView,
  Panel,
  Status,
  Submit,
  Table,
  formData,
  useCommand,
} from '../../shared/ui'

type Result = {
  columns: { name: string }[]
  rows: unknown[][]
  cursor: string | null
  nextKey: Record<string, unknown> | null
  nextOffset: number | null
  primaryKey: string[]
  editable: boolean
  truncated: boolean
  key: string | null
  type: string | null
  value: unknown
  token: string | null
  ttlMs: number | null
  etag: string | null
  contentBase64: string | null
  contentType: string | null
  affectedRows: number | null
}
type Job = { id: string; status: string; error: string | null; resultAvailable: boolean }
const jobRoot = '/data-access-jobs/'
const pending = (status?: string) =>
  !status || ['queued', 'running', 'cancel-requested'].includes(status)
const render = (value: unknown) =>
  typeof value === 'string' ? value : (JSON.stringify(value) ?? '—')

function useJob(resource: DataResource) {
  const command = useCommand()
  const [offset, setOffset] = useState(0)
  const id = (command.result as Job | undefined)?.id
  const path = id ? jobRoot + encodeURIComponent(id) : null
  const [finished, setFinished] = useState<string>()
  const state = useResource<Job>(path, id && id !== finished ? 1200 : 0)
  useEffect(() => {
    if (id && id === state.data?.id && !pending(state.data.status)) setFinished(id)
  }, [id, state.data?.id, state.data?.status])
  const running = Boolean(id) && pending(state.data?.status)
  const resultPath =
    path && state.data?.status === 'succeeded' && state.data.resultAvailable
      ? path + '/result?limit=200&offset=' + offset
      : null
  const result = useResource<Result>(resultPath)
  useEffect(
    () => () => {
      if (resultPath) discardResponse(resultPath)
    },
    [resultPath],
  )
  return {
    reset: command.reset,
    data: result.data,
    status: state.data?.status,
    error: command.error ?? state.error ?? result.error ?? state.data?.error,
    busy: command.busy || running || result.loading,
    setOffset,
    async run(action: string, body: unknown = {}) {
      setOffset(0)
      return command.run(
        dataPath('data-resources', resource.id) + '/' + action,
        { method: 'POST', body },
        true,
      )
    },
  }
}
type BrowserJob = ReturnType<typeof useJob>

function JobState({ job }: { job: BrowserJob }) {
  return (
    <>
      <ErrorNotice error={typeof job.error === 'string' ? new Error(job.error) : job.error} />
      {job.busy && <Busy />}
      {job.status && !job.busy && <Status value={job.status} />}
    </>
  )
}

function Grid({ data, action }: { data: Result; action?: (row: unknown[]) => ReactNode }) {
  if (!data.columns.length)
    return (
      <Empty>
        {data.affectedRows == null ? 'Нет строк' : 'Изменено строк: ' + data.affectedRows}
      </Empty>
    )
  return (
    <Table
      heads={[...data.columns.map(({ name }) => name), ...(action ? ['Действие'] : [])]}
      rows={data.rows.map((row) => [...row.map(render), ...(action ? [action(row)] : [])])}
    />
  )
}

function json(input: HTMLTextAreaElement, shape: 'object' | 'array' | 'value') {
  try {
    const value = JSON.parse(input.value)
    const valid =
      shape === 'value' ||
      (shape === 'array'
        ? Array.isArray(value)
        : value && typeof value === 'object' && !Array.isArray(value))
    if (!valid) throw new Error()
    input.setCustomValidity('')
    return value
  } catch {
    input.setCustomValidity(
      shape === 'object'
        ? 'Введите JSON-объект.'
        : shape === 'array'
          ? 'Введите JSON-массив.'
          : 'Введите корректный JSON.',
    )
    input.reportValidity()
  }
}

function PostgreSQL({ resource }: { resource: DataResource }) {
  const schema = useJob(resource),
    rows = useJob(resource),
    sql = useJob(resource),
    mutate = useJob(resource)
  const [table, setTable] = useState(''),
    [selected, setSelected] = useState<unknown[]>()
  const [schemaName, tableName] = table ? (JSON.parse(table) as [string, string]) : ['', '']
  const tables = [
    ...new Set(schema.data?.rows.map(([s, t]) => JSON.stringify([String(s), String(t)]))),
  ]
  const canRead = resource.allowedActions.includes('data.content.read')
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const canQuery = resource.allowedActions.includes('data.sql.read')
  const canExecute = resource.allowedActions.includes('data.sql.write')
  const displayed = rows.busy ? undefined : rows.data
  const loadRows = (after?: Result['nextKey']) =>
    rows.run('rows', { schema: schemaName, table: tableName, limit: 100, after })
  return (
    <>
      {canRead && (
        <Panel title="Таблицы">
          <div className="form">
            <button
              className="btn"
              disabled={schema.busy}
              onClick={() => void schema.run('introspections')}
            >
              Загрузить список таблиц
            </button>
            <JobState job={schema} />
            {tables.length > 0 && (
              <Field label="Таблица">
                <select
                  value={table}
                  onChange={(event) => {
                    setTable(event.target.value)
                    setSelected(undefined)
                    rows.reset()
                  }}
                >
                  <option value="">Выберите таблицу</option>
                  {tables.map((item) => (
                    <option key={item} value={item}>
                      {JSON.parse(item).join('.')}
                    </option>
                  ))}
                </select>
              </Field>
            )}
            {table && (
              <button className="btn" disabled={rows.busy} onClick={() => void loadRows()}>
                Показать строки
              </button>
            )}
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
          {displayed?.nextKey && (
            <div className="padded">
              <button
                type="button"
                className="btn"
                disabled={rows.busy}
                onClick={() => {
                  setSelected(undefined)
                  void loadRows(displayed.nextKey)
                }}
              >
                Следующая страница
              </button>
            </div>
          )}
          {canWrite && table && (
            <form
              key={table + JSON.stringify(selected)}
              className="form"
              onSubmit={async (event) => {
                const form = event.currentTarget
                const data = formData(event)
                const meta =
                  displayed && selected
                    ? Object.fromEntries(
                        displayed.columns.map(({ name }, i) => [name, selected[i]]),
                      )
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
                    changes: [{ operation, values, key, expected: selected ? meta : undefined }],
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
      )}
      {(canQuery || canExecute) && (
        <Panel title="SQL">
          <form
            className="form"
            onSubmit={(event) => {
              const form = event.currentTarget
              const data = formData(event)
              const params = json(
                form.elements.namedItem('parameters') as HTMLTextAreaElement,
                'array',
              )
              if (params === undefined) return
              if (
                data.mode === 'write' &&
                !window.confirm('Разрешить SQL-запросу изменить данные?')
              )
                return
              void sql.run('queries', {
                sql: data.query,
                params,
                limit: Number(data.limit),
                write: data.mode === 'write',
              })
            }}
          >
            <Field label="Запрос">
              <textarea name="query" required maxLength={65536} spellCheck={false} />
            </Field>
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
            <Field label="Режим">
              <select name="mode">
                {canQuery && <option value="read">Чтение</option>}
                {canExecute && <option value="write">Изменение данных</option>}
              </select>
            </Field>
            <Submit busy={sql.busy}>Выполнить SQL</Submit>
            <JobState job={sql} />
          </form>
          {sql.data && <Grid data={sql.data} />}
          {sql.data?.nextOffset != null && (
            <div className="padded">
              <button
                className="btn"
                type="button"
                onClick={() => sql.setOffset(sql.data!.nextOffset!)}
              >
                Следующая страница
              </button>
            </div>
          )}
        </Panel>
      )}
    </>
  )
}

function S3({ resource }: { resource: DataResource }) {
  const list = useJob(resource),
    preview = useJob(resource),
    write = useJob(resource)
  const [prefix, setPrefix] = useState(''),
    [selected, setSelected] = useState<{ key: string; etag?: string }>()
  const [downloadError, setDownloadError] = useState<unknown>()
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const readList = (prefix: string, cursor?: string | null) =>
    list.run('objects/list', { prefix, cursor, limit: 100 })
  async function download(key: string) {
    setDownloadError(undefined)
    try {
      const job = await request<Job>(
        dataPath('data-resources', resource.id) + '/objects/transfers',
        {
          method: 'POST',
          body: { key, method: 'download' },
          idempotencyKey: crypto.randomUUID(),
        },
      )
      let state = job
      const path = jobRoot + encodeURIComponent(job.id)
      for (let i = 0; pending(state.status) && i < 40; i++) {
        await new Promise((resolve) => setTimeout(resolve, 1000))
        state = await request<Job>(path)
      }
      if (state.status !== 'succeeded') throw new Error(state.error || 'Скачивание не готово.')
      window.location.assign('/api/v1' + path + '/download')
    } catch (error) {
      setDownloadError(error)
    }
  }
  return (
    <Panel title="Объекты S3">
      <form
        className="form"
        onSubmit={(event) => {
          event.preventDefault()
          void readList(prefix)
        }}
      >
        <Field label="Префикс">
          <input
            value={prefix}
            maxLength={1024}
            onChange={(event) => setPrefix(event.target.value)}
          />
        </Field>
        <Submit busy={list.busy}>Найти объекты</Submit>
        <JobState job={list} />
      </form>
      {list.data && (
        <Grid
          data={list.data}
          action={([key, , etag, , kind]) => (
            <button
              className="btn"
              type="button"
              onClick={() => {
                if (kind === 'prefix') {
                  setPrefix(String(key))
                  void readList(String(key))
                  return
                }
                setSelected({ key: String(key), etag: etag ? String(etag) : undefined })
                void preview.run('objects/preview', { key, limitBytes: 65536 })
              }}
            >
              {kind === 'prefix' ? 'Открыть' : 'Предпросмотр'}
            </button>
          )}
        />
      )}
      {list.data?.cursor && (
        <div className="padded">
          <button
            className="btn"
            type="button"
            disabled={list.busy}
            onClick={() => void readList(prefix, list.data?.cursor)}
          >
            Следующая страница
          </button>
        </div>
      )}
      {selected && (
        <div className="form">
          <JobState job={preview} />
          {preview.data?.key === selected.key && (
            <>
              <strong>{selected.key}</strong>
              {preview.data.contentBase64 &&
                /^(text\/|application\/(json|xml))/.test(preview.data.contentType ?? '') && (
                  <pre className="log">
                    {new TextDecoder().decode(
                      Uint8Array.from(atob(preview.data.contentBase64), (char) =>
                        char.charCodeAt(0),
                      ),
                    )}
                  </pre>
                )}
              {preview.data.contentBase64 &&
                /^image\/(png|jpeg|gif|webp|avif)$/.test(preview.data.contentType ?? '') &&
                !preview.data.truncated && (
                  <img
                    style={{ maxWidth: '100%' }}
                    alt={selected.key}
                    src={`data:${preview.data.contentType};base64,${preview.data.contentBase64}`}
                  />
                )}
              {preview.data.truncated && <small>Предпросмотр ограничен 64 КиБ.</small>}
              <button className="btn" type="button" onClick={() => void download(selected.key)}>
                Скачать
              </button>
              <ErrorNotice error={downloadError} />
              {canDelete && (preview.data.etag || selected.etag) && (
                <button
                  className="btn danger"
                  type="button"
                  disabled={write.busy}
                  onClick={() => {
                    if (window.confirm('Удалить объект «' + selected.key + '»?'))
                      void write.run('objects/mutations', {
                        operation: 'delete',
                        key: selected.key,
                        expectedETag: preview.data?.etag || selected.etag,
                      })
                  }}
                >
                  Удалить объект
                </button>
              )}
            </>
          )}
        </div>
      )}
      {canWrite && (
        <form
          className="form"
          key={selected?.key}
          onSubmit={async (event) => {
            const form = event.currentTarget
            const data = new FormData(form)
            event.preventDefault()
            const file = data.get('file')
            if (!(file instanceof File) || file.size > 1048576) {
              const control = form.elements.namedItem('file') as HTMLInputElement
              control.setCustomValidity('Выберите файл до 1 МиБ.')
              control.reportValidity()
              return
            }
            const key = String(data.get('key'))
            const expectedETag = selected?.key === key ? selected.etag : undefined
            if (
              !expectedETag &&
              !window.confirm('Записать объект по этому ключу? Существующий объект будет заменён.')
            )
              return
            const bytes = new Uint8Array(await file.arrayBuffer())
            const contentBase64 = btoa(
              Array.from(bytes, (byte) => String.fromCharCode(byte)).join(''),
            )
            await write.run('objects/mutations', {
              operation: 'put',
              key,
              contentBase64,
              contentType: file.type || 'application/octet-stream',
              expectedETag,
              force: !expectedETag,
            })
          }}
        >
          <Field label="Ключ объекта">
            <input name="key" required maxLength={1024} defaultValue={selected?.key} />
          </Field>
          <Field label="Файл до 1 МиБ">
            <input
              name="file"
              type="file"
              required
              onInput={(event) => event.currentTarget.setCustomValidity('')}
            />
          </Field>
          <Submit busy={write.busy}>Загрузить</Submit>
        </form>
      )}
      <JobState job={write} />
    </Panel>
  )
}

function KVBrowser({ resource }: { resource: DataResource }) {
  const scan = useJob(resource),
    read = useJob(resource),
    write = useJob(resource)
  const [pattern, setPattern] = useState('*'),
    [selected, setSelected] = useState<string>()
  const data = read.data?.key === selected ? read.data : undefined
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const scanKeys = (cursor = 0) => scan.run('keys/scan', { cursor, pattern, limit: 100 })
  const kind = data?.type
  const current =
    kind === 'hash' || kind === 'zset'
      ? Array.isArray(data?.value)
        ? Object.fromEntries(data.value)
        : {}
      : (data?.value ?? '')
  return (
    <Panel title="Ключи KV">
      <form
        className="form"
        onSubmit={(event) => {
          event.preventDefault()
          void scanKeys()
        }}
      >
        <Field label="Шаблон ключа">
          <input
            value={pattern}
            maxLength={128}
            onChange={(event) => setPattern(event.target.value)}
          />
        </Field>
        <Submit busy={scan.busy}>Найти ключи</Submit>
        <JobState job={scan} />
      </form>
      {scan.data && (
        <Grid
          data={scan.data}
          action={([key]) =>
            typeof key === 'string' && (
              <button
                className="btn"
                type="button"
                onClick={() => {
                  setSelected(key)
                  void read.run('keys/read', { key, limit: 1000 })
                }}
              >
                Открыть
              </button>
            )
          }
        />
      )}
      {scan.data?.cursor && scan.data.cursor !== '0' && (
        <div className="padded">
          <button
            type="button"
            className="btn"
            onClick={() => void scanKeys(Number(scan.data!.cursor))}
          >
            Следующая страница
          </button>
        </div>
      )}
      <JobState job={read} />
      {data && (
        <div className="padded">
          <strong>
            {data.key} · {data.type}
          </strong>
          {data.ttlMs != null && <p>TTL: {data.ttlMs < 0 ? '—' : data.ttlMs + ' мс'}</p>}
          <JsonView value={data.value} />
        </div>
      )}
      {canWrite && (!selected || data?.editable) && (
        <form
          className="form"
          key={selected + ':' + data?.token}
          onSubmit={async (event) => {
            const form = event.currentTarget
            const fields = formData(event)
            const value = json(form.elements.namedItem('value') as HTMLTextAreaElement, 'value')
            if (value === undefined) return
            await write.run('keys/mutations', {
              operation: 'replace',
              key: fields.key,
              type: fields.type,
              value,
              expectedToken: data?.token,
              ttlSeconds: fields.ttl ? Number(fields.ttl) : null,
              keepTTL: !fields.ttl,
            })
          }}
        >
          <Field label="Ключ">
            <input
              name="key"
              required
              maxLength={1024}
              defaultValue={selected}
              readOnly={Boolean(selected)}
            />
          </Field>
          <Field label="Тип">
            <select name="type" defaultValue={kind && kind !== 'none' ? kind : 'string'}>
              {['string', 'hash', 'list', 'set', 'zset'].map((type) => (
                <option key={type}>{type}</option>
              ))}
            </select>
          </Field>
          <Field label="Значение (JSON)">
            <textarea
              name="value"
              required
              defaultValue={JSON.stringify(current, null, 2)}
              onInput={(event) => event.currentTarget.setCustomValidity('')}
            />
          </Field>
          <Field label="TTL, секунд" hint="Пустое поле сохраняет текущий TTL.">
            <input name="ttl" type="number" min={0} max={315360000} />
          </Field>
          <div className="row-actions">
            <Submit busy={write.busy}>{selected ? 'Обновить ключ' : 'Добавить ключ'}</Submit>
            {selected && (
              <button type="button" className="btn" onClick={() => setSelected(undefined)}>
                Новый ключ
              </button>
            )}
            {canDelete && data?.token && (
              <button
                type="button"
                className="btn danger"
                disabled={write.busy}
                onClick={() => {
                  if (window.confirm('Удалить ключ «' + data.key + '»?'))
                    void write.run('keys/mutations', {
                      operation: 'delete',
                      key: data.key,
                      expectedToken: data.token,
                    })
                }}
              >
                Удалить ключ
              </button>
            )}
          </div>
          <JobState job={write} />
        </form>
      )}
    </Panel>
  )
}

export function DataBrowser({
  resource,
  onClose,
}: {
  resource: DataResource
  onClose: () => void
}) {
  return (
    <>
      <Panel
        title={resource.name}
        action={
          <button type="button" className="btn" onClick={onClose}>
            Закрыть
          </button>
        }
      >
        {null}
      </Panel>
      {resource.kind === 'postgresql-database' ? (
        <PostgreSQL resource={resource} />
      ) : resource.kind === 's3-bucket' ? (
        <S3 resource={resource} />
      ) : (
        <KVBrowser resource={resource} />
      )}
    </>
  )
}

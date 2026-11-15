import { useEffect, useState } from 'react'
import { ChevronRight, File, Folder } from 'lucide-react'
import { dataPath, type DataResource } from '../../entities/data/types'
import { request } from '../../shared/api/client'
import { Empty, ErrorNotice, Field, Panel, Submit, Table, bytes, date } from '../../shared/ui'
import { JobState, jobRoot, pending, useJob, type Job } from './BrowserShared'

export function ObjectBrowser({ resource }: { resource: DataResource }) {
  const list = useJob(resource),
    preview = useJob(resource),
    write = useJob(resource)
  const [prefix, setPrefix] = useState(''),
    [selected, setSelected] = useState<{ key: string; etag?: string }>()
  const [downloadError, setDownloadError] = useState<unknown>()
  const [cursors, setCursors] = useState<string[]>([])
  const load = list.run
  const resetPreview = preview.reset
  const resetWrite = write.reset
  useEffect(() => {
    void load('objects/list', { prefix: '', limit: 100 })
  }, [load])
  const refresh = write.status === 'succeeded' && !write.busy
  useEffect(() => {
    if (!refresh) return
    setSelected(undefined)
    setCursors([])
    resetPreview()
    resetWrite()
    void load('objects/list', { prefix, limit: 100 })
  }, [refresh, load, prefix, resetPreview, resetWrite])
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const open = (nextPrefix: string, page: string[] = []) => {
    setSelected(undefined)
    setDownloadError(undefined)
    preview.reset()
    setPrefix(nextPrefix)
    setCursors(page)
    void load('objects/list', { prefix: nextPrefix, cursor: page.at(-1) ?? null, limit: 100 })
  }
  const segments = prefix ? prefix.slice(0, -1).split('/') : []
  const entries = [...(list.data?.rows ?? [])].sort(
    ([left, , , , leftKind], [right, , , , rightKind]) =>
      leftKind === rightKind
        ? String(left).localeCompare(String(right))
        : leftKind === 'prefix'
          ? -1
          : 1,
  )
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
    <Panel
      title="Файлы"
      action={
        <button
          type="button"
          className="btn"
          disabled={list.busy}
          onClick={() => open(prefix, cursors)}
        >
          Обновить
        </button>
      }
    >
      <div className="padded">
        <nav aria-label="Путь в бакете" className="object-breadcrumb">
          <button
            type="button"
            className="text-link"
            disabled={list.busy || !prefix}
            aria-current={prefix ? undefined : 'location'}
            onClick={() => open('')}
          >
            {resource.name}
          </button>
          {segments.map((segment, index) => (
            <span key={index}>
              <ChevronRight size={14} aria-hidden="true" />
              <button
                type="button"
                className="text-link"
                disabled={list.busy || index === segments.length - 1}
                aria-current={index === segments.length - 1 ? 'location' : undefined}
                onClick={() => open(segments.slice(0, index + 1).join('/') + '/')}
              >
                {segment || '/'}
              </button>
            </span>
          ))}
        </nav>
        <JobState job={list} />
      </div>
      {!list.busy &&
        list.data &&
        (entries.length ? (
          <Table
            heads={['Имя', 'Размер', 'Изменён']}
            rows={entries.map(([rawKey, size, etag, modified, kind]) => {
              const key = String(rawKey)
              const folder = kind === 'prefix'
              const name = folder ? key.slice(prefix.length, -1) : key.slice(prefix.length)
              return [
                <button
                  type="button"
                  className="text-link object-entry"
                  disabled={preview.busy}
                  onClick={() => {
                    if (folder) {
                      open(key)
                      return
                    }
                    setSelected({ key, etag: etag ? String(etag) : undefined })
                    setDownloadError(undefined)
                    void preview.run('objects/preview', { key, limitBytes: 1048576 })
                  }}
                >
                  {folder ? (
                    <Folder size={17} aria-hidden="true" />
                  ) : (
                    <File size={17} aria-hidden="true" />
                  )}
                  {name || '/'}
                </button>,
                size == null ? '—' : bytes(Number(size)),
                modified ? date(String(modified)) : '—',
              ]
            })}
          />
        ) : (
          <Empty>Папка пуста.</Empty>
        ))}
      {!list.busy && list.data && (cursors.length > 0 || list.data.cursor) && (
        <div className="padded row-actions">
          {cursors.length > 0 && (
            <button
              className="btn"
              type="button"
              onClick={() => open(prefix, cursors.slice(0, -1))}
            >
              Назад
            </button>
          )}
          {list.data.cursor && (
            <button
              className="btn"
              type="button"
              onClick={() => open(prefix, [...cursors, list.data!.cursor!])}
            >
              Далее
            </button>
          )}
        </div>
      )}
      {selected && (
        <div className="form">
          <JobState job={preview} />
          {preview.data?.key === selected.key && (
            <>
              <strong>{selected.key.slice(prefix.length)}</strong>
              <small>
                {preview.data.contentType} · {bytes(preview.data.size)}
              </small>
              {preview.data.contentBase64 != null &&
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
              {preview.data.size === 0 && <small>Пустой файл.</small>}
              {preview.data.truncated && <small>Предпросмотр ограничен 1 МиБ.</small>}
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
          key={selected?.key ?? prefix}
          onSubmit={async (event) => {
            const form = event.currentTarget
            const data = new FormData(form)
            event.preventDefault()
            const file = data.get('file')
            if (!(file instanceof globalThis.File) || file.size > 1048576) {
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
            <input name="key" required maxLength={1024} defaultValue={selected?.key ?? prefix} />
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

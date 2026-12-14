import { JsonCode } from '../../shared/ui/JsonCode'
import { confirmAction } from '../../shared/ui/Confirmations'
import { ModalSurface, type ModalHandle } from '../../shared/ui/ModalSurface'
import { ButtonLink, ControlButton, ControlInput } from '../../shared/ui/controls'
import { useEffect, useRef, useState, type ReactNode } from 'react'
import {
  Download,
  File,
  Folder,
  FileImage,
  FileAudio,
  FileVideo,
  FileText,
  FileArchive,
  RefreshCw,
  Settings2,
  Upload,
  X,
} from 'lucide-react'
import { useUnit } from 'effector-react'
import { Link, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { dataPath, type DataCluster, type DataResource } from '../../entities/data/types'
import { $session } from '../../entities/session/model'
import { request } from '../../shared/api/client'
import { errorText } from '../../shared/api/model'
import {
  Busy,
  Empty,
  ErrorNotice,
  Field,
  Heading,
  Panel,
  Submit,
  Table,
  bytes,
  date,
  useCommand,
} from '../../shared/ui'
import { JobState, jobRoot, pending, useJob, type Job } from './BrowserShared'
import { clusterUrl, DataBreadcrumb, resourceUrl } from './Navigation'

const fileSize = (size: number) =>
  size < 1024
    ? size + ' Б'
    : size < 1048576
      ? new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 }).format(size / 1024) + ' КБ'
      : bytes(size)

function folderUrl(root: string, prefix: string, key?: string) {
  const params = new URLSearchParams()
  if (prefix) params.set('prefix', prefix)
  if (key) params.set('key', key)
  return root + (params.size ? '?' + params : '')
}

export function ObjectBrowser({
  cluster,
  resource,
  view,
  reloadResource,
}: {
  cluster: DataCluster
  resource: DataResource
  view?: string
  reloadResource: () => void
}) {
  const session = useUnit($session)
  const [params] = useSearchParams()
  const root = resourceUrl(cluster.id, resource.id)
  const key = params.get('key') || undefined
  const requestedPrefix = params.get('prefix')
  const prefix =
    requestedPrefix !== null && (!key || key.startsWith(requestedPrefix))
      ? requestedPrefix
      : (key?.slice(0, key.lastIndexOf('/') + 1) ?? '')
  const settings = view === 'settings'
  const canRead = resource.allowedActions.includes('data.content.read')
  const canWrite = canRead && resource.allowedActions.includes('data.content.write')
  const canManage =
    session?.user.platformRole === 'administrator' && Boolean(resource.readConnectionId)
  const paths = prefix ? prefix.replace(/\/$/, '').split('/') : []

  return (
    <div className="s3-page">
      <DataBreadcrumb
        items={[
          { label: 'Данные', to: '/data' },
          { label: cluster.name, to: clusterUrl(cluster.id) },
          { label: resource.name, to: view || prefix ? root : undefined },
          ...(settings
            ? [{ label: 'Настройки' }]
            : paths.map((path, i) => ({
                label: path || '/',
                to:
                  i < paths.length - 1
                    ? folderUrl(root, paths.slice(0, i + 1).join('/') + '/')
                    : undefined,
              }))),
        ]}
      />
      {settings ? (
        <>
          <Heading
            title="Настройки бакета"
            actions={
              <ButtonLink className="btn" to={root}>
                К файлам
              </ButtonLink>
            }
          />
          {canManage ? (
            <BucketSettings resource={resource} reload={reloadResource} />
          ) : (
            <Empty>Нет доступа к настройкам бакета.</Empty>
          )}
        </>
      ) : view ? (
        <Empty>
          <Link to={root}>Перейти к бакету</Link>
        </Empty>
      ) : (
        <BucketFolder
          key={prefix}
          resource={resource}
          root={root}
          prefix={prefix}
          fileKey={key}
          canManage={canManage}
          canRead={canRead}
          canWrite={canWrite}
        />
      )}
    </div>
  )
}

function BucketSettings({ resource, reload }: { resource: DataResource; reload: () => void }) {
  const publish = useCommand()
  return (
    <Panel title="Публичное чтение">
      <div className="form">
        <strong>{resource.publicRead ? 'Открыто для всего бакета' : 'Закрыто'}</strong>
        <p className="form-hint">
          При открытом доступе любой человек, знающий ссылку на объект, может его скачать.
        </p>
        <ErrorNotice error={publish.error} retry={reload} widget={false} />
        <div className="row-actions">
          <ControlButton
            type="button"
            className={resource.publicRead ? 'btn' : 'btn danger'}
            disabled={publish.busy}
            onClick={async () => {
              if (
                !resource.publicRead &&
                !(await confirmAction(
                  'Открыть публичное чтение всех объектов в бакете «' + resource.name + '»?',
                ))
              )
                return
              if (
                await publish.run(dataPath('data-resources', resource.id), {
                  method: 'PATCH',
                  revision: resource.revision,
                  body: { publicRead: !resource.publicRead },
                })
              )
                reload()
            }}
          >
            {resource.publicRead ? 'Закрыть публичное чтение' : 'Открыть публичное чтение'}
          </ControlButton>
        </div>
      </div>
    </Panel>
  )
}

function BucketFolder({
  resource,
  root,
  prefix,
  fileKey,
  canManage,
  canRead,
  canWrite,
}: {
  resource: DataResource
  root: string
  prefix: string
  fileKey?: string
  canManage: boolean
  canRead: boolean
  canWrite: boolean
}) {
  const list = useJob(resource, 100)
  const load = list.run
  const navigate = useNavigate()
  const location = useLocation()
  const [uploading, setUploading] = useState(false)
  const [cursors, setCursors] = useState<string[]>([])
  const folder = folderUrl(root, prefix)
  useEffect(() => {
    if (canRead) void load('objects/list', { prefix, limit: 100 })
  }, [canRead, load, prefix])
  const openPage = (page: string[]) => {
    setCursors(page)
    void load('objects/list', { prefix, cursor: page.at(-1) ?? null, limit: 100 })
  }
  const rows = [...(list.data?.rows ?? [])].sort(([a, , , , aKind], [b, , , , bKind]) =>
    aKind === bKind ? String(a).localeCompare(String(b)) : aKind === 'prefix' ? -1 : 1,
  )
  const closeFile = () => {
    if (location.state?.bucketFolder === folder) navigate(-1)
    else navigate(folder, { replace: true })
  }

  return (
    <>
      <div className="s3-toolbar">
        <div>
          <h1>{prefix ? prefix.replace(/\/$/, '').split('/').at(-1) || '/' : resource.name}</h1>
          {resource.publicRead && <small className="bucket-public">Публичное чтение открыто</small>}
        </div>
        <div className="row-actions">
          {canManage && (
            <ButtonLink iconOnly className="btn" to={root + '/settings'}>
              <Settings2 size={15} aria-hidden="true" /> Настройки
            </ButtonLink>
          )}
          {canWrite && (
            <ControlButton
              type="button"
              className="btn primary desktop-control"
              iconOnly
              onClick={() => setUploading(true)}
            >
              <Upload size={15} aria-hidden="true" /> Загрузить
            </ControlButton>
          )}
        </div>
      </div>
      {canRead ? (
        <Panel
          title="Объекты"
          className="s3-list"
          action={
            <ControlButton
              className="btn postgres-icon-button"
              type="button"
              title="Обновить"
              aria-label="Обновить объекты"
              disabled={list.busy}
              onClick={() => openPage(cursors)}
            >
              <RefreshCw size={15} />
            </ControlButton>
          }
        >
          <JobState job={list} />
          {!list.busy &&
            list.data &&
            (rows.length ? (
              <Table
                heads={['Имя', 'Размер', 'Изменён']}
                rows={rows.map((row) => {
                  const [rawKey, size, , modified, kind] = row
                  const mimeIndex =
                    list.data?.columns.findIndex((column) => column.name === 'contentType') ?? -1
                  const mime = mimeIndex >= 0 ? row[mimeIndex] : ''
                  const key = String(rawKey),
                    directory = kind === 'prefix',
                    name = directory ? key.slice(prefix.length, -1) : key.slice(prefix.length),
                    Icon = directory
                      ? Folder
                      : /image|\.(png|jpe?g|gif|webp|svg|avif)$/i.test(String(mime) + key)
                        ? FileImage
                        : /audio|\.(mp3|wav|ogg|m4a|flac)$/i.test(String(mime) + key)
                          ? FileAudio
                          : /video|\.(mp4|webm|mov)$/i.test(String(mime) + key)
                            ? FileVideo
                            : /zip|gzip|\.(zip|gz|tar|7z)$/i.test(String(mime) + key)
                              ? FileArchive
                              : /text|json|pdf|\.(txt|md|csv|json|pdf)$/i.test(String(mime) + key)
                                ? FileText
                                : File
                  return [
                    <Link
                      className={directory ? 's3-entry s3-folder' : 's3-entry'}
                      to={directory ? folderUrl(root, key) : folderUrl(root, prefix, key)}
                      state={directory ? undefined : { bucketFolder: folder }}
                    >
                      <Icon size={17} aria-hidden="true" />
                      <span>{name || '/'}</span>
                    </Link>,
                    size == null ? '—' : fileSize(Number(size)),
                    <span className="s3-modified">
                      {modified
                        ? date(
                            typeof modified === 'number'
                              ? new Date(modified < 1e12 ? modified * 1000 : modified).toISOString()
                              : String(modified),
                          )
                        : '—'}
                    </span>,
                  ]
                })}
              />
            ) : (
              <Empty>Папка пуста</Empty>
            ))}
          {!list.busy && list.data && (cursors.length > 0 || list.data.cursor) && (
            <div className="postgres-row-footer">
              <span>Страница {cursors.length + 1}</span>
              <div className="row-actions">
                <ControlButton
                  className="btn"
                  type="button"
                  disabled={!cursors.length}
                  onClick={() => openPage(cursors.slice(0, -1))}
                >
                  Назад
                </ControlButton>
                <ControlButton
                  className="btn"
                  type="button"
                  disabled={!list.data.cursor}
                  onClick={() => {
                    if (list.data?.cursor) openPage([...cursors, list.data.cursor])
                  }}
                >
                  Далее
                </ControlButton>
              </div>
            </div>
          )}
        </Panel>
      ) : (
        <Empty>Нет доступа к содержимому бакета.</Empty>
      )}
      {canRead && fileKey && (
        <ObjectDetails
          key={fileKey}
          resource={resource}
          fileKey={fileKey}
          onClose={closeFile}
          canWrite={canWrite}
          onChanged={() => openPage([])}
        />
      )}
      {canWrite && uploading && (
        <UploadObject
          resource={resource}
          prefix={prefix}
          onClose={() => setUploading(false)}
          onSaved={() => openPage([])}
        />
      )}
    </>
  )
}

function FileError({ error, retry }: { error: unknown; retry?: () => void }) {
  if (!error) return null
  return (
    <div role="alert" className="s3-error">
      <span>{typeof error === 'string' ? error : errorText(error)}</span>
      {retry && (
        <ControlButton className="text-link" type="button" onClick={retry}>
          Повторить
        </ControlButton>
      )}
    </div>
  )
}

function FileJobState({
  job,
  retryPreview,
}: {
  job: ReturnType<typeof useJob>
  retryPreview?: () => void
}) {
  return (
    <>
      <FileError error={job.error} retry={job.retry ?? retryPreview} />
      {job.busy && !job.data && <Busy />}
    </>
  )
}

function BucketDialog({
  title,
  subtitle,
  busy,
  onClose,
  children,
}: {
  title: string
  subtitle?: string
  busy: boolean
  onClose: () => void
  children: ReactNode
}) {
  const dialog = useRef<ModalHandle>(null)
  useEffect(() => {
    if (!dialog.current?.open) dialog.current?.showModal()
  }, [])
  const close = () => {
    dialog.current?.close()
    onClose()
  }
  return (
    <ModalSurface
      ref={dialog}
      className="s3-file-panel"
      aria-labelledby="s3-panel-title"
      onCancel={(event) => {
        event.preventDefault()
        if (!busy) close()
      }}
    >
      <div className="s3-panel-header">
        <div>
          <h2 id="s3-panel-title">{title}</h2>
          {subtitle && <small>{subtitle}</small>}
        </div>
        <ControlButton
          type="button"
          className="btn postgres-icon-button"
          aria-label="Закрыть панель"
          disabled={busy}
          onClick={close}
        >
          <X size={17} />
        </ControlButton>
      </div>
      {children}
    </ModalSurface>
  )
}

function ObjectDetails({
  resource,
  fileKey,
  canWrite,
  onClose,
  onChanged,
}: {
  resource: DataResource
  fileKey: string
  canWrite: boolean
  onClose: () => void
  onChanged: () => void
}) {
  const preview = useJob(resource)
  const write = useJob(resource)
  const load = preview.run
  const resetWrite = write.reset
  const [replacing, setReplacing] = useState(false)
  const [replaceBusy, setReplaceBusy] = useState(false)
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const info = preview.data?.key === fileKey ? preview.data : undefined
  const name = fileKey.split('/').filter(Boolean).at(-1) ?? fileKey
  useEffect(() => {
    void load('objects/preview', { key: fileKey, limitBytes: 1048576 })
  }, [fileKey, load])
  const deleted = write.status === 'succeeded' && !write.busy
  useEffect(() => {
    if (!deleted) return
    resetWrite()
    onChanged()
    onClose()
  }, [deleted, resetWrite, onChanged, onClose])

  const contentType = info?.contentType?.split(';', 1)[0].trim().toLowerCase() ?? ''
  const content = info?.contentBase64
  const text =
    content != null &&
    (/^(text\/|application\/(json|xml|javascript|yaml)$)/.test(contentType) ||
      /\.(md|txt|csv|json|yaml|yml|log)$/i.test(fileKey))
  const image =
    content && !info?.truncated && /^image\/(png|jpeg|gif|webp|avif|svg\+xml)$/.test(contentType)

  return (
    <BucketDialog
      title={name}
      subtitle={fileKey}
      busy={write.busy || replaceBusy}
      onClose={onClose}
    >
      <div className="s3-panel-body">
        <FileJobState job={write} />
        <FileJobState
          job={preview}
          retryPreview={() => void load('objects/preview', { key: fileKey, limitBytes: 1048576 })}
        />
        {info && (
          <>
            <dl className="s3-file-meta">
              {info.size != null && (
                <div>
                  <dt>Размер</dt>
                  <dd>{fileSize(info.size)}</dd>
                </div>
              )}
              {info.contentType && (
                <div>
                  <dt>Тип</dt>
                  <dd>{info.contentType}</dd>
                </div>
              )}
            </dl>
            {info.size === 0 ? (
              <Empty>Пустой файл</Empty>
            ) : text ? (
              contentType.includes('json') || name.toLowerCase().endsWith('.json') ? (
                <JsonCode
                  className="s3-preview-text"
                  text={new TextDecoder().decode(
                    Uint8Array.from(atob(content), (char) => char.charCodeAt(0)),
                  )}
                />
              ) : (
                <pre className="s3-preview-text">
                  {new TextDecoder().decode(
                    Uint8Array.from(atob(content), (char) => char.charCodeAt(0)),
                  )}
                </pre>
              )
            ) : image ? (
              <img
                className="s3-preview-image"
                alt={name}
                src={`data:${contentType};base64,${content}`}
              />
            ) : !info.truncated && content && contentType.startsWith('audio/') ? (
              <audio controls preload="metadata" src={`data:${contentType};base64,${content}`} />
            ) : !info.truncated && content && contentType.startsWith('video/') ? (
              <video
                controls
                preload="metadata"
                style={{ width: '100%', maxHeight: '60vh' }}
                src={`data:${contentType};base64,${content}`}
              />
            ) : (
              <Empty>
                {info.truncated
                  ? 'Файл превышает лимит предпросмотра. Скачайте его для просмотра.'
                  : 'Для этого формата предпросмотр недоступен.'}
              </Empty>
            )}
            {info.truncated && <small>Предпросмотр ограничен 1 МиБ.</small>}
          </>
        )}
        <div className="row-actions">
          <DownloadObject resource={resource} fileKey={fileKey} />
          {canWrite && info && (
            <ControlButton
              type="button"
              className="btn desktop-control"
              disabled={write.busy || replaceBusy}
              onClick={() => {
                resetWrite()
                setReplacing(!replacing)
              }}
            >
              {replacing ? 'Отменить замену' : 'Заменить'}
            </ControlButton>
          )}
          {canDelete && info?.etag && !replacing && (
            <ControlButton
              type="button"
              className="btn danger desktop-control"
              disabled={write.busy}
              onClick={async () => {
                if (await confirmAction('Удалить объект «' + fileKey + '»?'))
                  void write.run('objects/mutations', {
                    operation: 'delete',
                    key: fileKey,
                    expectedETag: info.etag,
                  })
              }}
            >
              Удалить
            </ControlButton>
          )}
        </div>
      </div>
      {replacing && canWrite && (
        <UploadForm
          resource={resource}
          target={{ key: fileKey, etag: info?.etag }}
          onBusy={setReplaceBusy}
          onSaved={() => {
            setReplacing(false)
            onChanged()
            void load('objects/preview', { key: fileKey, limitBytes: 1048576 })
          }}
        />
      )}
    </BucketDialog>
  )
}

function DownloadObject({ resource, fileKey }: { resource: DataResource; fileKey: string }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>()
  const active = useRef<AbortController>(null)
  const intent = useRef<string | undefined>(undefined)
  useEffect(() => () => active.current?.abort(), [])
  async function download() {
    if (active.current) return
    const controller = new AbortController()
    active.current = controller
    setBusy(true)
    setError(undefined)
    try {
      intent.current ??= crypto.randomUUID()
      let state = await request<Job>(
        dataPath('data-resources', resource.id) + '/objects/transfers',
        {
          method: 'POST',
          body: { key: fileKey, method: 'download' },
          idempotencyKey: intent.current,
          signal: controller.signal,
        },
      )
      intent.current = undefined
      const path = jobRoot + encodeURIComponent(state.id)
      for (let attempt = 0; pending(state.status) && attempt < 40; attempt++) {
        await new Promise((resolve) => setTimeout(resolve, 1000))
        controller.signal.throwIfAborted()
        state = await request<Job>(path, { signal: controller.signal })
      }
      if (state.status !== 'succeeded') throw new Error(state.error || 'Скачивание не готово.')
      controller.signal.throwIfAborted()
      const response = await fetch('/api/v1' + path + '/download', {
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        signal: controller.signal,
      })
      const disposition = response.headers.get('Content-Disposition')
      if (!response.ok || !disposition?.startsWith('attachment;'))
        throw new Error('Не удалось скачать файл (' + response.status + ').')
      const blob = await response.blob()
      controller.signal.throwIfAborted()
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = disposition.match(/filename="([^"]+)"/)?.[1] ?? 'download'
      document.body.append(link)
      link.click()
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 30000)
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure)
    } finally {
      active.current = null
      if (!controller.signal.aborted) setBusy(false)
    }
  }
  return (
    <>
      <ControlButton
        className="btn primary"
        type="button"
        disabled={busy}
        onClick={() => void download()}
      >
        <Download size={15} aria-hidden="true" /> {busy ? 'Готовим скачивание…' : 'Скачать'}
      </ControlButton>
      <FileError error={error} />
    </>
  )
}

function UploadObject({
  resource,
  prefix,
  onClose,
  onSaved,
}: {
  resource: DataResource
  prefix: string
  onClose: () => void
  onSaved: () => void
}) {
  const [busy, setBusy] = useState(false)
  return (
    <BucketDialog
      title="Загрузить файл"
      subtitle={prefix || resource.name}
      busy={busy}
      onClose={onClose}
    >
      <UploadForm
        resource={resource}
        prefix={prefix}
        onBusy={setBusy}
        onSaved={() => {
          onSaved()
          onClose()
        }}
      />
    </BucketDialog>
  )
}

function UploadForm({
  resource,
  prefix = '',
  target,
  onBusy,
  onSaved,
}: {
  resource: DataResource
  prefix?: string
  target?: { key: string; etag?: string | null }
  onBusy: (busy: boolean) => void
  onSaved: () => void
}) {
  const write = useJob(resource)
  const reset = write.reset
  const [reading, setReading] = useState(false)
  const [readError, setReadError] = useState<unknown>()
  const [key, setKey] = useState(target?.key ?? prefix)
  const busy = reading || write.busy
  const saved = write.status === 'succeeded' && !write.busy
  useEffect(() => {
    onBusy(busy)
  }, [busy, onBusy])
  useEffect(() => {
    if (!saved) return
    reset()
    onSaved()
  }, [saved, reset, onSaved])
  return (
    <form
      className="form s3-upload"
      onSubmit={async (event) => {
        event.preventDefault()
        if (busy) return
        const form = event.currentTarget
        const file = new FormData(form).get('file')
        if (!(file instanceof globalThis.File) || file.size > 1048576) {
          const input = form.elements.namedItem('file') as HTMLInputElement
          input.setCustomValidity('Выберите файл до 1 МиБ.')
          input.reportValidity()
          return
        }
        const etag = target?.etag ?? undefined
        if (
          !etag &&
          !(await confirmAction(
            'Записать объект по ключу «' + key + '»? Существующий объект будет заменён.',
          ))
        )
          return
        setReadError(undefined)
        setReading(true)
        try {
          const raw = new Uint8Array(await file.arrayBuffer())
          const contentBase64 = btoa(Array.from(raw, (byte) => String.fromCharCode(byte)).join(''))
          await write.run('objects/mutations', {
            operation: 'put',
            key,
            contentBase64,
            contentType: file.type || 'application/octet-stream',
            expectedETag: etag,
            force: !etag,
          })
        } catch (error) {
          setReadError(error)
        } finally {
          setReading(false)
        }
      }}
    >
      <Field label="Файл до 1 МиБ">
        <ControlInput
          type="file"
          name="file"
          required
          onChange={(event) => {
            event.target.setCustomValidity('')
            const file = event.target.files?.[0]
            if (file && !target)
              setKey((current) => (current === prefix ? prefix + file.name : current))
          }}
        />
      </Field>
      {!target && (
        <Field label="Ключ объекта">
          <ControlInput
            required
            maxLength={1024}
            value={key}
            onChange={(event) => setKey(event.target.value)}
          />
        </Field>
      )}
      <Submit busy={busy}>{target ? 'Заменить файл' : 'Загрузить файл'}</Submit>
      <FileError error={readError} />
      <FileJobState job={write} />
    </form>
  )
}

import { confirmAction } from '../../shared/ui/Confirmations'
import { ControlButton, ControlInput } from '../../shared/ui/controls'
import { ArrowLeft, ChevronRight, KeyRound, Pencil, Plus, RefreshCw, Trash2 } from 'lucide-react'
import { useSearchParams } from 'react-router-dom'
import { useEffect, useRef, useState } from 'react'
import type { DataResource } from '../../entities/data/types'
import { keyDisplay, keyTTL, replacementIssue } from '../../entities/data/kv'
import { Empty, Field, JsonView, KV, Panel, Submit } from '../../shared/ui'
import { JobState, render, useJob, type Result } from './BrowserShared'
import { KVEditor } from './KVEditor'

export function KVBrowser({ resource }: { resource: DataResource }) {
  const scan = useJob(resource),
    read = useJob(resource),
    write = useJob(resource)
  const [pattern, setPattern] = useState(''),
    [applied, setApplied] = useState('')
  const [cursors, setCursors] = useState<string[]>([])
  const [params, setParams] = useSearchParams()
  const selected = params.get('key') ?? undefined
  const [editingRequested, setEditing] = useState(false),
    [creatingRequested, setCreating] = useState(false)
  const [editSnapshot, setEditSnapshot] = useState<{ key: string; value: Result }>()
  // Route changes must hide a mismatched editor during render, before effects run.
  const editing = editingRequested && selected !== undefined && editSnapshot?.key === selected
  const creating = creatingRequested && selected === undefined
  const workspace = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if ((selected !== undefined || creating) && window.matchMedia('(max-width: 760px)').matches)
      workspace.current?.querySelector('.kv-value-panel')?.scrollIntoView({ block: 'start' })
  }, [selected, creating])
  const mutation = useRef<{ key: string; operation: string } | null>(null)
  const loadKey = read.run,
    load = scan.run,
    resetWrite = write.reset,
    resetRead = read.reset
  function navigateKey(key?: string) {
    setEditing(false)
    setCreating(false)
    resetWrite()
    setParams(
      (previous) => {
        const next = new URLSearchParams(previous)
        key === undefined ? next.delete('key') : next.set('key', key)
        return next
      },
      { preventScrollReset: true },
    )
  }
  useEffect(() => {
    setEditing(false)
    setEditSnapshot(undefined)
    if (selected !== undefined) setCreating(false)
    resetWrite()
    if (selected !== undefined) void loadKey('keys/read', { key: selected, limit: 1000 })
  }, [selected, loadKey, resetWrite])
  useEffect(() => {
    void load('keys/scan', { cursor: 0, pattern: '*', limit: 100, includeValues: true })
  }, [load])
  const refresh = write.status === 'succeeded' && !write.busy
  useEffect(() => {
    if (!refresh) return
    setEditing(false)
    setCreating(false)
    setCursors([])
    if (mutation.current?.operation === 'delete' && selected === mutation.current.key) {
      setParams(
        (previous) => {
          const next = new URLSearchParams(previous)
          next.delete('key')
          return next
        },
        { preventScrollReset: true },
      )
      resetRead()
    } else if (selected === undefined && mutation.current?.operation === 'replace') {
      setParams(
        (previous) => {
          const next = new URLSearchParams(previous)
          next.set('key', mutation.current!.key)
          return next
        },
        { preventScrollReset: true },
      )
    } else if (selected !== undefined) void loadKey('keys/read', { key: selected, limit: 1000 })
    resetWrite()
    void load('keys/scan', {
      cursor: 0,
      pattern: '*',
      regex: applied || undefined,
      limit: 100,
      includeValues: true,
    })
  }, [refresh, applied, load, loadKey, selected, resetWrite, resetRead, setParams])
  const data = read.data?.key === selected ? read.data : undefined
  const existing = data && data.type !== 'none'
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canMutate = canWrite && !!resource.writeConnectionId
  const canDelete = resource.allowedActions.includes('data.content.delete')
  const issue = data ? replacementIssue(data) : null
  const canReplace = canMutate && existing && !issue && !read.busy && !read.error
  const deletable =
    canDelete &&
    !!resource.writeConnectionId &&
    existing &&
    !!data.token &&
    data.editable &&
    !read.busy &&
    !read.error
  const scanKeys = (next: string, page: string[] = []) => {
    setApplied(next)
    setCursors(page)
    void load('keys/scan', {
      cursor: page.at(-1) ?? 0,
      pattern: '*',
      regex: next || undefined,
      limit: 100,
      includeValues: true,
    })
  }
  const reloadKey = async () => {
    if (
      (editing || creating) &&
      !(await confirmAction('Заменить черновик актуальным значением ключа?'))
    )
      return
    setEditing(false)
    setCreating(false)
    resetWrite()
    if (selected !== undefined) void loadKey('keys/read', { key: selected, limit: 1000 })
    else if (mutation.current?.key) navigateKey(mutation.current.key)
  }
  const mutate = (body: Record<string, unknown>) => {
    if (body.operation === 'replace') {
      if (creating) {
        if (body.expectedToken != null) return
      } else if (
        !editing ||
        body.key !== selected ||
        body.expectedToken !== editSnapshot?.value.token
      )
        return
    } else if (body.key !== selected) return
    mutation.current = { key: String(body.key), operation: String(body.operation) }
    void write.run('keys/mutations', body)
  }
  const failed = !!write.error
  return (
    <div
      ref={workspace}
      className={'kv-workspace' + (selected !== undefined || creating ? ' is-detail' : '')}
    >
      <Panel
        title="Ключи"
        className="kv-list-panel"
        action={
          <div className="row-actions">
            <ControlButton
              className="btn"
              iconOnly
              disabled={scan.busy || write.busy}
              onClick={() => scanKeys(applied, cursors)}
            >
              <RefreshCw size={16} />
              Обновить ключи
            </ControlButton>
            {canWrite && (
              <ControlButton
                className="btn primary"
                iconOnly
                disabled={write.busy || !canMutate}
                onClick={() => {
                  navigateKey()
                  resetRead()
                  setCreating(true)
                }}
              >
                <Plus size={16} />
                Добавить ключ
              </ControlButton>
            )}
          </div>
        }
      >
        <form
          className="section-filters kv-search"
          onSubmit={(event) => {
            event.preventDefault()
            scanKeys(pattern)
          }}
        >
          <Field label="Поиск по ключу" hint="Регулярное выражение, например ^session:[0-9]+$">
            <ControlInput
              aria-label="Поиск по ключу"
              value={pattern}
              placeholder="Все ключи"
              spellCheck={false}
              maxLength={128}
              onChange={(event) => setPattern(event.target.value)}
            />
          </Field>
          <Submit busy={scan.busy} disabled={write.busy}>
            Найти
          </Submit>
        </form>
        <JobState job={scan} />
        {scan.data && (
          <ul className="kv-key-list">
            {scan.data.rows.map(([key, type, value], index) => (
              <li key={typeof key === 'string' ? key : index}>
                {typeof key === 'string' ? (
                  <ControlButton
                    className={'kv-key-row' + (key === selected ? ' is-selected' : '')}
                    type="button"
                    disabled={write.busy}
                    aria-pressed={key === selected}
                    onClick={() => navigateKey(key)}
                  >
                    <KeyRound size={16} aria-hidden="true" />
                    <span className="kv-key-summary">
                      <strong>{key}</strong>
                      <small>{value == null ? 'Значение в просмотре' : render(value)}</small>
                    </span>
                    <span className="kv-key-type">{String(type ?? '—')}</span>
                    <ChevronRight size={16} aria-hidden="true" />
                  </ControlButton>
                ) : (
                  <span className="padded secondary">Бинарное имя ключа · только просмотр</span>
                )}
              </li>
            ))}
          </ul>
        )}
        {!scan.busy && scan.data?.rows.length === 0 && (
          <Empty>
            {scan.data.cursor && scan.data.cursor !== '0'
              ? 'В этой части ключей совпадений нет.'
              : 'Ключи не найдены.'}
          </Empty>
        )}
        {scan.data && (cursors.length > 0 || (scan.data.cursor && scan.data.cursor !== '0')) && (
          <div className="kv-pagination row-actions">
            <ControlButton
              className="btn"
              disabled={!cursors.length || scan.busy}
              onClick={() => scanKeys(applied, cursors.slice(0, -1))}
            >
              Назад
            </ControlButton>
            {scan.data.cursor && scan.data.cursor !== '0' && (
              <ControlButton
                className="btn"
                disabled={scan.busy}
                onClick={() => scanKeys(applied, [...cursors, scan.data!.cursor!])}
              >
                {scan.data.rows.length ? 'Далее' : 'Продолжить поиск'}
              </ControlButton>
            )}
          </div>
        )}
        {!canWrite && !canDelete && <p className="padded secondary">Только чтение</p>}
        {(canWrite || canDelete) && !resource.writeConnectionId && (
          <p className="padded secondary">
            Запись ещё не настроена: отсутствует подключение для изменения данных.
          </p>
        )}
      </Panel>
      <Panel
        className="kv-value-panel"
        title={creating ? 'Новый ключ' : (selected ?? 'Значение')}
        action={
          existing &&
          !creating &&
          !editing && (
            <div className="row-actions">
              {!canWrite && !canDelete && (
                <span className="secondary kv-read-only-label">Только чтение</span>
              )}
              {canDelete && (
                <ControlButton
                  className="btn danger"
                  disabled={write.busy || failed || !deletable}
                  onClick={async () => {
                    if (await confirmAction('Удалить ключ «' + data.key + '»?'))
                      mutate({ operation: 'delete', key: data.key, expectedToken: data.token })
                  }}
                >
                  <Trash2 size={16} />
                  Удалить
                </ControlButton>
              )}
              {canReplace && (
                <ControlButton
                  className="btn"
                  iconOnly
                  disabled={write.busy || failed}
                  onClick={() => {
                    setEditSnapshot({ key: selected!, value: data })
                    setEditing(true)
                  }}
                >
                  <Pencil size={16} />
                  Изменить ключ
                </ControlButton>
              )}
            </div>
          )
        }
      >
        {(selected !== undefined || creating) && (
          <div className="kv-value-toolbar">
            <ControlButton
              className="text-link"
              type="button"
              disabled={write.busy}
              onClick={() => {
                navigateKey()
                resetRead()
              }}
            >
              <ArrowLeft size={15} />
              Все ключи
            </ControlButton>
            {selected !== undefined && (
              <ControlButton
                className="btn"
                iconOnly
                disabled={read.busy || write.busy}
                onClick={() => void reloadKey()}
              >
                <RefreshCw size={16} />
                Обновить значение
              </ControlButton>
            )}
          </div>
        )}
        {(selected !== undefined || creating) &&
          (canWrite || canDelete) &&
          !resource.writeConnectionId && (
            <p className="padded secondary">
              Запись ещё не настроена: отсутствует подключение для изменения данных.
            </p>
          )}
        <JobState job={read} />
        {selected === undefined && !creating && <Empty>Выберите ключ из списка.</Empty>}
        {data?.type === 'none' && <Empty>Ключ не найден или срок хранения истёк.</Empty>}
        {existing && !editing && (
          <div className="kv-value-facts">
            <KV label="Тип">{data.type}</KV>
            <KV label="TTL">{keyTTL(data.ttlMs)}</KV>
            {data.size != null && (
              <KV label={data.type === 'string' ? 'Размер, байт' : 'Элементов'}>{data.size}</KV>
            )}
          </div>
        )}
        {existing && issue && <p className="padded secondary">{issue}</p>}
        {existing && canDelete && !data.token && (
          <p className="padded secondary">
            Для удаления сервер должен предоставить актуальный токен ключа.
          </p>
        )}
        {existing &&
          !editing &&
          (data.type === 'string' && typeof data.value === 'string' ? (
            <pre className="kv-text-value">
              {data.value || <span className="secondary">Пустая строка</span>}
            </pre>
          ) : (
            <JsonView value={keyDisplay(data)} />
          ))}
        {failed && (
          <div role="alert" className="kv-write-error">
            <strong>Изменения не сохранены</strong>
            <p>
              {typeof write.error === 'string'
                ? write.error
                : write.error instanceof Error
                  ? write.error.message
                  : 'Не удалось выполнить операцию.'}
            </p>
            <p>Обновите значение перед повторной записью. Черновик сохранён.</p>
            <ControlButton
              className="btn"
              disabled={read.busy || write.busy}
              onClick={() => void reloadKey()}
            >
              Загрузить актуальное значение
            </ControlButton>
          </div>
        )}
        {canMutate && (creating || (editing && editSnapshot)) && (
          <KVEditor
            key={creating ? 'create' : 'edit:' + editSnapshot!.key}
            creating={creating}
            initial={creating ? undefined : editSnapshot?.value}
            busy={write.busy}
            blocked={failed}
            submit={mutate}
            cancel={() => {
              setEditing(false)
              setCreating(false)
              resetWrite()
            }}
          />
        )}
        <JobState job={write} />
      </Panel>
    </div>
  )
}

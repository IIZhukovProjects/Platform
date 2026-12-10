import { confirmAction } from '../../shared/ui/Confirmations'
import {
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import { useSearchParams } from 'react-router-dom'
import { useEffect, useState } from 'react'
import type { DataResource } from '../../entities/data/types'
import { Empty, Field, JsonView, KV, Panel, Submit, Table, formData } from '../../shared/ui'
import { JobState, json, render, useJob } from './BrowserShared'

export function KVBrowser({ resource }: { resource: DataResource }) {
  const scan = useJob(resource),
    read = useJob(resource),
    write = useJob(resource)
  const [pattern, setPattern] = useState('')
  const [applied, setApplied] = useState('')
  const [cursors, setCursors] = useState<string[]>([])
  const [params, setParams] = useSearchParams()
  const selected = params.get('key') ?? undefined
  const [editing, setEditing] = useState(false)
  const [creating, setCreating] = useState(false)
  const loadKey = read.run
  function navigateKey(key?: string) {
    setEditing(false)
    setCreating(false)
    setParams(key === undefined ? {} : { key }, { preventScrollReset: true })
  }
  useEffect(() => {
    if (selected !== undefined) void loadKey('keys/read', { key: selected, limit: 1000 })
  }, [selected, loadKey])
  const load = scan.run
  const resetWrite = write.reset
  const resetRead = read.reset
  useEffect(() => {
    void load('keys/scan', { limit: 100, includeValues: true })
  }, [load])
  const refresh = write.status === 'succeeded' && !write.busy
  useEffect(() => {
    if (!refresh) return
    setEditing(false)
    setCreating(false)
    setCursors([])
    if (selected !== undefined) void loadKey('keys/read', { key: selected, limit: 1000 })
    else resetRead()
    resetWrite()
    void load('keys/scan', { regex: applied, limit: 100, includeValues: true })
  }, [refresh, applied, load, loadKey, selected, resetWrite, resetRead])
  const data = read.data?.key === selected ? read.data : undefined
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const scanKeys = (next: string, page: string[] = []) => {
    navigateKey()
    read.reset()
    setApplied(next)
    setCursors(page)
    void load('keys/scan', {
      cursor: page.at(-1) ?? '0',
      regex: next,
      limit: 100,
      includeValues: true,
    })
  }
  const kind = data?.type
  const current =
    kind === 'hash' || kind === 'zset'
      ? Array.isArray(data?.value)
        ? Object.fromEntries(data.value)
        : {}
      : (data?.value ?? '')
  return (
    <div className="section-columns kv-workspace">
      <Panel
        title="Ключи"
        action={
          canWrite && (
            <ControlButton
              type="button"
              className="btn desktop-control"
              onClick={() => {
                navigateKey()
                setCreating(true)
              }}
            >
              Добавить ключ
            </ControlButton>
          )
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
          <Submit busy={scan.busy}>Найти ключи</Submit>
          <JobState job={scan} />
        </form>
        {!scan.busy &&
          scan.data &&
          (scan.data.rows.length ? (
            <Table
              heads={['Ключ', 'Тип', 'Значение']}
              rows={scan.data.rows.map(([key, kind, value]) => [
                typeof key === 'string' ? (
                  <ControlButton
                    type="button"
                    className="text-link"
                    disabled={read.busy}
                    aria-pressed={key === selected}
                    onClick={() => navigateKey(key)}
                  >
                    {key}
                  </ControlButton>
                ) : (
                  render(key)
                ),
                typeof kind === 'string' ? kind : '—',
                value == null ? '—' : <code className="key-snippet">{render(value)}</code>,
              ])}
            />
          ) : (
            <Empty>
              {scan.data.cursor !== '0'
                ? 'В этой части ключей совпадений нет.'
                : 'Ключи не найдены.'}
            </Empty>
          ))}
        {!scan.busy &&
          scan.data &&
          (cursors.length > 0 || (scan.data.cursor && scan.data.cursor !== '0')) && (
            <div className="padded row-actions">
              {cursors.length > 0 && (
                <ControlButton
                  type="button"
                  className="btn"
                  onClick={() => scanKeys(applied, cursors.slice(0, -1))}
                >
                  Назад
                </ControlButton>
              )}
              {scan.data.cursor && scan.data.cursor !== '0' && (
                <ControlButton
                  type="button"
                  className="btn"
                  onClick={() => scanKeys(applied, [...cursors, scan.data!.cursor!])}
                >
                  {scan.data.rows.length ? 'Далее' : 'Продолжить поиск'}
                </ControlButton>
              )}
            </div>
          )}
      </Panel>
      <Panel
        title={creating ? 'Новый ключ' : (selected ?? 'Значение')}
        action={
          !!data?.editable &&
          !editing &&
          canWrite && (
            <ControlButton
              type="button"
              className="btn desktop-control"
              onClick={() => setEditing(true)}
            >
              Редактировать
            </ControlButton>
          )
        }
      >
        <JobState job={read} />
        {!selected && !creating && <Empty>Выберите ключ.</Empty>}
        {selected && data?.type === 'none' && <Empty>Ключ не найден.</Empty>}
        {selected && data && data.type !== 'none' && (
          <>
            <KV label="Тип">{data.type}</KV>
            <KV label="TTL">
              {data.ttlMs == null || data.ttlMs < 0 ? 'Без срока' : data.ttlMs + ' мс'}
            </KV>
            {data.truncated && <p className="padded secondary">Показана часть значения.</p>}
            {!editing && <JsonView value={data.value} />}
          </>
        )}
        {canWrite && (creating || (editing && data?.editable)) && (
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
              <ControlInput
                name="key"
                required
                maxLength={1024}
                defaultValue={selected}
                readOnly={Boolean(selected)}
              />
            </Field>
            <Field label="Тип">
              <ControlSelect name="type" defaultValue={kind && kind !== 'none' ? kind : 'string'}>
                {['string', 'hash', 'list', 'set', 'zset'].map((type) => (
                  <option key={type}>{type}</option>
                ))}
              </ControlSelect>
            </Field>
            <Field label="Значение (JSON)">
              <ControlTextarea
                name="value"
                required
                defaultValue={JSON.stringify(current, null, 2)}
                onInput={(event) => event.currentTarget.setCustomValidity('')}
              />
            </Field>
            <Field label="TTL, секунд" hint="Пустое поле сохраняет текущий TTL.">
              <ControlInput name="ttl" type="number" min={0} max={315360000} />
            </Field>
            <div className="row-actions">
              <Submit busy={write.busy}>{selected ? 'Обновить ключ' : 'Добавить ключ'}</Submit>
              <ControlButton
                type="button"
                className="btn"
                onClick={() => {
                  setCreating(false)
                  setEditing(false)
                }}
              >
                Отмена
              </ControlButton>
              {canDelete && data?.token && (
                <ControlButton
                  type="button"
                  className="btn danger"
                  disabled={write.busy}
                  onClick={async () => {
                    if (await confirmAction('Удалить ключ «' + data.key + '»?'))
                      void write.run('keys/mutations', {
                        operation: 'delete',
                        key: data.key,
                        expectedToken: data.token,
                      })
                  }}
                >
                  Удалить ключ
                </ControlButton>
              )}
            </div>
          </form>
        )}
        <JobState job={write} />
      </Panel>
    </div>
  )
}

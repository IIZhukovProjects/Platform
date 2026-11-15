import { useEffect, useState } from 'react'
import type { DataResource } from '../../entities/data/types'
import { Empty, Field, JsonView, Panel, Submit, Table, formData } from '../../shared/ui'
import { JobState, json, render, useJob } from './BrowserShared'

export function KVBrowser({ resource }: { resource: DataResource }) {
  const scan = useJob(resource),
    read = useJob(resource),
    write = useJob(resource)
  const [pattern, setPattern] = useState('')
  const [applied, setApplied] = useState('')
  const [cursors, setCursors] = useState<string[]>([])
  const [selected, setSelected] = useState<string>()
  const load = scan.run
  const resetWrite = write.reset
  const resetRead = read.reset
  useEffect(() => {
    void load('keys/scan', { limit: 100, includeValues: true })
  }, [load])
  const refresh = write.status === 'succeeded' && !write.busy
  useEffect(() => {
    if (!refresh) return
    setSelected(undefined)
    setCursors([])
    resetRead()
    resetWrite()
    void load('keys/scan', { regex: applied, limit: 100, includeValues: true })
  }, [refresh, applied, load, resetWrite, resetRead])
  const data = read.data?.key === selected ? read.data : undefined
  const canWrite = resource.allowedActions.includes('data.content.write')
  const canDelete = canWrite && resource.allowedActions.includes('data.content.delete')
  const scanKeys = (next: string, page: string[] = []) => {
    setSelected(undefined)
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
    <Panel title="Ключи KV">
      <form
        className="form"
        onSubmit={(event) => {
          event.preventDefault()
          scanKeys(pattern)
        }}
      >
        <Field label="Поиск по ключу" hint="Регулярное выражение, например ^session:[0-9]+$">
          <input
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
                <button
                  type="button"
                  className="text-link"
                  disabled={read.busy}
                  aria-pressed={key === selected}
                  onClick={() => {
                    setSelected(key)
                    void read.run('keys/read', { key, limit: 1000 })
                  }}
                >
                  {key}
                </button>
              ) : (
                render(key)
              ),
              typeof kind === 'string' ? kind : '—',
              value == null ? '—' : <code className="key-snippet">{render(value)}</code>,
            ])}
          />
        ) : (
          <Empty>
            {scan.data.cursor !== '0' ? 'В этой части ключей совпадений нет.' : 'Ключи не найдены.'}
          </Empty>
        ))}
      {!scan.busy &&
        scan.data &&
        (cursors.length > 0 || (scan.data.cursor && scan.data.cursor !== '0')) && (
          <div className="padded row-actions">
            {cursors.length > 0 && (
              <button
                type="button"
                className="btn"
                onClick={() => scanKeys(applied, cursors.slice(0, -1))}
              >
                Назад
              </button>
            )}
            {scan.data.cursor && scan.data.cursor !== '0' && (
              <button
                type="button"
                className="btn"
                onClick={() => scanKeys(applied, [...cursors, scan.data!.cursor!])}
              >
                {scan.data.rows.length ? 'Далее' : 'Продолжить поиск'}
              </button>
            )}
          </div>
        )}
      <div className="padded">
        <JobState job={read} />
      </div>
      {data && (
        <div className="padded">
          <strong>
            {data.key} · {data.type}
          </strong>
          {data.ttlMs != null && <p>TTL: {data.ttlMs < 0 ? '—' : data.ttlMs + ' мс'}</p>}
          {data.truncated && <p className="secondary">Показана часть значения.</p>}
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

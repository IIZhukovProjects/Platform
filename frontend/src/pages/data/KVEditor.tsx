import { JsonEditor } from '../../shared/ui/JsonCode'
import { useState } from 'react'
import {
  keyDraft,
  keyTTL,
  keyTypes,
  keyValidation,
  parseKeyValue,
  ttlMutation,
  type KeyType,
  type TTLMode,
} from '../../entities/data/kv'
import { Field, Submit } from '../../shared/ui'
import {
  ControlButton,
  ControlInput,
  ControlSelect,
  ControlTextarea,
} from '../../shared/ui/controls'
import type { Result } from './BrowserShared'

export function KVEditor({
  initial,
  busy,
  blocked,
  creating,
  submit,
  cancel,
}: {
  initial?: Result
  busy: boolean
  blocked: boolean
  creating: boolean
  submit: (value: Record<string, unknown>) => void
  cancel: () => void
}) {
  const [key, setKey] = useState(initial?.key ?? '')
  const [type, setType] = useState<KeyType>((initial?.type as KeyType) ?? 'string')
  const [draft, setDraft] = useState(initial ? keyDraft(initial) : '')
  const [ttl, setTTL] = useState<TTLMode>(creating ? 'persistent' : 'keep')
  const [seconds, setSeconds] = useState('')
  const [error, setError] = useState<string>()
  const ValueEditor = type === 'string' ? ControlTextarea : JsonEditor
  return (
    <form
      className="form kv-editor"
      onSubmit={(event) => {
        event.preventDefault()
        if (busy || blocked) return
        try {
          const invalid = keyValidation(key)
          if (invalid) throw new Error(invalid)
          const value = parseKeyValue(type, draft)
          const ttlFields = ttlMutation(ttl, seconds)
          setError(undefined)
          submit({
            operation: 'replace',
            key,
            type,
            value,
            expectedToken: creating ? undefined : initial?.token,
            ...ttlFields,
          })
        } catch (problem) {
          setError((problem as Error).message)
        }
      }}
    >
      <fieldset disabled={busy} className="kv-editor-fields">
        {creating && (
          <Field label="Ключ">
            <ControlInput
              required
              value={key}
              readOnly={!creating}
              maxLength={1024}
              onChange={(event) => setKey(event.target.value)}
            />
          </Field>
        )}
        <Field label="Тип">
          <ControlSelect
            aria-label="Тип значения"
            value={type}
            onChange={(event) => {
              const next = event.target.value as KeyType
              setType(next)
              setDraft(next === 'string' ? '' : next === 'hash' || next === 'zset' ? '{}' : '[]')
              setError(undefined)
            }}
          >
            {keyTypes.map((kind) => (
              <option key={kind}>{kind}</option>
            ))}
          </ControlSelect>
        </Field>
        <Field
          label={type === 'string' ? 'Значение' : 'Значение (JSON)'}
          hint={
            type === 'string'
              ? 'Обычный текст, без JSON-кавычек. До 64 КиБ.'
              : type === 'zset'
                ? 'Объект: имя элемента → числовой вес.'
                : type === 'hash'
                  ? 'Объект со строковыми значениями.'
                  : 'Массив строк.'
          }
        >
          <ValueEditor
            aria-label="Значение ключа"
            value={draft}
            spellCheck={false}
            onChange={(event) => {
              setDraft(event.target.value)
              setError(undefined)
            }}
          />
        </Field>
        <Field
          label="Срок хранения"
          hint={!creating ? `Текущий TTL: ${keyTTL(initial?.ttlMs)}` : undefined}
        >
          <ControlSelect
            aria-label="Срок хранения"
            value={ttl}
            onChange={(event) => setTTL(event.target.value as TTLMode)}
          >
            {!creating && <option value="keep">Сохранить текущий TTL</option>}
            <option value="set">Задать TTL</option>
            <option value="persistent">Без срока</option>
          </ControlSelect>
        </Field>
        {ttl === 'set' && (
          <Field
            label="TTL, секунд"
            hint="Положительное число. Нулевой TTL удаляет ключ и здесь не используется."
          >
            <ControlInput
              required
              type="number"
              min={1}
              max={315360000}
              step={1}
              value={seconds}
              onChange={(event) => setSeconds(event.target.value)}
            />
          </Field>
        )}
      </fieldset>
      {error && (
        <p role="alert" className="text-red">
          {error}
        </p>
      )}
      <div className="row-actions kv-editor-actions">
        <ControlButton className="btn" type="button" disabled={busy} onClick={cancel}>
          Отмена
        </ControlButton>
        <Submit busy={busy} disabled={blocked}>
          {creating ? 'Создать ключ' : 'Сохранить'}
        </Submit>
      </div>
    </form>
  )
}

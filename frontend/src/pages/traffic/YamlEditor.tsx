import { confirmAction } from '../../shared/ui/Confirmations'
import { ButtonLabel, ControlButton, ControlInput, ControlTextarea } from '../../shared/ui/controls'
import { useEffect, useState } from 'react'
import { FileUp } from 'lucide-react'
import { isMap, parseDocument, stringify } from 'yaml'
import { ApiError } from '../../shared/api/client'
import { errorText, isRevisionError } from '../../shared/api/model'
import { Panel, Submit, useCommand } from '../../shared/ui'
import { MAX_IMPORT_BYTES, validateImportSize } from '../../entities/traffic/import'
import type { PoolSpec, ProxyPool } from '../../entities/traffic/types'

export const configYaml = (spec: PoolSpec) =>
  stringify(spec, {
    indent: 2,
    lineWidth: 0,
    defaultStringType: 'QUOTE_DOUBLE',
    defaultKeyType: 'PLAIN',
  })

export function downloadConfig(pool: ProxyPool, format: 'yaml' | 'json') {
  const content = format === 'yaml' ? configYaml(pool.spec) : JSON.stringify(pool.spec, null, 2)
  const url = URL.createObjectURL(
    new Blob([content], { type: format === 'yaml' ? 'text/yaml' : 'application/json' }),
  )
  const link = document.createElement('a')
  link.href = url
  link.download = pool.id + '.' + format
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 30000)
}

export function YamlEditor({
  pool,
  path,
  onSaved,
  onClose,
  reload,
}: {
  pool: ProxyPool
  path: string
  onSaved: (pool: ProxyPool) => void
  onClose: () => void
  reload: () => unknown
}) {
  const save = useCommand()
  const [baseline, setBaseline] = useState(() => ({
    revision: pool.revision,
    text: configYaml(pool.spec),
  }))
  const [content, setContent] = useState(baseline.text)
  const [error, setError] = useState<string>()
  const [comparing, setComparing] = useState(false)
  const [readingFile, setReadingFile] = useState(false)
  const dirty = baseline.text !== content
  const stale = baseline.revision !== pool.revision || isRevisionError(save.error)
  const currentAvailable = baseline.revision !== pool.revision
  const busy = save.busy || readingFile
  useEffect(() => {
    if (!dirty) return
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])
  const change = (value: string) => {
    setContent(value)
    setError(undefined)
    if (save.error && !isRevisionError(save.error)) save.reset()
  }
  const errorMessage =
    error ?? (save.error && !isRevisionError(save.error) ? errorText(save.error) : null)
  return (
    <Panel title="Конфигурация YAML" className="proxy-editor">
      <form
        className="proxy-yaml-form"
        onSubmit={async (event) => {
          event.preventDefault()
          if (busy || !dirty || stale) return
          const size = validateImportSize(content)
          if (size) {
            setError(size)
            return
          }
          const doc = parseDocument(content, { prettyErrors: false })
          if (doc.errors.length) {
            const problem = doc.errors[0]
            const line = content.slice(0, problem.pos[0]).split('\n').length
            setError('Строка ' + line + ': ' + problem.message)
            return
          }
          if (!isMap(doc.contents)) {
            setError('Укажите конфигурацию пула в YAML.')
            return
          }
          const result: ProxyPool | undefined = await save.run(path + '/import', {
            method: 'POST',
            body: { revision: baseline.revision, content },
          })
          if (result) onSaved(result)
          else void reload()
        }}
      >
        <div className="proxy-editor-toolbar">
          <span>Версия {baseline.revision}</span>
          <ButtonLabel className="btn proxy-import-button">
            <FileUp size={15} aria-hidden="true" /> Загрузить YAML / JSON
            <ControlInput
              type="file"
              accept=".yaml,.yml,.json"
              aria-label="Загрузить YAML / JSON"
              disabled={busy}
              onChange={async (event) => {
                const input = event.currentTarget
                const file = input.files?.[0]
                input.value = ''
                if (!file) return
                if (file.size > MAX_IMPORT_BYTES) {
                  setError('Размер файла превышает 512 КиБ.')
                  return
                }
                if (dirty && !(await confirmAction('Заменить черновик содержимым файла?'))) return
                setReadingFile(true)
                try {
                  change(await file.text())
                } catch {
                  setError('Не удалось прочитать файл.')
                } finally {
                  setReadingFile(false)
                }
              }}
            />
          </ButtonLabel>
        </div>
        {stale && (
          <div className="proxy-revision-conflict" role="status">
            <strong>
              {currentAvailable
                ? 'На сервере версия ' + pool.revision
                : 'Конфигурация изменилась на сервере'}
            </strong>
            <span>Черновик сохранён. Сверьте изменения перед отправкой.</span>
            <div className="row-actions">
              {currentAvailable ? (
                <ControlButton
                  type="button"
                  className="btn"
                  onClick={() => setComparing((value) => !value)}
                >
                  {comparing ? 'Закрыть актуальный YAML' : 'Сверить с актуальным YAML'}
                </ControlButton>
              ) : (
                <ControlButton type="button" className="btn" onClick={() => void reload()}>
                  Загрузить актуальную версию
                </ControlButton>
              )}
            </div>
          </div>
        )}
        <div className={comparing && currentAvailable ? 'proxy-yaml-compare' : undefined}>
          <label className="proxy-yaml-field">
            {comparing && currentAvailable && <strong>Черновик</strong>}
            <ControlTextarea
              aria-label="YAML конфигурации"
              aria-invalid={Boolean(errorMessage)}
              aria-describedby={errorMessage ? 'proxy-yaml-error' : undefined}
              required
              spellCheck={false}
              autoCapitalize="off"
              autoComplete="off"
              disabled={busy}
              value={content}
              onChange={(event) => change(event.target.value)}
            />
          </label>
          {comparing && currentAvailable && (
            <label className="proxy-yaml-field">
              <strong>Актуальная версия {pool.revision}</strong>
              <ControlTextarea
                aria-label="Актуальный YAML"
                readOnly
                spellCheck={false}
                value={configYaml(pool.spec)}
              />
            </label>
          )}
        </div>
        {comparing && currentAvailable && (
          <div className="row-actions">
            <ControlButton
              type="button"
              className="btn"
              onClick={() => {
                setBaseline({ revision: pool.revision, text: configYaml(pool.spec) })
                setComparing(false)
                save.reset()
              }}
            >
              Сверил, оставить черновик
            </ControlButton>
            <ControlButton
              type="button"
              className="btn"
              onClick={async () => {
                if (dirty && !(await confirmAction('Заменить черновик актуальной конфигурацией?')))
                  return
                const text = configYaml(pool.spec)
                setBaseline({ revision: pool.revision, text })
                setContent(text)
                setError(undefined)
                setComparing(false)
                save.reset()
              }}
            >
              Загрузить актуальный YAML в редактор
            </ControlButton>
          </div>
        )}
        {errorMessage && (
          <div id="proxy-yaml-error" className="notice error-notice" role="alert">
            {errorMessage}
            {save.error instanceof ApiError && save.error.fields.length > 0 && (
              <ul>
                {save.error.fields.map((entry) => (
                  <li key={entry.path + entry.message}>
                    {entry.path} {entry.message}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
        <div className="proxy-editor-footer row-actions">
          <Submit busy={busy} disabled={!dirty || stale}>
            Сохранить и применить
          </Submit>
          <ControlButton
            type="button"
            className="btn"
            disabled={busy}
            onClick={async () => {
              if (!dirty || (await confirmAction('Закрыть редактор без сохранения?'))) onClose()
            }}
          >
            Отмена
          </ControlButton>
        </div>
      </form>
    </Panel>
  )
}

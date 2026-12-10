import { useId, useState } from 'react'
import { Button, Icon, Label, Switch, Tooltip } from '@gravity-ui/uikit'
import { Pencil, Check, Xmark, Code } from '@gravity-ui/icons'
import type { Vps } from '../../shared/api/types'
import { ControlInput } from '../../shared/ui/controls'
import { ErrorNotice, Panel, useCommand } from '../../shared/ui'

function LabelsJson({
  value,
  onChange,
  disabled,
}: {
  value: string
  onChange: (value: string) => void
  disabled: boolean
}) {
  const id = useId()
  const tokens = value.split(
    /("(?:\\.|[^"\\])*"\s*:?|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g,
  )
  const [error, setError] = useState('')
  const validate = (text: string, element: HTMLTextAreaElement) => {
    try {
      const labels = JSON.parse(text)
      if (
        !labels ||
        typeof labels !== 'object' ||
        Array.isArray(labels) ||
        Object.values(labels).some((item) => typeof item !== 'string')
      )
        throw new Error()
      element.setCustomValidity('')
      setError('')
    } catch {
      const message = 'Ожидается JSON-объект со строковыми значениями.'
      element.setCustomValidity(message)
      setError(message)
    }
  }
  return (
    <div className="vps-json-field">
      <div className="vps-json-heading">
        <label htmlFor={id}>Метки · JSON</label>
        <Button
          view="flat-secondary"
          type="button"
          disabled={disabled || !!error}
          aria-label="Форматировать JSON"
          title="Форматировать"
          onClick={() => {
            try {
              onChange(JSON.stringify(JSON.parse(value), null, 2))
            } catch {}
          }}
        >
          <Icon data={Code} size={16} />
        </Button>
      </div>
      <div className="vps-json-editor">
        <pre aria-hidden="true">
          {tokens.map((token, index) => (
            <span
              key={index}
              className={
                /^"/.test(token)
                  ? /:\s*$/.test(token)
                    ? 'json-key'
                    : 'json-string'
                  : /^(true|false|null)$/.test(token)
                    ? 'json-literal'
                    : /^-?\d/.test(token)
                      ? 'json-number'
                      : undefined
              }
            >
              {token}
            </span>
          ))}
          {'\u200b'}
        </pre>
        <textarea
          id={id}
          aria-label="Метки (JSON)"
          aria-invalid={!!error}
          aria-describedby={error ? id + '-error' : undefined}
          value={value}
          spellCheck={false}
          disabled={disabled}
          onChange={(event) => {
            onChange(event.target.value)
            validate(event.target.value, event.currentTarget)
          }}
          onBlur={(event) => {
            if (!error) {
              try {
                onChange(JSON.stringify(JSON.parse(event.target.value), null, 2))
              } catch {}
            }
          }}
        />
      </div>
      {error && (
        <p id={id + '-error'} className="text-red" role="alert">
          {error}
        </p>
      )}
    </div>
  )
}
export function VpsMetadata({ host, onSaved }: { host: Vps; onSaved: () => void }) {
  const cmd = useCommand()
  const [snapshot, setSnapshot] = useState<Vps | null>(null)
  const [name, setName] = useState(host.name),
    [labels, setLabels] = useState(JSON.stringify(host.labels, null, 2)),
    [maintenance, setMaintenance] = useState(host.maintenance),
    [scheduling, setScheduling] = useState(host.schedulingEnabled)
  const edit = () => {
    cmd.reset()
    setSnapshot(host)
    setName(host.name)
    setLabels(JSON.stringify(host.labels, null, 2))
    setMaintenance(host.maintenance)
    setScheduling(host.schedulingEnabled)
  }
  return (
    <form
      className="vps-settings-form"
      onSubmit={async (event) => {
        event.preventDefault()
        if (!snapshot) return
        const result = await cmd.run('/vps/' + encodeURIComponent(host.id), {
          method: 'PATCH',
          revision: snapshot.revision,
          body: { name, labels: JSON.parse(labels), maintenance, schedulingEnabled: scheduling },
        })
        if (result) {
          setSnapshot(null)
          onSaved()
        }
      }}
    >
      <Panel
        title="Параметры сервера"
        action={
          host.allowedActions.includes('vps.update') && (
            <div className="row-actions desktop-control">
              {snapshot ? (
                <>
                  <Tooltip content="Отменить">
                    <Button
                      view="flat-secondary"
                      type="button"
                      aria-label="Отменить изменения"
                      disabled={cmd.busy}
                      onClick={() => setSnapshot(null)}
                    >
                      <Icon data={Xmark} size={16} />
                    </Button>
                  </Tooltip>
                  <Tooltip content="Сохранить">
                    <Button
                      view="action"
                      type="submit"
                      aria-label="Сохранить параметры"
                      loading={cmd.busy}
                    >
                      <Icon data={Check} size={16} />
                    </Button>
                  </Tooltip>
                </>
              ) : (
                <Tooltip content="Редактировать">
                  <Button
                    view="flat-secondary"
                    type="button"
                    aria-label="Редактировать параметры"
                    onClick={edit}
                  >
                    <Icon data={Pencil} size={16} />
                  </Button>
                </Tooltip>
              )}
            </div>
          )
        }
      >
        <div className="vps-settings-fields">
          <div className="vps-settings-field">
            <label htmlFor="vps-metadata-name">Название</label>
            {snapshot ? (
              <ControlInput
                id="vps-metadata-name"
                autoFocus
                name="name"
                aria-label="Название"
                value={name}
                onChange={(event) => setName(event.target.value)}
                pattern="[a-z][a-z0-9\-]{0,48}"
                required
                disabled={cmd.busy}
              />
            ) : (
              <span>{host.name}</span>
            )}
          </div>
          <div className="vps-settings-field">
            <span>Размещение</span>
            {snapshot ? (
              <Switch checked={scheduling} onUpdate={setScheduling} disabled={cmd.busy}>
                Разрешить размещение
              </Switch>
            ) : (
              <Label size="xs" theme={host.schedulingEnabled ? 'success' : 'normal'}>
                {host.schedulingEnabled ? 'Разрешено' : 'Отключено'}
              </Label>
            )}
          </div>
          <div className="vps-settings-field">
            <span>Обслуживание</span>
            {snapshot ? (
              <Switch checked={maintenance} onUpdate={setMaintenance} disabled={cmd.busy}>
                Режим обслуживания
              </Switch>
            ) : (
              <Label size="xs" theme={host.maintenance ? 'warning' : 'normal'}>
                {host.maintenance ? 'Включено' : 'Выключено'}
              </Label>
            )}
          </div>
          <div className="vps-settings-labels">
            {snapshot ? (
              <LabelsJson value={labels} onChange={setLabels} disabled={cmd.busy} />
            ) : (
              <>
                <span className="secondary">Метки</span>
                <div className="vps-labels">
                  {Object.entries(host.labels).length ? (
                    Object.entries(host.labels).map(([key, value]) => (
                      <Label key={key} size="s">
                        {key}: {value}
                      </Label>
                    ))
                  ) : (
                    <span className="secondary">Не заданы</span>
                  )}
                </div>
              </>
            )}
          </div>
        </div>
        <ErrorNotice error={cmd.error} retry={onSaved} />
      </Panel>
    </form>
  )
}

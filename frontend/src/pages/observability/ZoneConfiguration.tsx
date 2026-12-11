import { useState } from 'react'
import { Pencil } from 'lucide-react'
import type { IngestionMode, Placement, Zone } from '../../entities/observability/types'
import { zonePath } from '../../entities/observability/types'
import { ApiError } from '../../shared/api/client'
import { isRevisionError } from '../../shared/api/model'
import { ErrorNotice, Field, Panel, Submit, useCommand } from '../../shared/ui'
import { EditorDialog } from '../../shared/ui/EditorDialog'
import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { PlacementFields } from './Shared'
import './zone-configuration.css'

export const ingestionLabel = (mode?: IngestionMode) =>
  mode === 'available-site' ? 'Одна доступная площадка' : 'Подтверждение обеих площадок'

export function IngestionModeField({
  value,
  onChange,
  availableOnly = false,
}: {
  value: IngestionMode
  availableOnly?: boolean
  onChange: (mode: IngestionMode) => void
}) {
  return (
    <Field
      label="Приём данных"
      hint={
        value === 'available-site'
          ? 'Достаточно одной доступной площадки. История на площадках может временно различаться.'
          : 'При двух площадках данные подтверждаются обеими. Недоступность одной задерживает приём.'
      }
    >
      <ControlSelect
        aria-label="Режим приёма данных"
        value={value}
        onChange={(event) => onChange(event.target.value as IngestionMode)}
      >
        <option value="two-receipt" disabled={availableOnly}>
          Подтверждение обеих площадок
        </option>
        <option value="available-site">Одна доступная площадка</option>
      </ControlSelect>
    </Field>
  )
}

export function ZoneConfiguration({
  zone,
  manage,
  reload,
}: {
  zone: Zone
  manage: boolean
  reload: () => unknown
}) {
  const [editing, setEditing] = useState(false)
  return (
    <Panel
      title="Приём данных"
      action={
        manage &&
        Number.isInteger(zone.revision) && (
          <ControlButton className="btn" iconOnly onClick={() => setEditing(true)}>
            <Pencil size={16} /> Настроить площадки
          </ControlButton>
        )
      }
    >
      <div className="form">
        <strong>{ingestionLabel(zone.ingestionMode)}</strong>
        <p className="form-hint">
          {zone.ingestionMode === 'available-site'
            ? 'Достаточно одной доступной площадки. История на площадках может временно различаться.'
            : zone.recovery
              ? 'Приём требует подтверждения обеих площадок.'
              : 'Настроена одна площадка.'}
        </p>
      </div>
      {editing && manage && (
        <ConfigureZone zone={zone} reload={reload} close={() => setEditing(false)} />
      )}
    </Panel>
  )
}

function ConfigureZone({
  zone,
  reload,
  close,
}: {
  zone: Zone
  reload: () => unknown
  close: () => void
}) {
  const [revision, setRevision] = useState(zone.revision!)
  const [recovery, setRecovery] = useState<Placement>(
    zone.recovery ?? { vpsId: '', failureDomain: '' },
  )
  const [mode, setMode] = useState<IngestionMode>(zone.ingestionMode ?? 'two-receipt')
  const cmd = useCommand()
  const stale =
    revision !== zone.revision ||
    isRevisionError(cmd.error) ||
    (cmd.error instanceof ApiError && cmd.error.code === 'revision_mismatch')
  const dirty =
    mode !== (zone.ingestionMode ?? 'two-receipt') ||
    recovery.vpsId !== (zone.recovery?.vpsId ?? '') ||
    recovery.failureDomain !== (zone.recovery?.failureDomain ?? '')
  const conflict =
    recovery.vpsId === zone.primary.vpsId || recovery.failureDomain === zone.primary.failureDomain
  return (
    <EditorDialog title="Настройки площадок" close={close} busy={cmd.busy}>
      <form
        className="form"
        onSubmit={async (event) => {
          event.preventDefault()
          if (stale || conflict || cmd.busy || !dirty) return
          const result = await cmd.run(zonePath(zone.id), {
            method: 'PUT',
            body: { expectedRevision: revision, recovery, ingestionMode: mode },
          })
          if (result) close()
          else void reload()
        }}
      >
        {zone.recovery ? (
          <fieldset className="obs-placement">
            <legend>Резервная площадка</legend>
            <Field label="VPS">
              <ControlInput readOnly value={recovery.vpsId} />
            </Field>
            <Field label="Домен отказа">
              <ControlInput readOnly value={recovery.failureDomain} />
            </Field>
          </fieldset>
        ) : (
          <PlacementFields
            label="Резервная площадка"
            value={recovery}
            onChange={setRecovery}
            excluded={[zone.primary.vpsId]}
          />
        )}
        <IngestionModeField
          value={mode}
          onChange={setMode}
          availableOnly={zone.ingestionMode === 'available-site'}
        />
        <p className="form-hint">
          Изменения запустят настройку площадок. Готовность появится после завершения установки.
        </p>
        {conflict && (
          <p role="alert" className="text-red">
            Выберите разные VPS и домены отказа.
          </p>
        )}
        {stale && (
          <div role="status" className="notice">
            <strong>Настройки изменились на сервере</strong>
            <p>Черновик сохранён. Загрузите актуальные настройки перед повторным сохранением.</p>
            {revision !== zone.revision ? (
              <ControlButton
                type="button"
                className="btn"
                onClick={() => {
                  setRevision(zone.revision!)
                  setRecovery(zone.recovery ?? { vpsId: '', failureDomain: '' })
                  setMode(zone.ingestionMode ?? 'two-receipt')
                  cmd.reset()
                }}
              >
                Загрузить актуальные настройки
              </ControlButton>
            ) : (
              <ControlButton type="button" className="btn" onClick={() => void reload()}>
                Обновить данные
              </ControlButton>
            )}
          </div>
        )}
        <ErrorNotice error={cmd.error} />
        <div className="row-actions">
          <ControlButton type="button" className="btn" disabled={cmd.busy} onClick={close}>
            Отмена
          </ControlButton>
          <Submit
            busy={cmd.busy}
            disabled={stale || conflict || !dirty || !recovery.vpsId || !recovery.failureDomain}
          >
            Сохранить
          </Submit>
        </div>
      </form>
    </EditorDialog>
  )
}

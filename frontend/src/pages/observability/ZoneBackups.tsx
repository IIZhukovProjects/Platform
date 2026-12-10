import { ControlButton, ControlInput, ControlSelect } from '../../shared/ui/controls'
import { useEffect, useState } from 'react'
import { useUnit } from 'effector-react'
import type {
  Zone,
  Deployment,
  Site,
  Placement,
  BackupSchedule,
  BackupStatus,
} from '../../entities/observability/types'
import { zonePath, siteLabel } from '../../entities/observability/types'
import { $zoneBackups, backupRemembered } from '../../features/observability/model'
import { useResource } from '../../shared/api/model'
import {
  Panel,
  Field,
  KV,
  Status,
  Empty,
  Busy,
  ErrorNotice,
  Submit,
  date,
  bytes,
  formData,
  useCommand,
} from '../../shared/ui'
import { PlacementFields, OperationState } from './Shared'
function SiteSelect({
  deployments,
  value,
  onChange,
}: {
  deployments: Deployment[]
  value: Site
  onChange: (site: Site) => void
}) {
  return (
    <Field label="Площадка">
      <ControlSelect value={value} onChange={(e) => onChange(e.target.value as Site)}>
        {deployments.map((d) => (
          <option key={d.site} value={d.site} disabled={d.status !== 'succeeded'}>
            {siteLabel(d.site)} · {d.status}
          </option>
        ))}
      </ControlSelect>
    </Field>
  )
}
export function ZoneBackups({
  zone,
  deployments,
  manage,
}: {
  zone: Zone
  deployments: Deployment[]
  manage: boolean
}) {
  const path = zonePath(zone.id),
    schedule = useResource<BackupSchedule | null>(path + '/journal-backup-schedule', 30000),
    cmd = useCommand(),
    disableSchedule = useCommand()
  const [site, setSite] = useState<Site>('primary'),
    [target, setTarget] = useState<Placement>({ vpsId: '', failureDomain: '' }),
    [scope, setScope] = useState('journal'),
    [editing, setEditing] = useState(false)
  const [lookup, setLookup] = useState('')
  const records = useUnit($zoneBackups).filter((b) => b.zoneId === zone.id)
  const ids = [
    ...new Set([
      ...(schedule.data?.lastSuccessId ? [schedule.data.lastSuccessId] : []),
      ...(schedule.data?.operationId ? [schedule.data.operationId] : []),
      ...records.map((b) => b.operationId),
    ]),
  ]
  const placements = [zone.primary, ...(zone.recovery ? [zone.recovery] : [])]
  const independent = !placements.some(
    (p) => p.vpsId === target.vpsId || p.failureDomain === target.failureDomain,
  )
  const ready = deployments.some((d) => d.site === site && d.status === 'succeeded')
  return (
    <>
      <Panel
        title="Автоматические копии журнала"
        action={
          manage && (
            <div className="row-actions desktop-control">
              <ControlButton
                className="btn"
                disabled={schedule.loading && !schedule.data}
                onClick={() => setEditing(!editing)}
              >
                Настроить
              </ControlButton>
              {schedule.data?.enabled && (
                <ControlButton
                  className="btn"
                  disabled={disableSchedule.busy}
                  onClick={() =>
                    void disableSchedule.run(path + '/journal-backup-schedule', {
                      method: 'PUT',
                      body: {
                        enabled: false,
                        site: schedule.data!.site,
                        target: schedule.data!.target,
                      },
                    })
                  }
                >
                  Отключить автоматические копии
                </ControlButton>
              )}
            </div>
          )
        }
      >
        <ErrorNotice error={schedule.error} retry={schedule.reload} />
        <ErrorNotice error={disableSchedule.error} />
        {schedule.loading && schedule.data === undefined ? (
          <Busy />
        ) : schedule.data ? (
          <>
            <KV label="Состояние">{schedule.data.enabled ? 'Включено' : 'Отключено'}</KV>
            <KV label="Площадка">{siteLabel(schedule.data.site)}</KV>
            <KV label="VPS копии">
              {schedule.data.target.vpsId} · {schedule.data.target.failureDomain}
            </KV>
            <KV label="Последний снимок">{date(schedule.data.lastSnapshotAt)}</KV>
            <KV label="Возраст">
              {schedule.data.ageSeconds === null
                ? '—'
                : `${Math.floor(schedule.data.ageSeconds / 60)} мин ${schedule.data.ageSeconds % 60} с`}
            </KV>
            <KV label="Актуальность">
              <Status value={schedule.data.freshness} />
            </KV>
            <KV label="Следующая попытка">
              {schedule.data.enabled ? date(schedule.data.nextAttemptAt) : '—'}
            </KV>
            {schedule.data.operationId && <OperationState id={schedule.data.operationId} />}
            {schedule.data.lastSchedulingError && (
              <ErrorNotice error={new Error(schedule.data.lastSchedulingError)} />
            )}
          </>
        ) : (
          <Empty>Автоматические копии не настроены.</Empty>
        )}
        <p className="form-hint padded">
          Интервал около двух минут, сохраняются три автоматические копии журнала. Актуальность
          отражает возраст снимка. Полная история копируется вручную.
        </p>
      </Panel>
      {manage && editing && (
        <ScheduleForm
          key={schedule.data ? JSON.stringify(schedule.data.target) + schedule.data.site : 'new'}
          zone={zone}
          deployments={deployments}
          initial={schedule.data ?? undefined}
          onSaved={() => setEditing(false)}
        />
      )}
      {manage && (
        <Panel title="Создать бэкап" className="desktop-control">
          <form
            className="form"
            onSubmit={async (e) => {
              e.preventDefault()
              if (!independent) return
              const result = await cmd.run(
                path + '/journal-backups',
                { method: 'POST', body: { site, target, includeHistory: scope === 'history' } },
                true,
              )
              if (result?.operationId)
                backupRemembered({ zoneId: zone.id, operationId: result.operationId })
            }}
          >
            <SiteSelect deployments={deployments} value={site} onChange={setSite} />
            <Field label="Состав копии">
              <ControlSelect value={scope} onChange={(e) => setScope(e.target.value)}>
                <option value="journal">Снимок журнала</option>
                <option value="history">Полная история и журнал</option>
              </ControlSelect>
            </Field>
            {scope === 'history' && (
              <p className="notice">
                Во время экспорта чтение с выбранной площадки временно недоступно. История
                ограничена 16 ГиБ, для архива требуется свободный диск.
              </p>
            )}
            <PlacementFields
              label="Независимая VPS для копии"
              value={target}
              onChange={setTarget}
              excluded={placements.map((p) => p.vpsId)}
            />
            {target.failureDomain && !independent && (
              <p role="alert" className="text-red">
                Целевая VPS и домен должны отличаться от всех площадок зоны.
              </p>
            )}
            <ErrorNotice error={cmd.error} />
            <ControlButton
              type="submit"
              className="btn primary"
              disabled={cmd.busy || !ready || !independent}
            >
              Создать снимок
            </ControlButton>
          </form>
        </Panel>
      )}
      <Panel title="Копии">
        <form
          className="form"
          onSubmit={(e) => {
            const d = formData(e)
            backupRemembered({ zoneId: zone.id, operationId: d.operationId.trim() })
            setLookup('')
          }}
        >
          <Field label="Найти копию по ID операции">
            <ControlInput
              name="operationId"
              value={lookup}
              required
              maxLength={256}
              onChange={(e) => setLookup(e.target.value)}
            />
          </Field>
          <ControlButton className="btn" type="submit">
            Показать копию
          </ControlButton>
        </form>
        {!ids.length && (
          <Empty>
            Нет известных копий. Здесь появляются снимки этой сессии и последние автоматические
            копии.
          </Empty>
        )}
        {ids.map((id) => (
          <BackupCard key={id} id={id} zone={zone} deployments={deployments} manage={manage} />
        ))}
      </Panel>
    </>
  )
}
function ScheduleForm({
  zone,
  deployments,
  initial,
  onSaved,
}: {
  zone: Zone
  deployments: Deployment[]
  initial?: BackupSchedule
  onSaved: () => void
}) {
  const [site, setSite] = useState<Site>(initial?.site ?? 'primary'),
    [target, setTarget] = useState<Placement>(initial?.target ?? { vpsId: '', failureDomain: '' }),
    cmd = useCommand()
  const placements = [zone.primary, ...(zone.recovery ? [zone.recovery] : [])]
  const independent = !placements.some(
    (p) => p.vpsId === target.vpsId || p.failureDomain === target.failureDomain,
  )
  return (
    <Panel title="Настройки автоматических копий" className="catalog-editor desktop-control">
      <form
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          if (!independent) return
          if (
            await cmd.run(zonePath(zone.id) + '/journal-backup-schedule', {
              method: 'PUT',
              body: { enabled: d.enabled === 'on', site, target },
            })
          )
            onSaved()
        }}
      >
        <ControlInput
          name="enabled"
          type="checkbox"
          defaultChecked={initial?.enabled ?? true}
          className="check-field"
        >
          Автоматически копировать журнал
        </ControlInput>
        <SiteSelect deployments={deployments} value={site} onChange={setSite} />
        <PlacementFields
          label="VPS хранения"
          value={target}
          onChange={setTarget}
          excluded={placements.map((p) => p.vpsId)}
        />
        {target.failureDomain && !independent && (
          <p className="text-red">Требуется независимый домен отказа.</p>
        )}
        <ErrorNotice error={cmd.error} />
        <div className="row-actions">
          <ControlButton className="btn primary" type="submit" disabled={cmd.busy || !independent}>
            Сохранить
          </ControlButton>
          <ControlButton className="btn" type="button" onClick={onSaved}>
            Отмена
          </ControlButton>
        </div>
      </form>
    </Panel>
  )
}
function BackupCard({
  id,
  zone,
  deployments,
  manage,
}: {
  id: string
  zone: Zone
  deployments: Deployment[]
  manage: boolean
}) {
  const [poll, setPoll] = useState(2000),
    query = useResource<BackupStatus>(
      zonePath(zone.id) + '/journal-backups/' + encodeURIComponent(id),
      poll,
    ),
    cmd = useCommand(),
    [restoring, setRestoring] = useState(false),
    [site, setSite] = useState<Site>('primary')
  useEffect(() => {
    if (query.data && !['queued', 'running'].includes(query.data.status)) setPoll(0)
  }, [query.data?.status])
  const b = query.data
  return (
    <section className="obs-backup">
      <div className="row-actions">
        <code>{id}</code>
        {b && <Status value={b.status} />}
      </div>
      <ErrorNotice error={query.error} retry={query.reload} />
      {!b && query.loading && <Busy />}
      {b && (
        <>
          <KV label="Состав">{b.scope === 'history' ? 'Полная история' : 'Журнал'}</KV>
          <KV label="Доступность">
            <Status value={b.availability} />
          </KV>
          <KV label="Размер">{bytes(b.sizeBytes)}</KV>
          <OperationState id={b.operationId} />
          {manage && b.status === 'succeeded' && b.availability === 'available' && (
            <ControlButton
              className="btn desktop-control"
              onClick={() => {
                cmd.reset()
                setRestoring(true)
              }}
            >
              Восстановить
            </ControlButton>
          )}
          {manage && restoring && (
            <form
              key={b.scope}
              className="form desktop-control"
              onSubmit={async (e) => {
                const d = formData(e)
                if (
                  await cmd.run(
                    zonePath(zone.id) + '/journal-backups/' + encodeURIComponent(id) + '/restore',
                    { method: 'POST', body: { site, replaceHistory: d.replaceHistory === 'on' } },
                    true,
                  )
                )
                  setRestoring(false)
              }}
            >
              <SiteSelect deployments={deployments} value={site} onChange={setSite} />
              {b.scope === 'history' ? (
                <>
                  <p className="notice">
                    История Prometheus, Mimir, Loki и Tempo на выбранной площадке будет заменена. На
                    время замены приём может возвращать 503. Повторная доставка журнала может
                    создать дубли.
                  </p>
                  <ControlInput
                    type="checkbox"
                    name="replaceHistory"
                    required
                    className="check-field"
                  >
                    Явно подтверждаю замену истории выбранной площадки
                  </ControlInput>
                </>
              ) : (
                <ControlInput type="checkbox" required className="check-field">
                  Подтверждаю восстановление пакетов журнала
                </ControlInput>
              )}
              <ErrorNotice error={cmd.error} />
              <div className="row-actions">
                <Submit busy={cmd.busy}>Подтвердить восстановление</Submit>
                <ControlButton className="btn" type="button" onClick={() => setRestoring(false)}>
                  Отмена
                </ControlButton>
              </div>
            </form>
          )}
          {cmd.result?.operationId && <OperationState id={cmd.result.operationId} />}
        </>
      )}
    </section>
  )
}

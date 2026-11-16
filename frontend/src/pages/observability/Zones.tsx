import { $session, allows } from '../../entities/session/model'
import { useUnit } from 'effector-react'
import { useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import type { Zone, Placement, Deployment, Collector } from '../../entities/observability/types'
import { zonePath, siteLabel } from '../../entities/observability/types'
import { useResource } from '../../shared/api/model'
import {
  Heading,
  Panel,
  Table,
  Status,
  Busy,
  Empty,
  ErrorNotice,
  Field,
  Submit,
  Tabs,
  KV,
  formData,
  useCommand,
} from '../../shared/ui'
import {
  useReadyHosts,
  useZoneRights,
  useZoneRead,
  GrafanaLink,
  PlacementFields,
  OperationState,
} from './Shared'
import { ZoneBackups } from './ZoneBackups'
import { AlertTelegramChannel } from './Alerts'
export function ZonesPage() {
  const session = useUnit($session)
  const manageAlerts = allows(session, 'observability.alerts.channels.manage', [])
  const manage = useZoneRights(),
    read = useZoneRead(),
    zones = useResource<Zone[]>(read ? '/observability/zones' : null, 3000),
    navigate = useNavigate()
  const [creating, setCreating] = useState(false)
  if (!read)
    return manageAlerts ? (
      <>
        <Link className="text-link" to="/observability">
          К обзору
        </Link>
        <AlertTelegramChannel />
      </>
    ) : (
      <Empty>Наблюдаемость доступна во вкладке проекта.</Empty>
    )
  return (
    <>
      <Heading
        title="Зоны наблюдаемости"
        actions={
          <>
            <Link className="btn" to="/observability">
              К обзору
            </Link>
            {manage && (
              <button className="btn primary desktop-control" onClick={() => setCreating(true)}>
                Создать зону
              </button>
            )}
          </>
        }
      />
      <ErrorNotice error={zones.error} retry={zones.reload} />
      <Panel title="Зоны">
        {!zones.data && zones.loading ? (
          <Busy />
        ) : (
          <Table
            heads={['Зона', 'Статус']}
            rows={(zones.data ?? []).map((z) => [
              <Link className="text-link" to={'/observability/' + encodeURIComponent(z.id)}>
                {z.name}
              </Link>,
              <Status value={z.status} />,
            ])}
          />
        )}
      </Panel>
      {manageAlerts && <AlertTelegramChannel />}
      {manage && creating && (
        <CreateZone
          onClose={() => setCreating(false)}
          onSaved={(z) => navigate('/observability/' + encodeURIComponent(z.id))}
        />
      )}
    </>
  )
}
function CreateZone({ onClose, onSaved }: { onClose: () => void; onSaved: (z: Zone) => void }) {
  const [primary, setPrimary] = useState<Placement>({
      vpsId: '',
      failureDomain: '',
    }),
    [recovery, setRecovery] = useState<Placement>({
      vpsId: '',
      failureDomain: '',
    }),
    [hasRecovery, setHasRecovery] = useState(false),
    cmd = useCommand()
  const conflict =
    hasRecovery &&
    (primary.vpsId === recovery.vpsId || primary.failureDomain === recovery.failureDomain)
  return (
    <Panel
      title="Новая зона"
      className="catalog-editor desktop-control"
      action={
        <button className="btn" onClick={onClose}>
          Закрыть
        </button>
      }
    >
      <form
        className="form"
        onSubmit={async (e) => {
          const d = formData(e)
          if (conflict) return
          const result = await cmd.run('/observability/zones', {
            method: 'POST',
            body: {
              name: d.name,
              primary,
              recovery: hasRecovery ? recovery : null,
            },
          })
          if (result) onSaved(result)
        }}
      >
        <Field label="Название">
          <input name="name" required maxLength={120} />
        </Field>
        <PlacementFields label="Основная площадка" value={primary} onChange={setPrimary} />
        <label className="check-field">
          <input
            type="checkbox"
            checked={hasRecovery}
            onChange={(e) => setHasRecovery(e.target.checked)}
          />
          Добавить резервную площадку
        </label>
        {hasRecovery && (
          <PlacementFields
            label="Резервная площадка"
            value={recovery}
            onChange={setRecovery}
            excluded={[primary.vpsId]}
          />
        )}
        {conflict && (
          <p role="alert" className="text-red">
            Выберите разные VPS и домены отказа.
          </p>
        )}
        <ErrorNotice error={cmd.error} />
        <button className="btn primary" disabled={cmd.busy || conflict} type="submit">
          Создать и установить
        </button>
      </form>
    </Panel>
  )
}
export function ZonePage() {
  const { zoneId = '', tab = '' } = useParams()
  return <ZoneCard key={zoneId + '/' + tab} id={zoneId} tab={tab} />
}
function ZoneCard({ id, tab }: { id: string; tab: string }) {
  const manage = useZoneRights(),
    read = useZoneRead(),
    zones = useResource<Zone[]>(read ? '/observability/zones' : null, 3000),
    zone = zones.data?.find((z) => z.id === id)
  const deployments = useResource<Deployment[]>(read ? zonePath(id) + '/deployments' : null, 2000),
    cmd = useCommand(),
    hosts = useReadyHosts(read)
  if (!read)
    return (
      <Panel>
        <Empty>Нет доступа к зоне наблюдаемости.</Empty>
      </Panel>
    )
  if (!zone)
    return (
      <>
        <ErrorNotice error={zones.error} retry={zones.reload} />
        {zones.loading ? <Busy /> : <Empty>Зона не найдена.</Empty>}
      </>
    )
  const root = '/observability/' + encodeURIComponent(id)
  return (
    <>
      <Link className="text-link" to="/observability/zones">
        ← Все зоны
      </Link>
      <Heading
        title={zone.name}
        actions={
          <>
            <Status value={zone.status} />
            <GrafanaLink url={zone.grafanaPublicUrl} />
          </>
        }
      />
      <Tabs
        items={[
          [root, 'Площадки'],
          [root + '/collectors', 'Сборщики'],
          [root + '/backups', 'Бэкапы'],
        ]}
      />
      <ErrorNotice error={zones.error} retry={zones.reload} />
      {!tab && (
        <>
          <ErrorNotice error={deployments.error} retry={deployments.reload} />
          {deployments.loading && !deployments.data ? (
            <Busy />
          ) : deployments.data?.length ? (
            deployments.data.map((d) => (
              <DeploymentCard
                key={d.site}
                zone={zone}
                deployment={d}
                manage={manage}
                hostName={hosts.hosts.find((host) => host.id === d.vpsId)?.name ?? d.vpsId}
              />
            ))
          ) : (
            <Panel>
              <div className="form">
                <Empty>Установка ещё не запущена.</Empty>
                {manage && (
                  <button
                    className="btn desktop-control"
                    disabled={cmd.busy}
                    onClick={() =>
                      void cmd.run(zonePath(id) + '/deployments', {
                        method: 'POST',
                      })
                    }
                  >
                    Запустить установку
                  </button>
                )}
                <ErrorNotice error={cmd.error} />
              </div>
            </Panel>
          )}
        </>
      )}
      {tab === 'collectors' && (
        <Collectors zone={zone} deployments={deployments.data ?? []} manage={manage} />
      )}
      {tab === 'backups' && (
        <ZoneBackups zone={zone} deployments={deployments.data ?? []} manage={manage} />
      )}
      {tab && !['collectors', 'backups'].includes(tab) && <Empty>Раздел не найден.</Empty>}
    </>
  )
}
function DeploymentCard({
  zone,
  deployment: d,
  manage,
  hostName,
}: {
  zone: Zone
  deployment: Deployment
  manage: boolean
  hostName: string
}) {
  const cmd = useCommand()
  return (
    <Panel title={siteLabel(d.site) + ' площадка'} action={<Status value={d.status} />}>
      <KV label="VPS">{hostName}</KV>
      <details className="padded">
        <summary>Сведения о площадке</summary>
        <KV label="Домен отказа">
          {(d.site === 'primary' ? zone.primary : zone.recovery)?.failureDomain}
        </KV>
        {d.dnsName && <KV label="Внутренний DNS">{d.dnsName}</KV>}
        <OperationState id={d.operationId} />
      </details>
      {manage && ['failed', 'needs_attention', 'cancelled'].includes(d.status) && (
        <div className="padded">
          <button
            className="btn"
            disabled={cmd.busy}
            onClick={() =>
              void cmd.run(zonePath(zone.id) + '/deployments/' + d.site + '/retry', {
                method: 'POST',
              })
            }
          >
            Повторить установку
          </button>
          <ErrorNotice error={cmd.error} />
        </div>
      )}
    </Panel>
  )
}
function Collectors({
  zone,
  deployments,
  manage,
}: {
  zone: Zone
  deployments: Deployment[]
  manage: boolean
}) {
  const query = useResource<Collector[]>(zonePath(zone.id) + '/collectors', 2000),
    hosts = useReadyHosts(),
    cmd = useCommand(),
    [vpsId, setVpsId] = useState('')
  const siteHosts = [zone.primary.vpsId, ...(zone.recovery ? [zone.recovery.vpsId] : [])]
  return (
    <>
      <Panel title="Сборщики площадок">
        <Table
          heads={['Площадка', 'VPS', 'Состояние']}
          rows={deployments.map((d) => [
            siteLabel(d.site),
            hosts.hosts.find((h) => h.id === d.vpsId)?.name ?? d.vpsId,
            <Status value={d.status} />,
          ])}
        />
        <p className="form-hint padded">
          Устанавливаются вместе с площадкой. Обновление и повтор установки доступны на вкладке
          площадок.
        </p>
      </Panel>
      <Panel title="Самостоятельные VPS-сборщики">
        <ErrorNotice error={query.error} retry={query.reload} />
        {query.loading && !query.data ? (
          <Busy />
        ) : (
          <Table
            heads={['VPS', 'Сбор', 'Статус', ...(manage ? [''] : [])]}
            rows={(query.data ?? []).map((c) => [
              hosts.hosts.find((h) => h.id === c.vpsId)?.name ?? c.vpsId,
              c.enabled ? 'Включён' : 'Отключён',
              <>
                <Status value={c.status} />
                <OperationState id={c.operationId} />
              </>,
              ...(manage
                ? [
                    <button
                      className="btn desktop-control"
                      disabled={cmd.busy || ['queued', 'running'].includes(c.status)}
                      onClick={() =>
                        void cmd.run(
                          zonePath(zone.id) + '/collectors/' + encodeURIComponent(c.vpsId),
                          {
                            method: 'PUT',
                            body: { enabled: !c.enabled, generation: c.generation },
                          },
                        )
                      }
                    >
                      {c.enabled ? 'Отключить' : 'Включить'}
                    </button>,
                  ]
                : []),
            ])}
          />
        )}
        <ErrorNotice error={cmd.error} retry={query.reload} widget={false} />
        {manage && (
          <form
            className="form desktop-control"
            onSubmit={async (e) => {
              e.preventDefault()
              await cmd.run(zonePath(zone.id) + '/collectors/' + encodeURIComponent(vpsId), {
                method: 'PUT',
                body: { enabled: true, generation: 0 },
              })
            }}
          >
            <Field label="Подключить VPS">
              <select required value={vpsId} onChange={(e) => setVpsId(e.target.value)}>
                <option value="">Выберите VPS</option>
                {hosts.hosts
                  .filter(
                    (v) => !siteHosts.includes(v.id) && !query.data?.some((c) => c.vpsId === v.id),
                  )
                  .map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.name}
                    </option>
                  ))}
              </select>
            </Field>
            <ErrorNotice error={hosts.error} retry={hosts.reload} />
            <Submit busy={cmd.busy}>Включить сборщик</Submit>
          </form>
        )}
      </Panel>
    </>
  )
}

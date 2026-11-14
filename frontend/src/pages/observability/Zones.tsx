import { useEffect, useState } from 'react'
import { useUnit } from 'effector-react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { $session } from '../../entities/session/model'
import type { Zone, Placement, Deployment, Collector } from '../../entities/observability/types'
import { zonePath, siteLabel } from '../../entities/observability/types'
import { createGrafanaReveal } from '../../features/observability/model'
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
import { useReadyHosts, useZoneRights, PlacementFields, OperationState } from './Shared'
import { ZoneBackups } from './ZoneBackups'
export function ZonesPage() {
  const manage = useZoneRights(),
    zones = useResource<Zone[]>(manage ? '/observability/zones' : null, 3000),
    hosts = useReadyHosts(manage),
    navigate = useNavigate()
  const [creating, setCreating] = useState(false)
  if (!manage)
    return (
      <>
        <Heading title="Observability" />
        <Panel>
          <Empty>
            Управление зонами требует observability.zone.manage на платформе. Телеметрия доступна во
            вкладке проекта.
          </Empty>
        </Panel>
      </>
    )
  return (
    <>
      <Heading
        title="Зоны observability"
        actions={
          <button className="btn primary desktop-control" onClick={() => setCreating(true)}>
            Создать зону
          </button>
        }
      />
      <ErrorNotice error={zones.error} retry={zones.reload} />
      <Panel title="Зоны">
        {!zones.data && zones.loading ? (
          <Busy />
        ) : (
          <Table
            heads={['Зона', 'Основная VPS', 'Резервная VPS', 'Статус']}
            rows={(zones.data ?? []).map((z) => [
              <Link className="text-link" to={'/observability/' + encodeURIComponent(z.id)}>
                {z.name}
              </Link>,
              `${hosts.hosts.find((h) => h.id === z.primary.vpsId)?.name ?? z.primary.vpsId} · ${z.primary.failureDomain}`,
              z.recovery
                ? `${hosts.hosts.find((h) => h.id === z.recovery?.vpsId)?.name ?? z.recovery.vpsId} · ${z.recovery.failureDomain}`
                : '—',
              <Status value={z.status} />,
            ])}
          />
        )}
      </Panel>
      {creating && (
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
    zones = useResource<Zone[]>(manage ? '/observability/zones' : null, 3000),
    zone = zones.data?.find((z) => z.id === id)
  const deployments = useResource<Deployment[]>(
      manage ? zonePath(id) + '/deployments' : null,
      2000,
    ),
    cmd = useCommand()
  if (!manage)
    return (
      <Panel>
        <Empty>Нет права observability.zone.manage.</Empty>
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
      <Link className="text-link" to="/observability">
        ← Все зоны
      </Link>
      <Heading title={zone.name} actions={<Status value={zone.status} />} />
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
            deployments.data.map((d) => <DeploymentCard key={d.site} zone={zone} deployment={d} />)
          ) : (
            <Panel>
              <div className="form">
                <Empty>Установка ещё не запущена.</Empty>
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
                <ErrorNotice error={cmd.error} />
              </div>
            </Panel>
          )}
        </>
      )}
      {tab === 'collectors' && <Collectors zone={zone} deployments={deployments.data ?? []} />}
      {tab === 'backups' && <ZoneBackups zone={zone} deployments={deployments.data ?? []} />}
      {tab && !['collectors', 'backups'].includes(tab) && <Empty>Раздел не найден.</Empty>}
    </>
  )
}
function DeploymentCard({ zone, deployment: d }: { zone: Zone; deployment: Deployment }) {
  const cmd = useCommand(),
    [reveal] = useState(createGrafanaReveal),
    credentials = useUnit(reveal.$credentials),
    error = useUnit(reveal.$error),
    pending = useUnit(reveal.$pending),
    session = useUnit($session)
  useEffect(() => {
    reveal.clear()
  }, [session, reveal])
  useEffect(() => {
    const hide = () => {
      if (document.hidden) reveal.clear()
    }
    document.addEventListener('visibilitychange', hide)
    return () => {
      document.removeEventListener('visibilitychange', hide)
      reveal.dispose()
    }
  }, [reveal])
  const retry = async () => {
    reveal.clear()
    await cmd.run(zonePath(zone.id) + '/deployments/' + d.site + '/retry', {
      method: 'POST',
    })
  }
  return (
    <Panel title={siteLabel(d.site) + ' площадка'} action={<Status value={d.status} />}>
      <KV label="VPS">{d.vpsId}</KV>
      <KV label="Домен отказа">
        {(d.site === 'primary' ? zone.primary : zone.recovery)?.failureDomain}
      </KV>
      <KV label="Grafana">
        {d.grafanaUrl ? (
          <a className="text-link" href={d.grafanaUrl} target="_blank" rel="noreferrer">
            {d.grafanaUrl}
          </a>
        ) : (
          '—'
        )}
      </KV>
      <KV label="DNS">{d.dnsName ?? '—'}</KV>
      <OperationState id={d.operationId} />
      <div className="form">
        <div className="row-actions">
          {d.grafanaUrl && (
            <button
              className="btn"
              disabled={pending}
              onClick={() =>
                credentials
                  ? reveal.clear()
                  : reveal.reveal(
                      zonePath(zone.id) + '/deployments/' + d.site + '/grafana-credentials',
                    )
              }
            >
              {credentials ? 'Скрыть credentials' : 'Получить credentials Grafana'}
            </button>
          )}
          {['failed', 'needs_attention', 'cancelled'].includes(d.status) && (
            <button
              className="btn desktop-control"
              disabled={cmd.busy}
              onClick={() => void retry()}
            >
              Повторить установку
            </button>
          )}
        </div>
        <ErrorNotice error={cmd.error} />
        <ErrorNotice error={error} />
        {credentials && (
          <div className="obs-credentials">
            <KV label="Логин">{credentials.username}</KV>
            <KV label="Пароль">
              <code>{credentials.password}</code>
            </KV>
          </div>
        )}
      </div>
    </Panel>
  )
}
function Collectors({ zone, deployments }: { zone: Zone; deployments: Deployment[] }) {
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
            heads={['VPS', 'Сбор', 'Статус', 'Generation', '']}
            rows={(query.data ?? []).map((c) => [
              hosts.hosts.find((h) => h.id === c.vpsId)?.name ?? c.vpsId,
              c.enabled ? 'Включён' : 'Отключён',
              <>
                <Status value={c.status} />
                <OperationState id={c.operationId} />
              </>,
              String(c.generation),
              <button
                className="btn desktop-control"
                disabled={cmd.busy || ['queued', 'running'].includes(c.status)}
                onClick={() =>
                  void cmd.run(zonePath(zone.id) + '/collectors/' + encodeURIComponent(c.vpsId), {
                    method: 'PUT',
                    body: { enabled: !c.enabled, generation: c.generation },
                  })
                }
              >
                {c.enabled ? 'Отключить' : 'Включить'}
              </button>,
            ])}
          />
        )}
        <ErrorNotice error={cmd.error} retry={query.reload} widget={false} />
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
      </Panel>
    </>
  )
}
